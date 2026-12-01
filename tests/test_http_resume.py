from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock

import pytest

from lilies.api import create_app
from lilies.cli import main
from lilies.db import Database
from lilies.environment import ConnectorBinding
from lilies.manifest import ResumeIntegrityError
from lilies.http_step import AmbiguousHttpOutcomeError, HttpDisconnectError, HttpResponseError
from lilies.runner import ResumeConflictError, RunRequest, WorkflowRunner
from lilies.sandbox import SandboxConfig, SandboxMode
from test_api_cli import asgi


@pytest.fixture
def remote():
    calls, applied = [], {}
    state = {"outcome": "completed", "pages": 2}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, code, data):
            self.send_response(code)
            self.end_headers()
            self.wfile.write(json.dumps(data).encode())

        def do_GET(self):
            url = urlsplit(self.path)
            query = parse_qs(url.query)
            calls.append(("GET", url.path, query, self.headers.get("Authorization")))
            if url.path == "/read":
                count = state["pages"]
                page = int(query["page"][0])
                ids = ([1, 2] if page == 1 else [3]) if count else []
                self.reply(200, {"rows": [{"id": i} for i in ids], "total_pages": count})
            elif url.path == "/check":
                status = state["outcome"]
                key = query["idempotency_key"][0]
                self.reply(500 if status == "error" else state.get("lookup_code", 200),
                           {"status": status, "report": applied.get(key)})
            elif url.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", "/outside")
                self.end_headers()
            elif url.path == "/echo":
                self.reply(200, {"nested": [self.headers["Authorization"]]})
            else:
                self.reply(404, {})

        def do_POST(self):
            key = self.headers["Idempotency-Key"]
            calls.append(("POST", self.path, key, self.headers.get("Authorization")))
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if "observe_write" in state:
                state["observe_write"](key)
            if key == "item:2" and not state.get("disconnected"):
                state["disconnected"] = True
                if state["outcome"] != "missing":
                    applied[key] = body
                self.close_connection = True
                return
            applied[key] = body
            self.reply(state.get("write_code", 201), state.get("write_result", {"status": "created", "report": body}))

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls, applied, state
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@pytest.fixture
def workflow(tmp_path, remote, monkeypatch):
    url, _, _, _ = remote
    monkeypatch.setenv("TEST_TOKEN", "credential-before-rotation")
    package = tmp_path / "pkg"
    (package / "steps").mkdir(parents=True)
    step = package / "steps" / "compute.py"
    step.write_text('def main(ctx): return {"records": ctx["upstream_outputs"]["read"]["items"]}', encoding="utf-8")
    document = dict(package_id="p", name="p", version="1", connector_slots=[{"slot": "remote"}], nodes=[
        dict(id="input", type="input_form", config={"parameters": [{"name": "filter", "param_type": "int", "default": 7}]}),
        dict(id="read", type="http_step", depends_on=["input"], config=dict(
            connector_slot="remote", method="GET", path="/read", pagination={"page_size": 2}, query_params={"f": "{param.filter}"})),
        dict(id="compute", type="python_step", depends_on=["read"], config={"script": "steps/compute.py"}),
        dict(id="send", type="http_step", depends_on=["compute"], config=dict(
            connector_slot="remote", method="POST", path="/write", source_step="compute", records_key="records",
            operation_key_fields=["id"], idempotency_key_template="item:{id}",
            body_template={"id": "{id}", "filter": "{param.filter}"}, outcome_query={"path": "/check"})),
        dict(id="gate", type="gate_step", depends_on=["send"], config={"source_step": "send"}),
    ])
    (package / "manifest.json").write_text(json.dumps(document), encoding="utf-8")
    runner = WorkflowRunner.from_data_dir(tmp_path / "data", SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
    binding = ConnectorBinding(slot_name="remote", base_url=url, allowed_methods=["POST", "GET"],
                               allowed_path_prefixes=["/read", "/write", "/check", "/redirect", "/echo"],
                               secret_ref="env:TEST_TOKEN")
    runner.environment.bind_connector(binding)
    return runner, RunRequest(run_id="r", package_dir=package, inputs={}), document


def change_manifest(request, doc):
    (request.package_dir / "manifest.json").write_text(json.dumps(doc), encoding="utf-8")


def interrupted(runner, request):
    with pytest.raises(HttpDisconnectError):
        runner.run(request)
    assert runner.db.get_run("r")["status"] == "interrupted"
    assert [op["status"] for op in runner.db.get_operations("r")] == ["completed", "unknown"]


@pytest.mark.parametrize("outcome", ["completed", "missing", "other", "error"])
def test_recovery_uses_remote_evidence(workflow, remote, monkeypatch, caplog, outcome):
    runner, request, _ = workflow
    _, calls, applied, state = remote
    state["outcome"] = outcome
    before_send = []
    def observe(key):
        op, = [o for o in runner.db.get_operations("r") if o["wire_idempotency_key"] == key]
        before_send.append(op["status"])
    state["observe_write"] = observe
    interrupted(runner, request)
    assert [c[2] for c in calls[:2]] == [{"f": ["7"], "page": [str(i)], "page_size": ["2"]} for i in (1, 2)]
    monkeypatch.setenv("TEST_TOKEN", "credential-after-rotation")
    runner = WorkflowRunner.from_data_dir(runner.db.db_path.parent, runner.sandbox.config)
    execute = Mock(wraps=runner.sandbox.execute)
    monkeypatch.setattr(runner.sandbox, "execute", execute)
    if outcome in ("other", "error"):
        with pytest.raises(AmbiguousHttpOutcomeError):
            runner.resume("r")
        assert [call[:2] for call in calls[4:]] == [("GET", "/check")]
        assert runner.db.get_operations("r")[1]["status"] == "unknown"
        assert runner.db.get_run("r")["resume_claim_token"] is None
        state["outcome"] = "completed"
    result = runner.resume("r")
    execute.assert_not_called()
    expected = ["item:1", "item:2"] + (["item:2"] if outcome == "missing" else []) + ["item:3"]
    assert [c[2] for c in calls if c[0] == "POST"] == expected
    assert all(s == "sending" for s in before_send)
    assert all(c[3] == "Bearer credential-after-rotation" for c in calls[4:])
    assert list(applied.values()) == [{"id": i, "filter": 7} for i in (1, 2, 3)]
    assert result.summary["passed_count"] == 3
    assert [c[1] for c in calls].count("/read") == 2
    assert len([e for e in result.events if e["node_id"] == "compute" and e["status"] == "running"]) == 1
    assert [op["receipt"] for op in runner.db.get_operations("r")] == list(applied.values())
    with runner.db.connect(read_only=True) as conn:
        dump = "\n".join(conn.iterdump()) + caplog.text
    assert all(token not in dump for token in ("credential-before-rotation", "credential-after-rotation"))


def test_concurrent_resume_has_one_winner(workflow, remote):
    runner, request, _ = workflow
    interrupted(runner, request)
    barrier = threading.Barrier(8)
    def resume(_):
        barrier.wait(timeout=10)
        try:
            return runner.resume("r").status
        except ResumeConflictError:
            return "conflict"
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(resume, range(8)))
    assert results.count("completed") == 1 and results.count("conflict") == 7
    assert [c[2] for c in remote[1] if c[0] == "POST"] == ["item:1", "item:2", "item:3"]


