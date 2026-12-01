from __future__ import annotations

import json
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, validate_call

from .cas import validate_sha256
from .manifest import NodeType
from .sandbox import SandboxMode


_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    package_id TEXT NOT NULL,
    package_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'completed', 'failed')),
    executor_mode TEXT NOT NULL CHECK(executor_mode IN ('docker', 'subprocess_dev')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    summary_json TEXT,
    error_message TEXT
);
CREATE TABLE IF NOT EXISTS step_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    node_type TEXT NOT NULL CHECK(node_type IN ('input_form','python_step','llm_step','http_step','gate_step')),
    status TEXT NOT NULL CHECK(status IN ('queued','running','completed','failed')),
    rows_in INTEGER CHECK(rows_in >= 0),
    rows_out INTEGER CHECK(rows_out >= 0),
    rows_quarantined INTEGER CHECK(rows_quarantined >= 0),
    duration_ms INTEGER CHECK(duration_ms >= 0),
    message TEXT,
    timestamp TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quarantine_rows (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    row_index INTEGER NOT NULL CHECK(row_index >= 0),
    reason TEXT NOT NULL,
    raw_row_json TEXT NOT NULL,
    editable_columns_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    name TEXT NOT NULL,
    kind TEXT NOT NULL,
    file_path TEXT NOT NULL,
    sha256 TEXT NOT NULL CHECK(length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    size_bytes INTEGER NOT NULL CHECK(size_bytes >= 0),
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS step_events_run ON step_events(run_id, id);
CREATE INDEX IF NOT EXISTS quarantine_rows_run ON quarantine_rows(run_id, id);
CREATE INDEX IF NOT EXISTS artifacts_run ON artifacts(run_id, id);
"""


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _decode(row: sqlite3.Row) -> dict[str, Any]:
    record = dict(row)
    for key in row.keys():
        if key.endswith("_json"):
            value = record.pop(key)
            record[key[:-5]] = None if value is None else json.loads(value)
    return record


_strict = validate_call(config=ConfigDict(strict=True))
RunStatus = Literal["pending", "running", "completed", "failed"]
EventStatus = Literal["queued", "running", "completed", "failed"]


class _QuarantineRow(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    row_index: int = Field(ge=0)
    reason: str
    raw_row: dict[str, Any]
    editable_columns: list[str]


class Database:
    def __init__(self, db_path: Path):
        self.db_path = Path(db_path).resolve()

    @contextmanager
    def connect(self, read_only: bool = False) -> Iterator[sqlite3.Connection]:
        location = self.db_path.as_uri() + "?mode=ro" if read_only else str(self.db_path)
        with closing(sqlite3.connect(location, uri=read_only, timeout=30)) as conn:
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA busy_timeout = 30000")
            if not read_only:
                conn.execute("PRAGMA journal_mode = WAL")
            conn.execute("PRAGMA foreign_keys = ON")
            with conn:
                yield conn

    def init_schema(self) -> None:
        with self.connect() as conn:
            conn.executescript("BEGIN;\n" + _SCHEMA)

    @_strict
    def create_run(self, run_id: str, package_id: str, package_version: str,
                   executor_mode: str = SandboxMode.DOCKER.value, status: RunStatus = "pending") -> None:
        started = _now()
        finished = started if status in ("completed", "failed") else None
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO runs(run_id, package_id, package_version, status, executor_mode, started_at, finished_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (run_id, package_id, package_version, status, SandboxMode(executor_mode).value, started, finished),
            )

    @_strict
    def update_run(self, run_id: str, status: RunStatus, summary: Optional[dict[str, Any]] = None,
                   error_message: Optional[str] = None) -> None:
        terminal = status in ("completed", "failed")
        with self.connect() as conn:
            cursor = conn.execute(
                "UPDATE runs SET status=?, finished_at=CASE WHEN ? THEN COALESCE(finished_at, ?) END, "
                "summary_json=COALESCE(?, summary_json), error_message=? WHERE run_id=?",
                (status, terminal, _now(), _json(summary) if summary is not None else None, error_message, run_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(run_id)

    @_strict
    def delete_run(self, run_id: str) -> bool:
        with self.connect() as conn:
            return conn.execute("DELETE FROM runs WHERE run_id=?", (run_id,)).rowcount == 1

    def get_run(self, run_id: str) -> Optional[dict[str, Any]]:
        with self.connect(read_only=True) as conn:
            row = conn.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            return _decode(row) if row is not None else None

    def list_runs(self) -> list[dict[str, Any]]:
        with self.connect(read_only=True) as conn:
            return [_decode(row) for row in conn.execute("SELECT * FROM runs ORDER BY started_at DESC, run_id")]

    @_strict
    def append_step_event(self, run_id: str, node_id: str, node_type: str, status: EventStatus,
                          rows_in: Optional[int] = None, rows_out: Optional[int] = None,
                          rows_quarantined: Optional[int] = None, duration_ms: Optional[int] = None,
                          message: Optional[str] = None) -> int:
        with self.connect() as conn:
            return conn.execute(
                "INSERT INTO step_events(run_id,node_id,node_type,status,rows_in,rows_out,rows_quarantined,"
                "duration_ms,message,timestamp) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (run_id, node_id, NodeType(node_type).value, status, rows_in, rows_out,
                 rows_quarantined, duration_ms, message, _now()),
            ).lastrowid

    def _children(self, table: str, run_id: str) -> list[dict[str, Any]]:
        with self.connect(read_only=True) as conn:
            return [_decode(row) for row in conn.execute(f"SELECT * FROM {table} WHERE run_id=? ORDER BY id",
                                                         (run_id,))]

    def get_step_events(self, run_id: str) -> list[dict[str, Any]]:
        return self._children("step_events", run_id)

    @_strict
    def insert_quarantine_rows(self, run_id: str, node_id: str, rows: Iterable[dict[str, Any]]) -> None:
        created = _now()
        with self.connect() as conn:
            for item in rows:
                row = _QuarantineRow.model_validate(item)
                conn.execute(
                    "INSERT INTO quarantine_rows(run_id,node_id,row_index,reason,raw_row_json,"
                    "editable_columns_json,created_at) VALUES (?,?,?,?,?,?,?)",
                    (run_id, node_id, row.row_index, row.reason, _json(row.raw_row), _json(row.editable_columns), created),
                )

    def get_quarantine_rows(self, run_id: str) -> list[dict[str, Any]]:
        return self._children("quarantine_rows", run_id)

    @_strict
    def record_artifact(self, run_id: str, name: str, kind: str, file_path: str, sha256: str,
                        size_bytes: int) -> int:
        with self.connect() as conn:
            return conn.execute(
                "INSERT INTO artifacts(run_id,name,kind,file_path,sha256,size_bytes,created_at) VALUES (?,?,?,?,?,?,?)",
                (run_id, name, kind, file_path, validate_sha256(sha256), size_bytes, _now()),
            ).lastrowid

    def get_artifacts(self, run_id: str) -> list[dict[str, Any]]:
        return self._children("artifacts", run_id)
