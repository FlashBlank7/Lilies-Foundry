from __future__ import annotations

import sqlite3

import pytest
from pydantic import ValidationError

from lilies.db import Database
from lilies.environment import ConnectorBinding, EnvironmentStore, authorize_request
from lilies.manifest import HttpStepConfig, WorkflowManifest


@pytest.fixture
def binding():
    return ConnectorBinding(slot_name="remote", base_url="HTTP://LOCALHOST:80/",
                            allowed_methods=["GET", "POST"], allowed_path_prefixes=["/items/**", "/lookup"],
                            secret_ref="env:TEST_BINDING")


@pytest.mark.parametrize("path", ["items", "//items", "/items/../a", "/items/%2e%2E/a", "/items/%252e",
                                  "/items/%2F", "/items/%5c", "/items\\x", "/items//x", "/items#x",
                                  "/items?x", "/items/\n", "/items/%0d", "/items_admin", "/lookup/extra"])
def test_reject_path(binding, path):
    with pytest.raises(ValueError):
        authorize_request(binding, "GET", path, {})


@pytest.mark.parametrize("header", ["HOST", "authorization", "IDEMPOTENCY-KEY", "X-Key\n", "Content-Length"])
def test_reject_header_overrides(binding, header, monkeypatch):
    monkeypatch.setenv("TEST_BINDING", "first-secret")
    with pytest.raises(ValueError):
        authorize_request(binding, "GET", "/items/123", {header: "override"})
    with pytest.raises(ValueError):
        authorize_request(binding, "DELETE", "/items", {})


def test_rotation_and_durable_binding(binding, monkeypatch, tmp_path):
    db = Database(tmp_path / "config.db")
    db.init_schema()
    store = EnvironmentStore(db)
    store.bind_connector(binding)
    loaded, = EnvironmentStore(db).list_connectors()
    assert loaded.base_url == "http://localhost"
    for token in ("first-credential", "second-credential"):
        monkeypatch.setenv("TEST_BINDING", token)
        for path in ("/items", "/items/123", "/lookup"):
            assert authorize_request(loaded, "GET", path, {}) == {"Authorization": "Bearer " + token}
        assert loaded.scope_fingerprint == binding.scope_fingerprint
        with db.connect(read_only=True) as conn:
            assert token not in "\n".join(conn.iterdump())
    assert loaded.model_copy(update={"allowed_methods": ["POST", "GET"]}).scope_fingerprint == loaded.scope_fingerprint
    assert loaded.model_copy(update={"base_url": "https://localhost"}).scope_fingerprint != loaded.scope_fingerprint


@pytest.mark.parametrize("change", [{"base_url": "https://name:pass@host"}, {"base_url": "file:///tmp/x"},
                                    {"base_url": "http://host?a=1"}, {"secret_ref": "raw-value"},
                                    {"auth_header_name": "Host"}, {"auth_header_name": "idempotency-key"},
                                    {"auth_scheme": "Bearer\n"}, {"allowed_methods": ["post"]},
                                    {"allowed_path_prefixes": ["/items*"]}, {"timeout_seconds": True}])
def test_invalid_binding(binding, change):
    with pytest.raises(ValidationError):
        ConnectorBinding.model_validate({**binding.model_dump(), **change})


def test_manifest_enforces_connector_contract():
    node = {"id": "send", "type": "http_step", "config": {"connector_slot": "remote", "path": "/items", "method": "POST"}}
    doc = dict(package_id="x", version="1", name="x", nodes=[dict(id="input", type="input_form", config={}), node])
    for slots in ([], [{"slot": " "}], [{"slot": "remote"}] * 2):
        with pytest.raises(ValidationError):
            WorkflowManifest.model_validate(dict(doc, connector_slots=slots))
    slot = {"slot": "remote"}
    manifest = WorkflowManifest.model_validate(dict(doc, connector_slots=[slot]))
    assert manifest.connector_slots[0].required_methods == ["GET"]
    node["config"]["source_step"] = "input"
    with pytest.raises(ValidationError, match="direct dependency"):
        WorkflowManifest.model_validate(dict(doc, connector_slots=[slot]))
    for change in ({"pagination": {}}, {"path": "/%2E%2e"}, {"method": "HEAD"},
                   {"outcome_query": {"path": "/items", "not_applied_values": ["created"]}}):
        with pytest.raises(ValidationError):
            HttpStepConfig.model_validate({**node["config"], **change})


def test_upgrade_existing_database_preserves_children(tmp_path):
    db = Database(tmp_path / "legacy.db")
    with sqlite3.connect(db.db_path) as old:
        old.executescript("""
            CREATE TABLE runs(run_id TEXT PRIMARY KEY, package_id TEXT, package_version TEXT,
              status TEXT CHECK(status IN ('pending','running','completed','failed')), executor_mode TEXT,
              started_at TEXT, finished_at TEXT, summary_json TEXT, error_message TEXT);
            INSERT INTO runs VALUES ('r','p','1','failed','docker','then',NULL,NULL,NULL);
            CREATE TABLE child(run_id TEXT REFERENCES runs(run_id) ON DELETE CASCADE);
            INSERT INTO child VALUES ('r');
        """)
    db.init_schema()
    db.init_schema()
    assert db.get_run("r")["request_snapshot"] is None
    db.update_run("r", "interrupted")
    assert db.claim_resume("r", "one") and not db.claim_resume("r", "two")
    with db.connect() as conn:
        assert conn.execute("SELECT run_id FROM child").fetchone()[0] == "r"
    db.delete_run("r")
    with db.connect() as conn:
        assert not conn.execute("SELECT * FROM child").fetchall()