@pytest.mark.parametrize("code,outcome", [(206, "missing"), (206, "completed"), (201, "missing"), (204, "missing")])
def test_non_200_lookup_never_completes_or_replays(workflow, remote, code, outcome):
    runner, request, _ = workflow
    interrupted(runner, request)
    _, calls, _, state = remote
    state.update(lookup_code=code, outcome=outcome)
    before = len(calls)
    with pytest.raises(AmbiguousHttpOutcomeError):
        runner.resume("r")
    assert [call[:2] for call in calls[before:]] == [("GET", "/check")]
    op = runner.db.get_operations("r")[-1]
    assert op["status"] == "unknown" and op["receipt"] is None


def test_distinct_wire_keys_for_unicode_and_literal_percent(workflow, remote):
    runner, request, _ = workflow
    (request.package_dir / "steps/compute.py").write_text(
        'def main(ctx): return {"records": [{"id": "café"}, {"id": "caf%C3%A9"}]}', encoding="utf-8")
    assert runner.run(request).status == "completed"
    keys = ["item:caf%C3%A9", "item:caf%25C3%25A9"]
    assert [call[2] for call in remote[1] if call[0] == "POST"] == keys
    assert [op["wire_idempotency_key"] for op in runner.db.get_operations("r")] == keys


def test_live_worker_keeps_expired_lease_during_post(workflow, remote):
    runner, request, _ = workflow
    entered, release = threading.Event(), threading.Event()

    def hold_post(key):
        if key == "item:1":
            entered.set()
            assert release.wait(10)

    remote[3].update(observe_write=hold_post, disconnected=True)
    with ThreadPoolExecutor(max_workers=1) as pool:
        run = pool.submit(runner.run, request)
        try:
            assert entered.wait(10)
            with runner.db.connect() as conn:
                conn.execute("UPDATE runs SET lease_expires_at=? WHERE run_id='r'", ("2000-01-01T00:00:00+00:00",))
            with pytest.raises(ResumeConflictError):
                runner.resume("r")
        finally:
            release.set()
        assert run.result().status == "completed"
    assert [call[2] for call in remote[1] if call[0] == "POST"] == ["item:1", "item:2", "item:3"]


