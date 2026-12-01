from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import anyio
import pytest

from lilies import __version__
from lilies.api import create_app
from lilies.cli import main
from lilies.db import Database
from lilies.sandbox import SandboxConfig, SandboxMode
from test_runner import ASSET, disabled_node, make_package, save_manifest


def asgi(app, method, path, body=None):
    async def exchange():
        content = json.dumps(body).encode() if body is not None else b""
        scope = dict(type="http", asgi={"version": "3.0"}, http_version="1.1", method=method,
                     path=path, raw_path=path.encode(), root_path="", query_string=b"", scheme="http",
                     headers=[(b"content-type", b"application/json")], server=("localhost", 80), client=("test", 1))
        messages = []

        async def receive():
            return {"type": "http.request", "body": content, "more_body": False}

        async def send(message):
            messages.append(message)

        await app(scope, receive, send)
        assert messages[0]["type"] == "http.response.start" and not messages[-1].get("more_body")
        return messages[0]["status"], json.loads(b"".join(m["body"] for m in messages[1:]))

    return anyio.run(exchange)


@pytest.fixture
def workspace(tmp_path):
    package, manifest = make_package(tmp_path)
    data_dir = tmp_path / "data"
    asset = tmp_path / "asset.bin"
    asset.write_bytes(ASSET)
    return package, manifest, data_dir, asset


def test_cli_processes_share_persisted_results(workspace, tmp_path):
    package, manifest, data_dir, asset = workspace

    def cli(*args, success=True):
        env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
        proc = subprocess.run([sys.executable, "-m", "lilies.cli", "--data-dir", str(data_dir),
                               "--sandbox-mode", "subprocess_dev", *map(str, args)], env=env,
                              cwd=tmp_path, capture_output=True, timeout=30)
        if success:
            assert proc.returncode == 0, proc.stderr
            return json.loads(proc.stdout)
        assert proc.returncode != 0 and not proc.stdout
        return json.loads(proc.stderr)

    digest = manifest["model_slots"][0]["sha256"]
    blob = cli("blob", "ingest", asset, "--expected-sha256", digest)
    assert blob == dict(sha256=digest, size_bytes=len(ASSET), path=str(data_dir / "blobs/sha256" / digest), existed=False)
    assert cli("blob", "verify", digest) == dict(sha256=digest, valid=True, path=blob["path"])
    assert cli("pkg", "validate", package) == dict(package_id="demo", version="1", node_count=3,
                                                   topological_order=["form", "compute", "finish"])
    inputs = tmp_path / "inputs.json"
    inputs.write_text(json.dumps({"table": [{"source": 3, "n": "A"}, {"source": 1, "n": "B"}]}), encoding="utf-8-sig")
    mapping = tmp_path / "map.json"
    mapping.write_text('{"layout":{"source":"value"}}', encoding="utf-8")
    result = cli("run", package, "--inputs", f"@{inputs}", "--column-mapping", f"@{mapping}",
                 "--params", '{"minimum":2}', "--out-dir", tmp_path / "delivery")
    assert result["executor_mode"] == "subprocess_dev" and result["quarantine_count"] == 1
    stored = cli("runs", "show", result["run_id"])
    assert result["summary"] == stored["run"]["summary"]
    assert result["events"] == stored["events"] and result["artifacts"] == stored["artifacts"]
    assert Path(stored["artifacts"][0]["file_path"]).is_relative_to(tmp_path / "delivery")
    assert stored["quarantine"][0]["row_index"] == 1
    assert "unknown run" in cli("runs", "show", "unknown", success=False)["error"]
    assert "JSON object" in cli("run", package, "--inputs", "[]", success=False)["error"]
    error = cli("run", package, "--inputs", "{}", success=False)
    failed = cli("runs", "show", error["run_id"])
    assert failed["run"]["status"] == failed["events"][-1]["status"] == "failed"
    assert failed["events"][-1]["message"] == error["error"]
    assert cli("runs", "list") == {"runs": [failed["run"], stored["run"]]}


