from __future__ import annotations

from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from . import __version__
from .cas import BlobIntegrityError, BlobRecord
from .environment import ConnectorBinding
from .manifest import ResumeIntegrityError
from .runner import ResumeConflictError, RunPayload, RunRequest, RunResult, WorkflowRunner, package_summary
from .sandbox import SandboxConfig, SandboxUnavailableError


class _Ingest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    source_path: Path = Field(strict=False)
    expected_sha256: Optional[str] = None


class _Package(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    package_dir: Path = Field(strict=False)


def create_app(data_dir: Path, sandbox_config: Optional[SandboxConfig] = None) -> FastAPI:
    runner = WorkflowRunner.from_data_dir(data_dir, sandbox_config)
    db = runner.db
    app = FastAPI(title="Lilies", version=__version__)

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
            return package_summary(body.package_dir)
        except (ValueError, OSError) as exc:
            raise HTTPException(400, str(exc)) from exc

    @app.post("/api/v1/environments/connectors")
    def bind_connector(body: ConnectorBinding) -> ConnectorBinding:
        return runner.environment.bind_connector(body)

    @app.get("/api/v1/environments/connectors")
    def list_connectors():
        return {"connectors": runner.environment.list_connectors()}

    def execute(action, argument) -> RunResult:
        try:
            return action(argument)
        except Exception as exc:
            if isinstance(exc, (ResumeConflictError, ResumeIntegrityError)):
                status = 409
            elif isinstance(exc, NotImplementedError):
                status = 501
            elif isinstance(exc, SandboxUnavailableError):
                status = 503
            elif isinstance(exc, (ValueError, FileNotFoundError, NotADirectoryError, IsADirectoryError)):
                status = 400
            elif isinstance(exc, RuntimeError) or hasattr(exc, "run_id"):
                status = 500
            else:
                raise
            detail = {"run_id": exc.run_id, "error": str(exc)} if hasattr(exc, "run_id") else str(exc)
            raise HTTPException(status, detail) from exc

    @app.post("/api/v1/runs")
    def run(body: RunPayload) -> RunResult:
        return execute(runner.run, RunRequest(**body.model_dump()))

    @app.post("/api/v1/runs/{run_id}/resume")
    def resume(run_id: str) -> RunResult:
        require_run(run_id)
        return execute(runner.resume, run_id)

    @app.get("/api/v1/runs/{run_id}/operations")
    def operations(run_id: str):
        require_run(run_id)
        return db.get_operations(run_id)

    @app.get("/api/v1/runs")
    def list_runs():
        return {"runs": db.list_runs()}

    def require_run(run_id: str) -> dict[str, Any]:
        record = db.get_run(run_id)
        if record is None:
            raise HTTPException(404, f"unknown run: {run_id}")
        return record

    @app.get("/api/v1/runs/{run_id}")
    def get_run(run_id: str):
        return {**require_run(run_id), "artifacts": db.get_artifacts(run_id)}

    @app.get("/api/v1/runs/{run_id}/events")
    def events(run_id: str):
        require_run(run_id)
        return db.get_step_events(run_id)

    @app.get("/api/v1/runs/{run_id}/quarantine")
    def quarantine(run_id: str):
        require_run(run_id)
        return db.get_quarantine_rows(run_id)

    return app