@pytest.mark.parametrize("echo", ["credential-before-rotation", {"x-aPi-KeY": "unobserved"},
                                  "X-API-Key: unobserved", "echoed headers:\r\nX-API-Key: unobserved"])
def test_lookup_rejects_rotated_secret_and_auth_header_echo(workflow, remote, monkeypatch, echo):
    runner, request, _ = workflow
    binding, = runner.environment.list_connectors()
    runner.environment.bind_connector(binding.model_copy(update={"auth_header_name": "X-API-Key"}))
    interrupted(runner, request)
    monkeypatch.setenv("TEST_TOKEN", "credential-after-rotation")
    runner = WorkflowRunner.from_data_dir(runner.db.db_path.parent, runner.sandbox.config)
    _, calls, applied, _ = remote
    applied["item:2"] = {"nested": [echo]}
    before = len(calls)
    with pytest.raises(AmbiguousHttpOutcomeError):
        runner.resume("r")
    assert [call[:2] for call in calls[before:]] == [("GET", "/check")]
    op = runner.db.get_operations("r")[-1]
    assert op["status"] == "unknown" and op["receipt"] is None
    with runner.db.connect(read_only=True) as conn:
        dump = "\n".join(conn.iterdump())
    assert all(value not in dump for value in ("credential-before-rotation", "credential-after-rotation", "unobserved"))


@pytest.mark.parametrize("stage", ["write", "lookup"])
def test_other_connector_secret_never_enters_operation_log(workflow, remote, monkeypatch, stage):
    runner, request, doc = workflow
    secret = "private-second-connector"
    monkeypatch.setenv("SECOND_TOKEN", secret)
    binding, = runner.environment.list_connectors()
    runner.environment.bind_connector(binding.model_copy(update={"slot_name": "second", "secret_ref": "env:SECOND_TOKEN"}))
    doc["connector_slots"].append({"slot": "second"})
    change_manifest(request, doc)
    payload = {"nested": [{"message": "remote returned " + secret}]}
    _, calls, applied, state = remote
    if stage == "write":
        state["write_result"] = {"status": "created", "report": payload}
        with pytest.raises(ValueError, match="credential"):
            runner.run(request)
    else:
        interrupted(runner, request)
        applied["item:2"] = payload
        with pytest.raises(AmbiguousHttpOutcomeError):
            runner.resume("r")
        assert calls[-1][:2] == ("GET", "/check")
    op = runner.db.get_operations("r")[-1]
    assert op["status"] == "unknown" and op["receipt"] is None
    with runner.db.connect(read_only=True) as conn:
        assert secret not in "\n".join(conn.iterdump())


@pytest.mark.parametrize(("code", "status"), [(202, "created"), (200, "processing"), (201, "pending"), (203, "created")])
@pytest.mark.parametrize("transport", ["http", "mock"])
def test_uncertain_write_requires_outcome_lookup(workflow, remote, tmp_path, code, status, transport):
    runner, request, doc = workflow
    doc["nodes"] = [doc["nodes"][0], dict(id="send", type="http_step", depends_on=["input"], config=dict(
        connector_slot="remote", method="POST", path="/write", body_template={"id": 1}, outcome_query={"path": "/check"}))]
    change_manifest(request, doc)
    result = {"status": status, "report": {"id": 99}}
    _, calls, _, state = remote
    if transport == "http":
        state.update(write_code=code, write_result=result, lookup_code=202)
    else:
        file = tmp_path / "responses.json"
        file.write_text(json.dumps({"responses": {"POST /write": result},
                                    "status_codes": {"POST /write": code, "GET /check": 202}}), encoding="utf-8")
        binding, = runner.environment.list_connectors()
        runner.environment.bind_connector(binding.model_copy(update={"transport_mode": "mock", "mock_state_path": str(file)}))
    with pytest.raises(AmbiguousHttpOutcomeError):
        runner.run(request)
    with pytest.raises(AmbiguousHttpOutcomeError):
        runner.resume("r")
    op, = runner.db.get_operations("r")
    assert op["status"] == "unknown" and op["receipt"] is None
    if transport == "http":
        state["lookup_code"] = 200
    else:
        preset = json.loads(file.read_bytes())
        del preset["status_codes"]["GET /check"]
        file.write_text(json.dumps(preset), encoding="utf-8")
    assert runner.resume("r").status == "completed"
    assert runner.db.get_operations("r")[0]["receipt"] == {"id": 1}
    if transport == "http":
        assert [c[:2] for c in calls] == [("POST", "/write"), ("GET", "/check"), ("GET", "/check")]
    else:
        assert json.loads(file.read_bytes())["counts"] == {"POST /write": 1, "GET /check": 2}