def test_asgi_end_to_end_and_validation(workspace):
    package, doc, data_dir, asset = workspace
    app = create_app(data_dir, SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
    assert asgi(app, "GET", "/health") == (200, dict(status="ok", version=__version__, sandbox_mode="subprocess_dev"))
    prefix = "/api/v1"
    digest = doc["model_slots"][0]["sha256"]
    def ingest(**fields):
        return asgi(app, "POST", prefix + "/blobs/ingest", {"source_path": str(asset), **fields})
    assert ingest(source_path=str(asset.parent / "missing"))[0] == 404
    assert ingest(expected_sha256="0" * 64)[0] == 400
    assert ingest(expected_sha256=True)[0] == 400
    status, blob = ingest(expected_sha256=digest)
    assert status == 200 and blob["sha256"] == digest and blob["size_bytes"] == len(ASSET)
    assert ingest()[1]["existed"]
    status, info = asgi(app, "GET", prefix + "/blobs/" + digest)
    assert status == 200 and info["valid"] and info["path"] == blob["path"]
    assert asgi(app, "GET", prefix + "/blobs/" + "0"*64)[0] == 404
    assert asgi(app, "GET", prefix + "/blobs/invalid")[0] == 400

    validate = prefix + "/packages/validate"
    status, manifest = asgi(app, "POST", validate, {"package_dir": str(package)})
    assert status == 200 and manifest["topological_order"] == ["form", "compute", "finish"]
    assert asgi(app, "POST", validate, {"package_dir": str(asset.parent)})[0] == 400
    runs = prefix + "/runs"
    body = dict(package_dir=str(package), inputs={"table": [{"source": 3, "n": "a"}, {"source": None, "n": "b"}]},
                column_mappings={"layout": {"source": "value"}}, params={"minimum": 2})
    status, result = asgi(app, "POST", runs, body)
    assert status == 200 and result["status"] == "completed" and result["quarantine_count"] == 1
    path = runs + "/" + result["run_id"]
    status, run = asgi(app, "GET", path)
    assert status == 200 and run["summary"] == result["summary"] and run["artifacts"] == result["artifacts"]
    assert asgi(app, "GET", path + "/events") == (200, result["events"])
    status, rejected = asgi(app, "GET", path + "/quarantine")
    assert status == 200 and [(r["row_index"], r["reason"]) for r in rejected] == [(1, "unspecified")]
    for suffix in ("", "/events", "/quarantine"):
        assert asgi(app, "GET", runs + "/unknown" + suffix)[0] == 404
    for invalid in (dict(body, inputs={}), dict(body, inputs=[]), dict(body, params={"minimum": True}),
                    dict(body, extra=1)):
        assert asgi(app, "POST", runs, invalid)[0] == 400
    path = Path(blob["path"])
    path.chmod(0o600)
    path.write_bytes(b"changed")
    assert asgi(app, "GET", prefix + "/blobs/" + digest)[0] == 409


@pytest.mark.parametrize("kind", ["llm_step", "http_step"])
def test_asgi_disabled_node_returns_501(workspace, kind):
    package, doc, data_dir, _ = workspace
    doc["nodes"] = [doc["nodes"][-1], disabled_node(kind)]
    save_manifest(package, doc)
    app = create_app(data_dir)
    status, error = asgi(app, "POST", "/api/v1/runs",
                         dict(package_dir=str(package), inputs={"table": [{"v": 1, "n": "ok"}]}))
    detail = error["detail"]
    assert status == 501 and kind in detail["error"]
    record, = Database(data_dir / "lilies.db").list_runs()
    assert record["status"] == "failed" and record["error_message"] == detail["error"]
    assert asgi(app, "GET", "/api/v1/runs") == (200, {"runs": [record]})
    status, events = asgi(app, "GET", f"/api/v1/runs/{detail['run_id']}/events")
    assert status == 200 and events[-1]["status"] == "failed" and events[-1]["message"] == detail["error"]


def test_asgi_unavailable_docker_returns_503(workspace):
    package, _, data_dir, asset = workspace
    app = create_app(data_dir, SandboxConfig(docker_bin=str(data_dir / "missing-docker-client")))
    assert asgi(app, "GET", "/health")[1]["sandbox_mode"] == "docker"
    assert asgi(app, "POST", "/api/v1/blobs/ingest", dict(source_path=str(asset)))[0] == 200
    status, error = asgi(app, "POST", "/api/v1/runs", dict(package_dir=str(package), inputs={"table": [{"v": 1, "n": "ok"}]}))
    assert status == 503 and "Docker" in error["detail"]["error"]
    db = Database(data_dir / "lilies.db")
    run, = db.list_runs()
    assert run["run_id"] == error["detail"]["run_id"]
    assert run["status"] == "failed" and run["executor_mode"] == "docker"
    assert db.get_step_events(run["run_id"])[-1]["status"] == "failed"
    assert db.get_artifacts(run["run_id"]) == []


@pytest.mark.parametrize("entry_point", ["cli", "asgi"])
def test_failure_recording_errors_preserve_run_id(workspace, entry_point, capsys):
    package, _, data_dir, _ = workspace
    app = create_app(data_dir)
    db = Database(data_dir / "lilies.db")
    with db.connect() as conn:
        conn.executescript("""
            CREATE TRIGGER fail_event BEFORE INSERT ON step_events WHEN NEW.status = 'failed'
            BEGIN SELECT RAISE(ABORT, 'event write failed'); END;
            CREATE TRIGGER fail_run BEFORE UPDATE ON runs WHEN NEW.status = 'failed'
            BEGIN SELECT RAISE(ABORT, 'run write failed'); END;
        """)
    if entry_point == "cli":
        assert main(["--data-dir", str(data_dir), "run", str(package), "--inputs", "{}"]) == 1
        detail = json.loads(capsys.readouterr().err)
    else:
        status, response = asgi(app, "POST", "/api/v1/runs", dict(package_dir=str(package), inputs={}))
        assert status == 400
        detail = response["detail"]
    run, = db.list_runs()
    assert detail == {"run_id": run["run_id"], "error": "missing required input 'table'"}
    assert run["status"] == db.get_step_events(run["run_id"])[-1]["status"] == "running"
