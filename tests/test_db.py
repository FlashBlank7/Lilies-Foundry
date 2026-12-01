from __future__ import annotations

import sqlite3
from concurrent.futures import ThreadPoolExecutor

import pytest

from lilies.db import Database


@pytest.fixture
def db(tmp_path):
    database = Database(tmp_path / "state #01.db")
    database.init_schema()
    database.init_schema()
    return database


def test_connection_settings_and_transactions(db):
    with db.connect() as write:
        assert write.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert write.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        assert write.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    with pytest.raises(sqlite3.ProgrammingError):
        write.execute("SELECT 1")
    with db.connect(read_only=True) as read:
        assert read.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert read.execute("PRAGMA busy_timeout").fetchone()[0] == 30000
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            read.execute("DELETE FROM runs")
    db.create_run("keep", "pkg", "1")
    with pytest.raises(RuntimeError):
        with db.connect() as write:
            write.execute("DELETE FROM runs")
            raise RuntimeError()
    assert db.get_run("keep") is not None


def test_read_only_does_not_create_database(tmp_path):
    path = tmp_path / "missing.db"
    with pytest.raises(sqlite3.OperationalError):
        with Database(path).connect(read_only=True):
            pass
    assert not path.exists()


def test_runs(db):
    assert db.get_run("missing") is None
    with pytest.raises(KeyError):
        db.update_run("missing", "running")
    db.create_run("r1", "p", "2", executor_mode="subprocess_dev")
    with pytest.raises(sqlite3.IntegrityError):
        db.create_run("r1", "p", "2")
    run = db.get_run("r1")
    assert (run["package_id"], run["package_version"], run["status"], run["executor_mode"]) == (
        "p", "2", "pending", "subprocess_dev")
    assert run["started_at"] and run["finished_at"] is None
    db.update_run("r1", "running")
    db.update_run("r1", "completed", summary={"count": 2})
    completed = db.get_run("r1")
    assert completed["finished_at"] and completed["summary"] == {"count": 2}
    db.create_run("r2", "p", "3")
    db.update_run("r2", "failed", error_message="input rejected")
    assert db.get_run("r2")["error_message"] == "input rejected"
    assert {run["run_id"] for run in db.list_runs()} == {"r1", "r2"}


def test_child_records_and_cascade(db):
    db.create_run("r", "p", "1")
    db.create_run("other", "p", "1")
    first = db.append_step_event("r", "check", "gate_step", "queued")
    last = db.append_step_event("r", "check", "gate_step", "completed", rows_in=3, rows_out=2,
                                rows_quarantined=1, duration_ms=10, message="done")
    db.append_step_event("other", "check", "gate_step", "running")
    events = db.get_step_events("r")
    assert [row["id"] for row in events] == [first, last]
    assert [events[1][key] for key in ("rows_in", "rows_out", "rows_quarantined", "duration_ms", "message")
            ] == [3, 2, 1, 10, "done"]
    assert events[1]["timestamp"] and events[0]["rows_out"] is None
    bad = dict(row_index=2, reason="missing value", raw_row={"col": None}, editable_columns=["col"])
    db.insert_quarantine_rows("r", "check", [bad])
    row, = db.get_quarantine_rows("r")
    assert all(row[key] == value for key, value in bad.items())
    assert row["status"] == "pending" and row["created_at"]
    digest = "a" * 64
    ident = db.record_artifact("r", "result", "json", "result.json", digest, 12)
    artifact, = db.get_artifacts("r")
    assert [artifact[key] for key in ("id", "name", "kind", "file_path", "sha256", "size_bytes")
            ] == [ident, "result", "json", "result.json", digest, 12]
    assert db.delete_run("r") is True
    assert db.get_run("r") is None
    assert db.delete_run("r") is False
    assert db.get_step_events("r") == db.get_quarantine_rows("r") == db.get_artifacts("r") == []
    assert len(db.get_step_events("other")) == 1


def test_batch_rollback_and_constraints(db):
    db.create_run("r", "p", "1")
    row = dict(row_index=0, reason="empty", raw_row={}, editable_columns=[])
    with pytest.raises(ValueError):
        db.insert_quarantine_rows("r", "n", [row, dict(row, editable_columns="col")])
    assert db.get_quarantine_rows("r") == []
    with pytest.raises(sqlite3.IntegrityError):
        db.append_step_event("missing", "n", "gate_step", "running")
    with pytest.raises(ValueError):
        db.update_run("r", "unknown")
    with pytest.raises(ValueError):
        db.append_step_event("r", "n", "gate_step", "completed", rows_in=True)
    with pytest.raises(ValueError):
        db.record_artifact("r", "a", "json", "a", "invalid", 1)
    with db.connect() as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE runs SET status='other'")
    assert db.get_run("r")["status"] == "pending"


def test_concurrent_event_writers(db):
    db.create_run("r", "p", "1")
    with ThreadPoolExecutor(max_workers=4) as pool:
        ids = list(pool.map(lambda i: db.append_step_event("r", str(i), "python_step", "queued"), range(12)))
    assert {row["id"] for row in db.get_step_events("r")} == set(ids)