def test_dead_worker_after_write_ahead_is_reconciled(workflow, remote):
    runner, request, _ = workflow
    script = """
import os, sys
from pathlib import Path
from lilies.runner import WorkflowRunner, RunRequest
from lilies.sandbox import SandboxConfig, SandboxMode
runner = WorkflowRunner.from_data_dir(Path(sys.argv[1]), SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
send = runner.http.http.send
def crash(call):
    if call.method == "POST":
        os._exit(37)
    return send(call)
runner.http.http.send = crash
runner.run(RunRequest(run_id="r", package_dir=sys.argv[2], inputs={}))
"""
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    with subprocess.Popen([sys.executable, "-c", script, str(runner.db.db_path.parent), str(request.package_dir)],
                          env=env) as child:
        assert child.wait(timeout=30) == 37
        run = runner.db.get_run("r")
        assert run["status"] == "running" and run["worker_pid"] == child.pid
        assert datetime.fromisoformat(run["lease_expires_at"]) > datetime.now(timezone.utc)
        op, = runner.db.get_operations("r")
        assert op["status"] == "sending" and op["receipt"] is None
    _, calls, _, state = remote
    state.update(outcome="missing", disconnected=True)
    assert runner.resume("r").status == "completed"
    assert calls[2][:3] == ("GET", "/check", {"idempotency_key": ["item:1"]})
    assert [c[2] for c in calls if c[0] == "POST"] == ["item:1", "item:2", "item:3"]
    run = runner.db.get_run("r")
    assert run["worker_pid"] is run["lease_expires_at"] is run["resume_claim_token"] is None


@pytest.mark.parametrize("orphan", ["expired", "no_pid"])
def test_orphaned_sending_operation_recovers_committed_receipt(workflow, remote, orphan):
    runner, request, _ = workflow
    interrupted(runner, request)
    pid = None
    if orphan == "expired":
        with subprocess.Popen([sys.executable, "-c", "pass"]) as child:
            assert child.wait(timeout=10) == 0
            pid = child.pid
    expiry = "2000-01-01T00:00:00+00:00" if orphan == "expired" else "2099-01-01T00:00:00+00:00"
    with runner.db.connect() as conn:
        conn.execute("UPDATE runs SET status='running',resume_claim_token='old',worker_pid=?,lease_expires_at=?",
                     (pid, expiry))
        conn.execute("UPDATE http_operations SET status='sending' WHERE status='unknown'")
    assert runner.resume("r").status == "completed"
    assert [c[:2] for c in remote[1][4:]] == [("GET", "/check"), ("POST", "/write")]
    assert [c[2] for c in remote[1] if c[0] == "POST"] == ["item:1", "item:2", "item:3"]


def test_lease_renewal_and_replaced_worker_cannot_finish(tmp_path, monkeypatch):
    monkeypatch.setattr("lilies.db._LEASE_SECONDS", 1.5)
    db = Database(tmp_path / "state.db")
    db.init_schema()
    db.create_run("r", "p", "1", status="running", claim_token="first")
    with pytest.raises(RuntimeError, match="reclaimed"), db.worker_lease("r", "first"):
        initial = db.get_run("r")["lease_expires_at"]
        deadline = time.monotonic() + 5
        while db.get_run("r")["lease_expires_at"] == initial and time.monotonic() < deadline:
            time.sleep(0.02)
        assert db.get_run("r")["lease_expires_at"] > initial
        assert not db.claim_resume("r", "second")
        # Atomically invalidate the recorded PID so the heartbeat cannot mask this takeover.
        with db.connect() as conn:
            conn.execute("UPDATE runs SET worker_pid=NULL WHERE run_id='r'")
        assert db.claim_resume("r", "second")
        db.update_run("r", "completed")
    run = db.get_run("r")
    assert run["status"] == "running" and run["resume_claim_token"] == "second"


