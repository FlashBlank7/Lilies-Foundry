from __future__ import annotations

import base64
import csv
import hashlib
import mimetypes
import os
import re
import tempfile
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from functools import lru_cache
from pathlib import Path, PureWindowsPath
from typing import Any, Optional, Union
from urllib.parse import quote

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from . import __version__
from .cas import BlobIntegrityError, BlobRecord
from .copilot import ChatRequest, OperatorCopilot
from .environment import ConnectorBinding, CopilotPolicy
from .manifest import ResumeIntegrityError, load_package
from .model_host import AdapterRegistration, MockModelRegistration, ModelRegistration, ModelUnavailableError, probe_model_environment
from .runner import (ResumeConflictError, RunPayload, RunRequest, RunResult, WorkflowRunner,
                     _STORED_UNMAPPED_SOURCE_INDEX, _output_directory, inspect_input, package_summary)
from .sandbox import SandboxConfig, SandboxUnavailableError


class _Ingest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source_path: Path = Field(strict=False)
    expected_sha256: Optional[str] = None


class _Package(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    package_dir: Path = Field(strict=False)


class _Upload(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)
    filename: str
    content_base64: str


class _Review(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)
    updates: dict[str, JsonValue]


class _Rerun(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    async_run: bool = False


class _RunSelection(RunPayload):
    package_dir: Optional[Path] = Field(default=None, strict=False)
    package_id: Optional[str] = Field(default=None, min_length=1)

    @model_validator(mode="after")
    def one_selector(self):
        if (self.package_id is None) == (self.package_dir is None):
            raise ValueError("provide exactly one package selector")
        return self


_MAX_UPLOAD = 32 * 1024 * 1024
_STATIC = Path(__file__).with_name("static")


def _package_info(path: Path) -> dict:
    package = load_package(path)
    doc = package.manifest.model_dump(mode="json")
    doc["nodes"] = [node.model_dump(mode="json") for node in package.manifest.topological_order()]
    return dict(doc, package_dir=str(package.package_dir))


def _quarantine_response(row: dict) -> dict:
    if row["source_row_index"] == _STORED_UNMAPPED_SOURCE_INDEX:
        row["source_row_index"] = -1
    return row


def appliance_app() -> FastAPI:
    return create_app(Path(os.environ.get("LILIES_DATA_DIR", "/app/data")),
                      packages_dir=Path(os.environ.get("LILIES_PACKAGES_DIR", "/app/packages")))


def create_app(data_dir: Path, sandbox_config: Optional[SandboxConfig] = None,
               packages_dir: Optional[Path] = None) -> FastAPI:
    enforce_catalog = packages_dir is not None
    packages_dir = (packages_dir or (Path("examples") if Path("examples").is_dir() else data_dir / "packages")).resolve()
    uploads = data_dir.absolute() / "uploads"
    runner = WorkflowRunner.from_data_dir(data_dir, sandbox_config)
    db = runner.db
    workers = ThreadPoolExecutor(max_workers=4, thread_name_prefix="lilies-run")

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        yield
        workers.shutdown(wait=True)

    app = FastAPI(title="Lilies", version=__version__, lifespan=lifespan)

    def inside_catalog(path: Path) -> bool:
        return path != packages_dir and path.is_relative_to(packages_dir)

    def checked_package(path: Path) -> Path:
        path = path.resolve()
        if enforce_catalog and not inside_catalog(path):
            raise HTTPException(403, "package is outside the deployed catalog")
        return path

    @app.get("/", include_in_schema=False)
    def workbench():
        return FileResponse(_STATIC / "index.html")

    @app.get("/static/{asset}", include_in_schema=False)
    def static_asset(asset: str):
        if asset not in ("app.js", "styles.css"):
            raise HTTPException(404, "unknown asset")
        return FileResponse(_STATIC / asset)

    @app.post("/api/v1/packages")
    def register_package(body: _Package):
        try:
            info = _package_info(checked_package(body.package_dir))
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc
        with db.connect() as conn:
            conn.execute("INSERT OR IGNORE INTO registered_packages VALUES (?)", (info["package_dir"],))
        return info

    def catalog(*, deployed_only=False):
        with db.connect(read_only=True) as conn:
            paths = {Path(row[0]) for row in conn.execute("SELECT package_dir FROM registered_packages")}
        paths.update(path.resolve() for path in packages_dir.glob("*.lilies") if path.is_dir())
        catalog, errors = [], []
        for path in sorted(paths):
            if (enforce_catalog or deployed_only) and not inside_catalog(path.resolve()):
                continue
            try:
                catalog.append(_package_info(path))
            except (ValueError, OSError) as exc:
                errors.append(dict(package_dir=str(path), error=str(exc)))
        return dict(packages=catalog, errors=errors)

    @app.get("/api/v1/packages")
    def packages():
        return catalog()

    def deployed_path(package_id: str) -> Path:
        matches = [Path(p["package_dir"]) for p in catalog(deployed_only=True)["packages"]
                   if p["package_id"] == package_id]
        if not matches:
            raise HTTPException(404, "unknown deployed package id")
        if len(matches) != 1:
            raise HTTPException(409, "ambiguous deployed package id")
        path = matches[0].resolve(strict=True)
        if not inside_catalog(path):
            raise HTTPException(403, "package is outside the deployed catalog")
        return path

    @lru_cache(maxsize=32)
    def upload_inventory(path: Path, mtime_ns: int, size: int):
        return inspect_input(path, inventory=True)

    def inventory(path: Path):
        stat = path.stat()
        return upload_inventory(path, stat.st_mtime_ns, stat.st_size)

    def save_upload(body: _Upload):
        name = PureWindowsPath(body.filename).name
        if (not name or len(name.encode("utf-8")) > 240 or PureWindowsPath(name).is_reserved()
                or re.search(r'[<>:"|?*\x00-\x1f]', name) or Path(name).suffix.lower() not in (".csv", ".xlsx", ".json")):
            raise HTTPException(400, "unsupported filename")
        try:
            content = base64.b64decode(body.content_base64, validate=True)
        except ValueError as exc:
            raise HTTPException(400, "invalid base64") from exc
        if len(content) > _MAX_UPLOAD:
            raise HTTPException(413, "file exceeds 32 MiB")
        token = uuid.uuid4().hex
        folder = _output_directory(uploads / token)
        staging = folder.with_name("." + token)
        staging.mkdir(mode=0o700, parents=True)
        path = staging / name
        try:
            path.write_bytes(content)
            info = inspect_input(path, inventory=True)
            staging.rename(folder)
        except (ValueError, OSError, csv.Error) as exc:
            path.unlink(missing_ok=True)
            staging.rmdir()
            raise HTTPException(400, str(exc)) from exc
        return dict(info, upload_id=token, filename=name, stored_path=str(folder / name))

    @app.post("/api/v1/uploads")
    async def upload(request: Request):
        # Bound the encoded request before parsing JSON, including chunked requests.
        limit = 4 * ((_MAX_UPLOAD + 2) // 3) + 4096
        body = bytearray()
        async for chunk in request.stream():
            if len(body) + len(chunk) > limit:
                raise HTTPException(413, "file exceeds 32 MiB")
            body.extend(chunk)
        try:
            parsed = _Upload.model_validate_json(body)
        except ValueError as exc:
            raise HTTPException(400, "expected filename and base64 content") from exc
        return await run_in_threadpool(save_upload, parsed)

    def upload_path(upload_id: str) -> Path:
        if not isinstance(upload_id, str) or not re.fullmatch(r"[0-9a-f]{32}", upload_id):
            raise HTTPException(400, "invalid upload id")
        try:
            directory = _output_directory(uploads / upload_id)
            files = list(directory.iterdir()) if directory.is_dir() else []
            if len(files) == 1 and _output_directory(files[0]).is_file():
                return files[0]
        except ValueError as exc:
            raise HTTPException(400, "invalid upload path") from exc
        raise HTTPException(404, "unknown upload")

    @app.get("/api/v1/uploads")
    def recent_uploads():
        recent = []
        for folder in uploads.glob("*"):
            if not re.fullmatch(r"[0-9a-f]{32}", folder.name):
                continue
            try:
                path = upload_path(folder.name)
                recent.append((path.stat().st_mtime_ns, folder.name, path))
            except (HTTPException, OSError):
                continue
        result = []
        for _, token, path in sorted(recent, reverse=True):
            try:
                info = inventory(path)
            except (OSError, ValueError, csv.Error):
                continue
            result.append(dict(upload_id=token, filename=path.name,
                               **{key: info[key] for key in ("kind", "sheets", "headers", "row_count")}))
            if len(result) == 32:
                break
        return result

    @app.get("/api/v1/uploads/{upload_id}/preview")
    def preview(upload_id: str, sheet: Optional[str] = None):
        try:
            return inspect_input(upload_path(upload_id), sheet)
        except (ValueError, OSError, csv.Error) as exc:
            raise HTTPException(400, str(exc)) from exc

    def resolve_request(body: _RunSelection, *, deployed_only: bool = False) -> RunRequest:
        if enforce_catalog or deployed_only:
            if "output_dir" in body.model_fields_set:
                raise HTTPException(403, "output_dir is managed by the appliance")
            if any(isinstance(value, str) for value in body.inputs.values()):
                raise HTTPException(403, "use an upload_id for file inputs")
        if body.package_dir is not None:
            path_to_package = checked_package(body.package_dir)
        else:
            path_to_package = deployed_path(body.package_id)
        inputs = dict(body.inputs)
        slots = None
        for key, value in inputs.items():
            if isinstance(value, dict) and set(value) == {"upload_id"}:
                path = upload_path(value["upload_id"])
                if slots is None:
                    package = execute(load_package, path_to_package)
                    slots = [s for n in package.manifest.nodes if n.type.value == "input_form"
                             for s in n.typed_config().inputs]
                kind = path.suffix[1:].lower()
                if any(s.kind != kind and (s.kind, kind) != ("records", "json") for s in slots if s.key == key):
                    raise HTTPException(400, "uploaded file type does not match input slot")
                inputs[key] = path
        return RunRequest(**dict(body.model_dump(exclude={"package_id"}), package_dir=path_to_package, inputs=inputs))

    @app.exception_handler(RequestValidationError)
    async def invalid_body(request: Request, exc: RequestValidationError) -> JSONResponse:
        return JSONResponse(status_code=400, content={"detail": [{"loc": error["loc"], "type": error["type"]}
                                                                 for error in exc.errors()]})

    @app.get("/health")
    def health():
        return dict(status="ok", version=__version__, sandbox_mode=runner.sandbox.config.mode)

    @app.post("/api/v1/blobs/ingest")
    def ingest(body: _Ingest) -> BlobRecord:
        try:
            return runner.blob_store.ingest_file(body.source_path, body.expected_sha256)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.get("/api/v1/blobs/{sha256}")
    def verify(sha256: str):
        try:
            path = runner.blob_store.resolve(sha256)
            return dict(sha256=sha256, valid=True, path=str(path), size_bytes=path.stat().st_size)
        except FileNotFoundError as exc:
            raise HTTPException(404, str(exc)) from exc
        except BlobIntegrityError as exc:
            raise HTTPException(409, str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/v1/packages/validate")
    def validate(body: _Package):
        try:
            return package_summary(checked_package(body.package_dir))
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/v1/environments/connectors")
    def bind_connector(body: ConnectorBinding) -> ConnectorBinding:
        return runner.environment.bind_connector(body)

    @app.get("/api/v1/environments/connectors")
    def list_connectors():
        return {"connectors": runner.environment.list_connectors()}

    @app.get("/api/v1/environments/copilot-policy")
    def get_copilot_policy() -> CopilotPolicy:
        return runner.environment.get_copilot_policy()

    @app.put("/api/v1/environments/copilot-policy")
    def set_copilot_policy(body: CopilotPolicy) -> CopilotPolicy:
        return runner.environment.set_copilot_policy(body)

    def execute(action, *args, **kwargs):
        try:
            return action(*args, **kwargs)
        except Exception as exc:
            if isinstance(exc, (ResumeConflictError, ResumeIntegrityError)):
                status = 409
            elif isinstance(exc, KeyError):
                status = 404
            elif isinstance(exc, NotImplementedError):
                status = 501
            elif isinstance(exc, (SandboxUnavailableError, ModelUnavailableError)):
                status = 503
            elif isinstance(exc, (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError)):
                status = 400
            elif isinstance(exc, RuntimeError) or hasattr(exc, "run_id"):
                status = 500
            else:
                raise
            detail = {"run_id": exc.run_id, "error": str(exc)} if hasattr(exc, "run_id") else str(exc)
            raise HTTPException(status, detail) from exc

    @app.get("/api/v1/models/probe")
    def models_probe():
        return probe_model_environment(data_dir, packages_dir=packages_dir)

    @app.get("/api/v1/models")
    def models():
        return runner.model_registry.list_models()

    @app.post("/api/v1/models")
    def register_model(body: Union[MockModelRegistration, ModelRegistration]):
        return execute(runner.model_registry.register_model, body)

    @app.post("/api/v1/models/adapters")
    def bind_adapter(body: AdapterRegistration):
        return execute(runner.model_registry.bind_adapter, body)

    def list_deployed_packages():
        result = []
        for p in catalog(deployed_only=True)["packages"]:
            nodes = runner.contract_health(load_package(Path(p["package_dir"])))
            states = {h["status"] for h in nodes.values()}
            status = next((s for s in ("red", "amber", "unpinned", "green") if s in states), "lite")
            result.append(dict(package_id=p["package_id"], name=p["name"], version=p["version"],
                               node_count=len(p["nodes"]), status=status, contract_health=nodes))
        return result

    def inspect_package_inputs(package_id):
        package = load_package(deployed_path(package_id))
        return {n.id: n.config for n in package.manifest.nodes if n.type.value == "input_form"}

    def trigger_package(package_id, inputs, **options):
        selection = _RunSelection(package_id=package_id, inputs=inputs, **options)
        result = runner.run(resolve_request(selection, deployed_only=True))
        return dict(run_id=result.run_id, status=result.status)

    copilot = OperatorCopilot(runner.model_host, list_deployed_packages, inspect_package_inputs, trigger_package, db)
    app.state.copilot = copilot

    @app.get("/api/v1/contracts/health")
    def contract_health(package_id: str):
        package = execute(load_package, deployed_path(package_id))
        return dict(package_id=package_id, nodes=execute(runner.contract_health, package), copilot=execute(copilot.health))

    @app.post("/api/v1/copilot/chat")
    def chat(body: ChatRequest):
        return execute(copilot.chat, body)

    @app.post("/api/v1/runs")
    def run(body: _RunSelection) -> RunResult:
        return execute(runner.run, resolve_request(body))

    def dispatch(prepared, background: bool):
        run_id, work = prepared
        if background:
            try:
                workers.submit(work)
            except RuntimeError as exc:
                db.update_run(run_id, "failed", error_message=str(exc))
                raise HTTPException(503, "worker unavailable") from exc
            return JSONResponse(status_code=202, content=dict(run_id=run_id, status="running"))
        return execute(work)

    @app.post("/api/v1/runs/async", status_code=202)
    def run_async(body: _RunSelection):
        return dispatch(execute(runner.prepare_run, resolve_request(body), background=True), True)

    @app.post("/api/v1/runs/{run_id}/resume")
    def resume(run_id: str) -> RunResult:
        stored = require_run(run_id)
        if enforce_catalog and stored["package_dir"]:
            checked_package(Path(stored["package_dir"]))
        return execute(runner.resume, run_id)

    @app.get("/api/v1/runs/{run_id}/operations")
    def operations(run_id: str):
        require_run(run_id)
        return db.get_operations(run_id)

    @app.get("/api/v1/runs")
    def list_runs(compact: bool = False):
        return {"runs": db.list_runs(compact=compact)}

    def require_run(run_id: str, *, compact: bool = True) -> dict[str, Any]:
        record = db.get_run(run_id, compact=compact)
        if record is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        return record

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: str, compact: bool = False):
        return {**require_run(run_id, compact=compact), "artifacts": db.get_artifacts(run_id)}

    @app.get("/api/v1/runs/{run_id}/events")
    def events(run_id: str):
        require_run(run_id)
        return db.get_step_events(run_id)

    @app.get("/api/v1/runs/{run_id}/quarantine")
    def quarantine(run_id: str):
        require_run(run_id)
        return [_quarantine_response(row) for row in db.get_quarantine_rows(run_id)]

    @app.patch("/api/v1/runs/{run_id}/quarantine/{quarantine_id}")
    def review(run_id: str, quarantine_id: int, body: _Review):
        return _quarantine_response(execute(db.review_row, run_id, quarantine_id, body.updates))

    @app.post("/api/v1/runs/{run_id}/quarantine/rerun")
    def rerun(run_id: str, body: _Rerun):
        stored = require_run(run_id)
        if enforce_catalog and stored["package_dir"]:
            checked_package(Path(stored["package_dir"]))
        return dispatch(execute(runner.prepare_rerun, run_id, background=body.async_run), body.async_run)

    @app.get("/api/v1/runs/{run_id}/artifacts/{artifact_id}/download")
    def download(run_id: str, artifact_id: str):
        run = require_run(run_id, compact=False)
        artifacts = db.get_artifacts(run_id)
        item = next((a for a in artifacts if str(a["id"]) == artifact_id), None)
        if item is None:
            item = next((a for a in artifacts if a["name"] == artifact_id), None)
        if item is None:
            raise HTTPException(404, "unknown artifact")
        root = Path((run["request_snapshot"] or {}).get("output_dir", runner.runs_root)) / run_id
        stream = tempfile.SpooledTemporaryFile(max_size=1024 * 1024)
        try:
            path = _output_directory(Path(item["file_path"]))
            if not path.is_relative_to(root.absolute()) or not path.is_file():
                raise ValueError("artifact missing or outside run directory")
            digest = hashlib.sha256()
            with path.open("rb") as src:
                while chunk := src.read(1024 * 1024):
                    digest.update(chunk)
                    stream.write(chunk)
            if digest.hexdigest() != item["sha256"] or stream.tell() != item["size_bytes"]:
                raise ValueError("artifact content has changed")
            stream.seek(0)
        except (OSError, ValueError) as exc:
            stream.close()
            raise HTTPException(409, str(exc)) from exc
        disposition = "attachment; filename*=UTF-8''" + quote(path.name, safe="")
        if re.fullmatch(r"[A-Za-z0-9_. -]+", path.name):
            disposition = f'attachment; filename="{path.name}"'
        return StreamingResponse(iter(lambda: stream.read(65536), b""),
                                 media_type=mimetypes.guess_type(path.name)[0] or "application/octet-stream",
                                 headers={"Content-Disposition": disposition, "Content-Length": str(item["size_bytes"])},
                                 background=BackgroundTask(stream.close))

    return app
