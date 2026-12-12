from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing, contextmanager, suppress
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event, Thread
from typing import Any, Iterable, Iterator, Literal, Optional

from pydantic import BaseModel, ConfigDict, Field, validate_call

from .cas import validate_sha256
from .manifest import (ActivePackages, LoadedPackage, NodeType, ResumeIntegrityError, compute_package_digest,
                       load_package, registration_digests)
from .sandbox import SandboxMode


_RUNS = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY NOT NULL,
    package_id TEXT NOT NULL,
    package_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'completed', 'failed', 'interrupted')),
    executor_mode TEXT NOT NULL CHECK(executor_mode IN ('docker', 'subprocess_dev')),
    started_at TEXT NOT NULL,
    finished_at TEXT,
    summary_json TEXT,
    error_message TEXT,
    manifest_sha256 TEXT,
    package_dir TEXT,
    request_snapshot_json TEXT,
    resume_claim_token TEXT,
    resume_claimed_at TEXT,
    worker_pid INTEGER,
    lease_expires_at TEXT,
    parent_run_id TEXT REFERENCES runs(run_id) ON DELETE SET NULL
)
"""

_SCHEMA = """
CREATE TABLE IF NOT EXISTS registered_models (
    model_id TEXT PRIMARY KEY NOT NULL,
    provider_kind TEXT NOT NULL CHECK(provider_kind IN ('openai_compatible','vllm','llama_cpp','mock')),
    endpoint_url TEXT,
    served_model_name TEXT NOT NULL,
    auth_secret_ref TEXT,
    base_blob_sha256 TEXT CHECK(length(base_blob_sha256)=64 AND base_blob_sha256 NOT GLOB '*[^0-9a-f]*'),
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS registered_adapters (
    adapter_id TEXT PRIMARY KEY NOT NULL,
    slot_name TEXT NOT NULL UNIQUE,
    base_model_id TEXT NOT NULL REFERENCES registered_models(model_id) ON DELETE CASCADE,
    blob_sha256 TEXT NOT NULL CHECK(length(blob_sha256)=64 AND blob_sha256 NOT GLOB '*[^0-9a-f]*'),
    expected_contract_hash TEXT NOT NULL CHECK(length(expected_contract_hash)=64 AND expected_contract_hash NOT GLOB '*[^0-9a-f]*'),
    adapter_metadata_json TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS registered_packages (package_dir TEXT PRIMARY KEY NOT NULL);
CREATE TABLE IF NOT EXISTS active_packages (
    package_id TEXT PRIMARY KEY NOT NULL,
    package_version TEXT NOT NULL,
    package_dir TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS package_versions (
    package_id TEXT NOT NULL,
    package_version TEXT NOT NULL,
    archive_sha256 TEXT NOT NULL CHECK(length(archive_sha256)=64 AND archive_sha256 NOT GLOB '*[^0-9a-f]*'),
    executable_sha256 TEXT NOT NULL CHECK(length(executable_sha256)=64 AND executable_sha256 NOT GLOB '*[^0-9a-f]*'),
    PRIMARY KEY(package_id,package_version)
);
CREATE TABLE IF NOT EXISTS package_installations (
    package_dir TEXT PRIMARY KEY NOT NULL,
    package_id TEXT NOT NULL,
    package_version TEXT NOT NULL,
    executable_sha256 TEXT NOT NULL CHECK(length(executable_sha256)=64 AND executable_sha256 NOT GLOB '*[^0-9a-f]*')
);
CREATE TABLE IF NOT EXISTS copilot_policy (
    singleton INTEGER PRIMARY KEY CHECK(singleton=1),
    copilot_allowed_tools_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS connector_bindings (
    slot_name TEXT PRIMARY KEY NOT NULL,
    base_url TEXT NOT NULL,
    allowed_methods_json TEXT NOT NULL,
    allowed_path_prefixes_json TEXT NOT NULL,
    auth_header_name TEXT NOT NULL,
    auth_scheme TEXT NOT NULL,
    secret_ref TEXT,
    idempotency_header_name TEXT NOT NULL,
    transport_mode TEXT NOT NULL CHECK(transport_mode IN ('http','mock')),
    mock_state_path TEXT,
    timeout_seconds REAL NOT NULL CHECK(timeout_seconds > 0)
);
CREATE TABLE IF NOT EXISTS node_checkpoints (
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    node_type TEXT NOT NULL CHECK(node_type IN ('input_form','python_step','llm_step','http_step','gate_step')),
    output_json TEXT NOT NULL,
    context_json TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    completed_at TEXT NOT NULL,
    PRIMARY KEY(run_id, node_id)
);
CREATE TABLE IF NOT EXISTS http_operations (
    operation_id TEXT PRIMARY KEY NOT NULL CHECK(length(operation_id)=64),
    run_id TEXT NOT NULL REFERENCES runs(run_id) ON DELETE CASCADE,
    node_id TEXT NOT NULL,
    operation_key TEXT NOT NULL,
    wire_idempotency_key TEXT NOT NULL,
    request_fingerprint TEXT NOT NULL CHECK(length(request_fingerprint)=64),
    status TEXT NOT NULL CHECK(status IN ('sending','unknown','completed')),
    receipt_json TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(run_id,node_id,wire_idempotency_key)
);
CREATE INDEX IF NOT EXISTS http_operations_run ON http_operations(run_id,node_id);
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
    source_row_index INTEGER NOT NULL CHECK(typeof(source_row_index)='integer' AND source_row_index >= 0),
    reason TEXT NOT NULL,
    raw_row_json TEXT NOT NULL,
    editable_columns_json TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    edited_values_json TEXT,
    updated_at TEXT,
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


_LEASE_SECONDS = 60


def _lease_expiry() -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=_LEASE_SECONDS)).isoformat()


def _worker_alive(pid: Optional[int]) -> bool:
    if pid is None or pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        # os.kill(pid, 0) can terminate a Windows process. Only request wait access.
        import _winapi
        try:
            handle = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, pid)
        except OSError as exc:
            return exc.winerror != 87  # Invalid PID. Access denied is inconclusive.
        try:
            return _winapi.WaitForSingleObject(handle, 0) == _winapi.WAIT_TIMEOUT
        finally:
            _winapi.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    with suppress(OSError):
        state = Path(f"/proc/{pid}/stat").read_bytes().rpartition(b")")[2].split()[:1]
        if state == [b"Z"]:
            return False
    return True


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
RunStatus = Literal["pending", "running", "completed", "failed", "interrupted"]
EventStatus = Literal["queued", "running", "completed", "failed"]


class _QuarantineRow(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    row_index: int = Field(ge=0)
    source_row_index: int = Field(ge=0)
    reason: str
    raw_row: dict[str, Any]
    editable_columns: list[str]


class Database:
    @staticmethod
    def active_packages(conn: sqlite3.Connection) -> ActivePackages:
        selected = {key: (version, path) for key, version, path in conn.execute(
            "SELECT package_id,package_version,package_dir FROM active_packages")}
        versions = {(key, version): digest for key, version, digest in conn.execute(
            "SELECT package_id,package_version,executable_sha256 FROM package_versions")}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='package_installations'").fetchone():
            pins = conn.execute("SELECT package_dir,package_id,package_version,executable_sha256 FROM package_installations")
        else:
            pins = Database._legacy_installations(conn)
        return ActivePackages(selected, versions, {Path(path): (key, version, digest) for path, key, version, digest in pins})

    @staticmethod
    def installation_at(conn: sqlite3.Connection, directory: Path) -> Optional[sqlite3.Row]:
        pin = conn.execute("SELECT package_id,package_version,executable_sha256 FROM package_installations "
                           "WHERE package_dir=?", (os.path.normcase(str(directory)),)).fetchone()
        if pin is None:
            pin = conn.execute("SELECT a.package_id,a.package_version,v.executable_sha256 FROM active_packages a "
                               "LEFT JOIN package_versions v USING(package_id,package_version) WHERE a.package_dir=?",
                               (str(directory),)).fetchone()
        if pin is None and directory.parent.parent.parent.name == ".versions":
            # Staged imports encode their registered identity in the destination directory.
            pin = conn.execute("SELECT package_id,package_version,executable_sha256 FROM package_versions "
                               "WHERE package_id=? AND package_version=?",
                               (directory.parent.parent.name, directory.parent.name)).fetchone()
        return pin

    @staticmethod
    def _legacy_installations(conn: sqlite3.Connection) -> Iterator[tuple[str, str, str, str]]:
        # Older registries stored version digests and only the currently selected path.
        for key, active_version, selected in conn.execute(
                "SELECT package_id,package_version,package_dir FROM active_packages"):
            active = Path(selected).resolve()
            staged = active.parent.parent.parent
            root = staged.parent if staged.name == ".versions" else active.parent
            for version, digest in conn.execute(
                    "SELECT package_version,executable_sha256 FROM package_versions WHERE package_id=?", (key,)):
                if version == active_version:
                    path = active
                elif any((root / ".versions" / key / version).glob("*.lilies")):
                    continue  # The versioned layout already binds both components.
                else:
                    # The archive basename can change between releases. Prefer the recorded
                    # run path, then the executable digest, before using the standard layout.
                    historical = conn.execute("SELECT DISTINCT package_dir FROM runs WHERE package_id=? "
                                              "AND package_version=? AND manifest_sha256=? AND package_dir IS NOT NULL",
                                              (key, version, digest))
                    path = next((p for (name,) in historical if (p := Path(name)).parent == root), None)
                    if path is None:
                        for candidate in root.glob("*.lilies"):
                            with suppress(OSError, RuntimeError, ValueError):
                                if compute_package_digest(candidate) == digest:
                                    path = candidate
                                    break
                    if path is None:
                        path = root / active.name
                        if path == active:
                            continue
                yield os.path.normcase(str(path)), key, version, digest

    @staticmethod
    def verify_installation(conn: sqlite3.Connection, directory: Path, package_id: str, version: str,
                            digest: str, *, require_active: bool) -> None:
        identity = (package_id, version)
        pin = Database.installation_at(conn, directory)
        if pin and (tuple(pin[:2]) != identity or pin[2] is not None and pin[2] != digest):
            raise ResumeIntegrityError("installed version content changed")
        version_pin = conn.execute("SELECT executable_sha256 FROM package_versions WHERE package_id=? AND package_version=?",
                                   identity).fetchone()
        if version_pin and version_pin[0] != digest:
            raise ResumeIntegrityError("installed version content changed")
        if require_active:
            active = conn.execute("SELECT package_version,package_dir FROM active_packages WHERE package_id=?",
                                  (package_id,)).fetchone()
            staged = directory.parent.parent.parent.name == ".versions"
            if (active and (active[0] != version or Path(active[1]) != directory)
                    or active is None and (staged or version_pin is not None)):
                raise ResumeIntegrityError("package active version has changed; refresh catalog")

    @staticmethod
    def load_installation(conn: sqlite3.Connection, directory: Path, *, require_active: bool = False) -> tuple[LoadedPackage, str]:
        directory = directory.resolve()
        pin = Database.installation_at(conn, directory)
        try:
            package = load_package(directory)
            digest = compute_package_digest(directory, expected_manifest=package.manifest_sha256)
        except (ValueError, OSError, RuntimeError) as exc:
            if pin or conn.execute("SELECT 1 FROM registered_packages WHERE package_dir=?", (str(directory),)).fetchone():
                raise ResumeIntegrityError("installed version content changed") from exc
            raise
        Database.verify_installation(conn, directory, package.manifest.package_id, package.manifest.version,
                                     digest, require_active=require_active)
        return package, digest

    @staticmethod
    def _pin_installation(conn: sqlite3.Connection, package: LoadedPackage, digest: str) -> None:
        directory = package.package_dir.resolve()
        identity = (package.manifest.package_id, package.manifest.version)
        Database.verify_installation(conn, directory, *identity, digest, require_active=False)
        if conn.execute("SELECT 1 FROM package_installations WHERE package_id=? AND package_version=? AND package_dir<>?",
                        (*identity, os.path.normcase(str(directory)))).fetchone():
            raise ValueError("same package version already registered at another path")
        conn.execute("INSERT OR IGNORE INTO package_installations VALUES (?,?,?,?)",
                     (os.path.normcase(str(directory)), *identity, digest))

    @staticmethod
    def register_package(conn: sqlite3.Connection, package: LoadedPackage, *, activate: bool) -> None:
        archive_digest, digest = registration_digests(package)
        Database._pin_installation(conn, package, digest)
        identity = (package.manifest.package_id, package.manifest.version)
        conn.execute("INSERT OR IGNORE INTO package_versions VALUES (?,?,?,?)", (*identity, archive_digest, digest))
        conn.execute("INSERT OR IGNORE INTO registered_packages VALUES (?)", (str(package.package_dir),))
        if activate:
            Database._set_active(conn, package)

    @staticmethod
    def pin_installation(conn: sqlite3.Connection, package: LoadedPackage) -> None:
        digest = compute_package_digest(package.package_dir, expected_manifest=package.manifest_sha256)
        Database._pin_installation(conn, package, digest)

    @staticmethod
    def activate_package(conn, package: LoadedPackage):
        Database.pin_installation(conn, package)
        Database._set_active(conn, package)

    @staticmethod
    def _set_active(conn: sqlite3.Connection, package: LoadedPackage) -> None:
        conn.execute("INSERT INTO active_packages(package_id,package_version,package_dir,updated_at) VALUES (?,?,?,?) "
                     "ON CONFLICT(package_id) DO UPDATE SET package_version=excluded.package_version,"
                     "package_dir=excluded.package_dir,updated_at=excluded.updated_at",
                     (package.manifest.package_id, package.manifest.version, str(package.package_dir), _now()))

    def __init__(self, db_path: Path):
        self.db_path = Path(db_path).resolve()
        self._worker = ContextVar("active_run_claim", default=None)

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
            # Rebuild the M1 status CHECK under a single writer lock, preserving child rows.
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("BEGIN IMMEDIATE")
            columns = [row["name"] for row in conn.execute("PRAGMA table_info(runs)")]
            if columns and "manifest_sha256" not in columns:
                objects = list(conn.execute("SELECT sql FROM sqlite_master WHERE tbl_name='runs' "
                                            "AND type IN ('index','trigger') AND sql IS NOT NULL"))
                conn.execute(_RUNS.replace("EXISTS runs", "EXISTS runs_m2"))
                names = ", ".join(columns)
                conn.execute(f"INSERT INTO runs_m2 ({names}) SELECT {names} FROM runs")
                conn.execute("DROP TABLE runs")
                conn.execute("ALTER TABLE runs_m2 RENAME TO runs")
                for obj in objects:
                    conn.execute(obj["sql"])
            else:
                conn.execute(_RUNS)
                if columns and "worker_pid" not in columns:
                    conn.execute("ALTER TABLE runs ADD COLUMN worker_pid INTEGER")
                if columns and "lease_expires_at" not in columns:
                    conn.execute("ALTER TABLE runs ADD COLUMN lease_expires_at TEXT")
                if columns and "parent_run_id" not in columns:
                    conn.execute("ALTER TABLE runs ADD COLUMN parent_run_id TEXT REFERENCES runs(run_id) ON DELETE SET NULL")
            migrate_installations = not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='package_installations'").fetchone()
            for statement in _SCHEMA.strip().split(";"):
                if statement.strip():
                    conn.execute(statement)
            if migrate_installations:
                conn.executemany("INSERT OR IGNORE INTO package_installations VALUES (?,?,?,?)",
                                 self._legacy_installations(conn))
            model_columns = {row["name"] for row in conn.execute("PRAGMA table_info(registered_models)")}
            if "mock_responses_json" not in model_columns:
                conn.execute("ALTER TABLE registered_models ADD COLUMN mock_responses_json TEXT "
                             "CHECK(mock_responses_json IS NULL OR provider_kind='mock')")
            review_columns = {row["name"] for row in conn.execute("PRAGMA table_info(quarantine_rows)")}
            if "source_row_index" not in review_columns:
                conn.execute("ALTER TABLE quarantine_rows ADD COLUMN source_row_index INTEGER NOT NULL DEFAULT 0 "
                             "CHECK(typeof(source_row_index)='integer' AND source_row_index >= 0)")
                conn.execute("UPDATE quarantine_rows SET source_row_index=row_index")
            for column in ("edited_values_json", "updated_at"):
                if column not in review_columns:
                    conn.execute(f"ALTER TABLE quarantine_rows ADD COLUMN {column} TEXT")
            if conn.execute("PRAGMA foreign_key_check").fetchone():
                raise sqlite3.IntegrityError("invalid run references")

    @_strict
    def create_run(self, run_id: str, package_id: str, package_version: str,
                   executor_mode: str = SandboxMode.DOCKER.value, status: RunStatus = "pending", *,
                   manifest_sha256: Optional[str] = None, package_dir: Optional[str] = None,
                   request_snapshot: Optional[dict[str, Any]] = None, claim_token: Optional[str] = None,
                   parent_run_id: Optional[str] = None, reviews: Optional[dict[int, tuple[str, dict[str, Any]]]] = None,
                   preflight_failure: Optional[tuple[str, NodeType, str]] = None,
                   fresh_admission: bool = False) -> None:
        started = _now()
        finished = started if status in ("completed", "failed", "interrupted") else None
        with self.connect() as conn:
            if fresh_admission or parent_run_id is not None:
                conn.execute("BEGIN IMMEDIATE")
            if fresh_admission:
                if package_dir is None or manifest_sha256 is None:
                    raise ValueError("fresh admission requires a package directory and executable digest")
                self.verify_installation(conn, Path(package_dir).resolve(), package_id, package_version,
                                         manifest_sha256, require_active=True)
            if parent_run_id is not None:
                current = {row["id"]: (row["updated_at"], row["edited_values_json"]) for row in conn.execute(
                    "SELECT id,updated_at,edited_values_json FROM quarantine_rows WHERE run_id=? AND status='reviewed'",
                    (parent_run_id,))}
                expected = {key: (stamp, _json(values)) for key, (stamp, values) in (reviews or {}).items()}
                if not current or current != expected:
                    raise ValueError("review selection changed; refresh before resubmitting")
                conn.execute("UPDATE quarantine_rows SET status='resubmitted',updated_at=? WHERE run_id=? "
                             "AND status='reviewed'", (started, parent_run_id))
            conn.execute(
                "INSERT INTO runs(run_id, package_id, package_version, status, executor_mode, started_at, finished_at, "
                "manifest_sha256,package_dir,request_snapshot_json,resume_claim_token,worker_pid,lease_expires_at,parent_run_id) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (run_id, package_id, package_version, status, SandboxMode(executor_mode).value, started, finished,
                 manifest_sha256, package_dir, _json(request_snapshot) if request_snapshot is not None else None,
                 claim_token, os.getpid() if status == "running" else None, _lease_expiry() if status == "running" else None,
                 parent_run_id),
            )
            if preflight_failure is not None:
                if status != "failed":
                    raise ValueError("preflight failure requires a failed run")
                node_id, node_type, message = preflight_failure
                conn.execute("UPDATE runs SET error_message=? WHERE run_id=?", (message, run_id))
                conn.execute("INSERT INTO step_events(run_id,node_id,node_type,status,message,timestamp) "
                             "VALUES (?,?,?,'failed',?,?)", (run_id, node_id, node_type.value, message, started))

    @_strict
    def update_run(self, run_id: str, status: RunStatus, summary: Optional[dict[str, Any]] = None,
                   error_message: Optional[str] = None) -> None:
        terminal = status in ("completed", "failed", "interrupted")
        with self._worker_write() as conn:
            cursor = conn.execute(
                "UPDATE runs SET status=?, finished_at=CASE WHEN ? THEN COALESCE(finished_at, ?) END, "
                "summary_json=COALESCE(?, summary_json), error_message=?, "
                "resume_claim_token=CASE WHEN ? THEN NULL ELSE resume_claim_token END, "
                "worker_pid=?,lease_expires_at=? WHERE run_id=?",
                (status, terminal, _now(), _json(summary) if summary is not None else None, error_message, terminal,
                 os.getpid() if status == "running" else None, _lease_expiry() if status == "running" else None, run_id),
            )
            if cursor.rowcount == 0:
                raise KeyError(run_id)

    @_strict
    def delete_run(self, run_id: str) -> bool:
        with self.connect() as conn:
            return conn.execute("DELETE FROM runs WHERE run_id=?", (run_id,)).rowcount == 1

    @_strict
    def claim_resume(self, run_id: str, claim_token: str) -> bool:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute("SELECT status,worker_pid FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if row is None or row["status"] not in ("running", "failed", "interrupted"):
                return False
            if row["status"] == "running" and _worker_alive(row["worker_pid"]):
                return False
            return conn.execute(
                "UPDATE runs SET status='running',resume_claim_token=?,resume_claimed_at=?,finished_at=NULL,"
                "error_message=NULL,worker_pid=?,lease_expires_at=? WHERE run_id=?",
                (claim_token, _now(), os.getpid(), _lease_expiry(), run_id),
            ).rowcount == 1

    @contextmanager
    def worker_lease(self, run_id: str, claim_token: str) -> Iterator[None]:
        stopped = Event()

        def renew() -> None:
            while not stopped.wait(_LEASE_SECONDS / 3):
                with self.connect() as conn:
                    if not conn.execute("UPDATE runs SET lease_expires_at=? WHERE run_id=? AND resume_claim_token=?",
                                        (_lease_expiry(), run_id, claim_token)).rowcount:
                        return

        heartbeat = Thread(target=renew, daemon=True)
        heartbeat.start()
        owner = self._worker.set((run_id, claim_token))
        try:
            yield
        except BaseException:
            # Status recording can itself fail. Release ownership without overwriting the last event's status.
            with self.connect() as conn:
                conn.execute("UPDATE runs SET resume_claim_token=NULL,worker_pid=NULL,lease_expires_at=NULL "
                             "WHERE run_id=? AND resume_claim_token=?", (run_id, claim_token))
            raise
        finally:
            self._worker.reset(owner)
            stopped.set()
            heartbeat.join()

    @contextmanager
    def _worker_write(self) -> Iterator[sqlite3.Connection]:
        with self.connect() as conn:
            claim = self._worker.get()
            if claim is not None:
                conn.execute("BEGIN IMMEDIATE")
                if not conn.execute("SELECT 1 FROM runs WHERE run_id=? AND resume_claim_token=?", claim).fetchone():
                    raise RuntimeError("worker lease was reclaimed")
            yield conn

    def checkpoints(self, run_id: str) -> dict[str, dict[str, Any]]:
        with self.connect(read_only=True) as conn:
            return {row["node_id"]: _decode(row) for row in conn.execute(
                "SELECT * FROM node_checkpoints WHERE run_id=?", (run_id,))}

    def complete_node(self, run_id: str, node_id: str, node_type: str, output: dict, context: dict,
                      metrics: dict, artifacts: list, quarantine: list) -> int:
        with self._worker_write() as conn:
            now = _now()
            conn.execute("INSERT INTO node_checkpoints VALUES (?,?,?,?,?,?,?)",
                         (run_id, node_id, node_type, _json(output), _json(context), _json(metrics), now))
            self._insert_rows(conn, run_id, node_id, quarantine, now)
            if "contract_warning" in metrics:
                stored = conn.execute("SELECT summary_json FROM runs WHERE run_id=?", (run_id,)).fetchone()
                summary = json.loads(stored[0]) if stored[0] else {}
                summary.setdefault("contract_warnings", {})[node_id] = metrics["contract_warning"]
                conn.execute("UPDATE runs SET summary_json=? WHERE run_id=?", (_json(summary), run_id))
            conn.executemany("INSERT INTO artifacts(run_id,name,kind,file_path,sha256,size_bytes,created_at) "
                             "VALUES (?,?,?,?,?,?,?)", [(run_id, *artifact, now) for artifact in artifacts])
            return conn.execute(
                "INSERT INTO step_events(run_id,node_id,node_type,status,rows_in,rows_out,rows_quarantined,"
                "duration_ms,timestamp,message) VALUES (?,?,?,'completed',?,?,?,?,?,?)",
                (run_id, node_id, node_type, metrics["rows_in"], metrics["rows_out"], metrics["rows_quarantined"],
                 metrics["duration_ms"], now, metrics.get("contract_warning")),
            ).lastrowid

    def get_operations(self, run_id: str) -> list[dict[str, Any]]:
        with self.connect(read_only=True) as conn:
            return [_decode(row) for row in conn.execute(
                "SELECT * FROM http_operations WHERE run_id=? ORDER BY rowid", (run_id,))]

    def begin_operation(self, run_id: str, node_id: str, operation_id: str, key: str,
                        wire_key: str, fingerprint: str) -> Optional[dict[str, Any]]:
        with self._worker_write() as conn:
            cursor = conn.execute(
                "INSERT INTO http_operations(operation_id,run_id,node_id,operation_key,wire_idempotency_key,"
                "request_fingerprint,status,updated_at) VALUES (?,?,?,?,?,?,'sending',?) "
                "ON CONFLICT(operation_id) DO NOTHING", (operation_id, run_id, node_id, key, wire_key, fingerprint, _now()))
            if not cursor.rowcount:
                return _decode(conn.execute("SELECT * FROM http_operations WHERE operation_id=?", (operation_id,)).fetchone())
            return None

    def inherit_operation(self, run_id, node_id, operation_id, key, previous_id):
        with self._worker_write() as conn:
            cursor = conn.execute(
                "INSERT INTO http_operations(operation_id,run_id,node_id,operation_key,wire_idempotency_key,"
                "request_fingerprint,status,receipt_json,updated_at) SELECT ?,?,?,?,wire_idempotency_key,"
                "request_fingerprint,status,receipt_json,? FROM http_operations WHERE operation_id=? AND node_id=? "
                "AND run_id=(SELECT parent_run_id FROM runs WHERE run_id=?) ON CONFLICT(operation_id) DO NOTHING",
                (operation_id, run_id, node_id, key, _now(), previous_id, node_id, run_id))
            if not cursor.rowcount and not conn.execute(
                    "SELECT 1 FROM http_operations WHERE operation_id=?", (operation_id,)).fetchone():
                raise ValueError("missing parent HTTP operation")

    def set_operation(self, operation_id: str, status: Literal["sending", "unknown", "completed"],
                      receipt: Any = None) -> None:
        with self._worker_write() as conn:
            conn.execute("UPDATE http_operations SET status=?,receipt_json=?,updated_at=? WHERE operation_id=?",
                         (status, _json(receipt), _now(), operation_id))

    def get_run(self, run_id: str, *, compact: bool = False) -> Optional[dict[str, Any]]:
        columns = ("run_id,package_id,package_version,package_dir,manifest_sha256,parent_run_id,status,executor_mode,"
                   "started_at,finished_at,error_message,summary_json") if compact else "*"
        with self.connect(read_only=True) as conn:
            row = conn.execute(f"SELECT {columns} FROM runs WHERE run_id=?", (run_id,)).fetchone()
            return _decode(row) if row is not None else None

    def list_runs(self, *, compact: bool = False) -> list[dict[str, Any]]:
        columns = "run_id,package_id,package_version,status,started_at" if compact else "*"
        with self.connect(read_only=True) as conn:
            return [_decode(row) for row in conn.execute(f"SELECT {columns} FROM runs ORDER BY started_at DESC, run_id")]

    @_strict
    def append_step_event(self, run_id: str, node_id: str, node_type: str, status: EventStatus,
                          rows_in: Optional[int] = None, rows_out: Optional[int] = None,
                          rows_quarantined: Optional[int] = None, duration_ms: Optional[int] = None,
                          message: Optional[str] = None) -> int:
        with self._worker_write() as conn:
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
        with self.connect() as conn:
            self._insert_rows(conn, run_id, node_id, rows, _now())

    @staticmethod
    def _insert_rows(conn: sqlite3.Connection, run_id: str, node_id: str,
                     rows: Iterable[dict[str, Any]], created: str) -> None:
        for item in rows:
            row = _QuarantineRow.model_validate({"source_row_index": item.get("row_index"), **item})
            conn.execute("INSERT INTO quarantine_rows(run_id,node_id,row_index,source_row_index,reason,raw_row_json,"
                         "editable_columns_json,created_at) VALUES (?,?,?,?,?,?,?,?)",
                         (run_id, node_id, row.row_index, row.source_row_index, row.reason, _json(row.raw_row),
                          _json(row.editable_columns), created))

    def get_quarantine_rows(self, run_id: str) -> list[dict[str, Any]]:
        return self._children("quarantine_rows", run_id)

    def review_row(self, run_id: str, row_id: int, updates: dict[str, Any]) -> dict[str, Any]:
        with self.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            query = "SELECT * FROM quarantine_rows WHERE run_id=? AND id=?"
            row = conn.execute(query, (run_id, row_id)).fetchone()
            if row is None:
                raise KeyError(row_id)
            record = _decode(row)
            if not updates or updates.keys() - set(record["editable_columns"]):
                raise ValueError("updates must contain only declared editable columns")
            merged = {**(record["edited_values"] or {}), **updates}
            conn.execute("UPDATE quarantine_rows SET edited_values_json=?,updated_at=?,status='reviewed' WHERE id=?",
                         (_json(merged), _now(), row_id))
            return _decode(conn.execute(query, (run_id, row_id)).fetchone())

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