def test_existing_m2_running_claim_can_be_recovered_after_schema_upgrade(tmp_path):
    db = Database(tmp_path / "prior.db")
    with sqlite3.connect(db.db_path) as old:
        old.executescript("""
            CREATE TABLE runs(run_id TEXT PRIMARY KEY, package_id TEXT, package_version TEXT, status TEXT,
                executor_mode TEXT, started_at TEXT, finished_at TEXT, summary_json TEXT, error_message TEXT,
                manifest_sha256 TEXT, package_dir TEXT, request_snapshot_json TEXT,
                resume_claim_token TEXT, resume_claimed_at TEXT);
            INSERT INTO runs(run_id,status,request_snapshot_json,resume_claim_token)
                VALUES ('r','running','{"params":{}}','old-claim');
        """)
    db.init_schema()
    db.init_schema()
    assert db.claim_resume("r", "new-claim")
    run = db.get_run("r")
    assert run["request_snapshot"] == {"params": {}}
    assert run["worker_pid"] == os.getpid() and run["resume_claim_token"] == "new-claim"


@pytest.mark.parametrize("change", ["scope", "origin", "manifest", "script", "fingerprint"])
def test_resume_rejects_integrity_changes(workflow, remote, change):
    runner, request, doc = workflow
    interrupted(runner, request)
    binding, = runner.environment.list_connectors()
    if change == "scope":
        runner.environment.bind_connector(binding.model_copy(update={"allowed_path_prefixes": ["/write"]}))
    elif change == "origin":
        runner.environment.bind_connector(binding.model_copy(update={"base_url": "http://localhost"}))
    elif change == "manifest":
        change_manifest(request, dict(doc, version="2"))
    elif change == "script":
        (request.package_dir / "steps/compute.py").write_text("raise AssertionError()", encoding="utf-8")
    else:
        with runner.db.connect() as conn:
            conn.execute("UPDATE http_operations SET request_fingerprint=? WHERE status='unknown'", ("a"*64,))
    with pytest.raises(ResumeIntegrityError):
        runner.resume("r")
    assert len(remote[1]) == 4
    assert runner.db.get_run("r")["resume_claim_token"] is None


@pytest.mark.parametrize("lookup", [None, "/denied"])
def test_sending_requires_authorized_lookup(workflow, remote, lookup):
    runner, request, doc = workflow
    doc["nodes"][3]["config"]["outcome_query"] = {"path": lookup} if lookup else None
    change_manifest(request, doc)
    interrupted(runner, request)
    with runner.db.connect() as conn:
        conn.execute("UPDATE http_operations SET status='sending' WHERE status='unknown'")
    with pytest.raises(AmbiguousHttpOutcomeError):
        runner.resume("r")
    assert runner.db.get_operations("r")[1]["status"] == "unknown" and len(remote[1]) == 4


@pytest.mark.parametrize(("path", "error"), [("/redirect", HttpResponseError), ("/echo", ValueError)])
def test_http_rejects_redirect_and_secret_echo(workflow, remote, path, error):
    runner, request, doc = workflow
    read = doc["nodes"][1]["config"]
    read.update(path=path, pagination=None)
    change_manifest(request, doc)
    with pytest.raises(error):
        runner.run(request)
    assert [call[1] for call in remote[1]] == [path]
    with runner.db.connect(read_only=True) as conn:
        assert "credential-before-rotation" not in "\n".join(conn.iterdump())


@pytest.mark.parametrize("pages", [0, True, 101])
def test_zero_or_invalid_pagination(workflow, remote, pages):
    runner, request, _ = workflow
    remote[3]["pages"] = pages
    if type(pages) is int and pages == 0:
        assert runner.run(request).summary["passed_count"] == 0
    else:
        with pytest.raises(HttpResponseError):
            runner.run(request)
    assert len(remote[1]) == 1


@pytest.mark.parametrize("method", ["POST", "PUT", "PATCH", "DELETE"])
def test_single_write_uses_default_wire_identity(workflow, tmp_path, method):
    import hashlib

    runner, request, doc = workflow
    binding, = runner.environment.list_connectors()
    file = tmp_path / "mock.json"
    runner.environment.bind_connector(binding.model_copy(update={
        "transport_mode": "mock", "mock_state_path": str(file), "allowed_methods": ["GET", method],
        "idempotency_header_name": "X-Request-Key",
    }))
    doc["nodes"] = [doc["nodes"][0], dict(id="send", type="http_step", depends_on=["input"], config=dict(
        connector_slot="remote", method=method, path="/write", body_template={"value": "{param.filter}"}))]
    change_manifest(request, doc)
    runner.run(request)
    op, = runner.db.get_operations("r")
    key = hashlib.sha256(json.dumps(["r", "send", op["operation_key"]], separators=(",", ":")).encode()).hexdigest()
    assert key == op["operation_id"] == op["wire_idempotency_key"]
    assert json.loads(file.read_bytes())["receipts"] == {key: {"value": 7}}


def test_resume_restores_original_file_and_conservation_baseline(workflow, tmp_path):
    runner, request, doc = workflow
    source = tmp_path / "source.csv"
    source.write_text("id\n1\n2\n3\n", encoding="utf-8")
    doc["nodes"][0]["config"]["inputs"] = [{"key": "records", "kind": "csv"}]
    doc["nodes"][4]["config"]["conservation_rules"] = [
        {"kind": "row_count"}, {"kind": "numeric_sum", "field": "id", "tolerance": 0}]
    doc["nodes"].append(dict(id="check", type="python_step", depends_on=["gate"], config={"script": "steps/check.py"}))
    (request.package_dir / "steps/check.py").write_text(
        'from pathlib import Path\ndef main(ctx):\n'
        '    assert Path(ctx["input_paths"]["records"]).read_text().splitlines() == ["id","1","2","3"]\n'
        '    return {"records": ctx["inputs"]["records"]}\n', encoding="utf-8")
    change_manifest(request, doc)
    interrupted(runner, request.model_copy(update={"inputs": {"records": source}}))
    source.unlink()
    result = runner.resume("r")
    assert result.summary["conservation_passed"] and result.summary["nodes"]["check"]["rows_out"] == 3
    assert sum(e["status"] == "running" and e["node_id"] == "input" for e in result.events) == 1


def test_durable_mock_cli_and_api(workflow, tmp_path, capsys):
    runner, request, doc = workflow
    doc["nodes"][1]["config"]["pagination"] = None
    change_manifest(request, doc)
    file = tmp_path / "state.json"
    file.write_text(json.dumps({"responses": {"GET /read": {"items": [{"id": 1}, {"id": 2}]}},
                                "faults": [{"method": "POST", "path": "/write", "match_count": 2,
                                            "fault": "post_commit_disconnect"}]}), encoding="utf-8")
    cli = ["--data-dir", str(runner.db.db_path.parent), "--sandbox-mode", "subprocess_dev"]
    assert main(cli + ["env", "bind-connector", "--slot", "remote", "--base-url", "http://localhost",
                       "--paths", "/read,/write,/check", "--methods", "GET,POST", "--transport", "mock",
                       "--secret-env", "TEST_TOKEN", "--mock-state-path", str(file)]) == 0
    bound = json.loads(capsys.readouterr().out)
    assert main(cli + ["env", "list-connectors"]) == 0
    assert json.loads(capsys.readouterr().out) == {"connectors": [bound]}
    app = create_app(runner.db.db_path.parent, runner.sandbox.config)
    env = "/api/v1/environments/connectors"
    assert asgi(app, "POST", env, bound) == (200, bound)
    assert asgi(app, "GET", env) == (200, {"connectors": [bound]})
    interrupted(runner, request)
    assert len(json.loads(file.read_bytes())["receipts"]) == 2
    url = "/api/v1/runs"
    assert asgi(app, "GET", url + "/r/operations") == (200, runner.db.get_operations("r"))
    assert asgi(app, "POST", url + "/missing/resume")[0] == 404
    assert asgi(app, "POST", url + "/r/resume")[0] == 200
    assert asgi(app, "POST", url + "/r/resume")[0] == 409
    assert json.loads(file.read_bytes())["counts"] == {"GET /read": 1, "POST /write": 2, "GET /check": 1}
    state = json.loads(file.read_bytes())
    state.update(counts={}, receipts={})
    file.write_text(json.dumps(state), encoding="utf-8")
    with pytest.raises(HttpDisconnectError):
        runner.run(request.model_copy(update={"run_id": "next"}))
    assert main(cli + ["resume", "next"]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "completed"
