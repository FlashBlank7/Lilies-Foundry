from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import os
import shlex
import stat
import subprocess
import sys
import tarfile
import threading
from contextlib import asynccontextmanager, contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlencode, urlsplit

import pytest

from foundry import studio
from foundry.cli import main
from foundry.compiler import compile_or_validate_package, import_offline_bundle
from foundry.templates import TEMPLATES, scaffold_package
from lilies.environment import EnvironmentStore
from lilies.runner import RunRequest, WorkflowRunner
from lilies.sandbox import SandboxConfig, SandboxMode
from test_zero_pollution import FORBIDDEN_TERMS, ROOT

pytestmark = pytest.mark.anyio
API = "/api/studio"
INIT, STATE, PREVIEW, BUNDLE = (API + "/project/" + name for name in ("init", "state", "preview", "bundle"))
RUN = "/api/v1/runs"
SECRET = "transient-test-key-84732"


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Client:
    """ASGI wire helper. Keep all requests and lifespans on the same loop."""
    def __init__(self, app):
        self.app = app
        self.headers = {"host": "localhost", "origin": "http://localhost:80"}

    async def call(self, url, body=None, *, method=None, status=200, headers=None, multipart=None, pause=None):
        path = urlsplit(url)
        data = json.dumps(body).encode() if body is not None else b""
        request = {**self.headers, "content-type": "application/json", **(headers or {})}
        if multipart is not None:
            request["content-type"] = "multipart/form-data; boundary=sample"
            data = (b'--sample\r\nContent-Disposition: form-data; name="file"; filename="sample.csv"\r\n'
                    b'Content-Type: text/csv\r\n\r\n' + multipart + b"\r\n--sample--\r\n")
        scope = dict(type="http", asgi={"version": "3.0", "spec_version": "2.4"}, http_version="1.1",
                     method=method or ("POST" if data else "GET"), scheme="http", root_path="",
                     path=unquote(path.path), raw_path=path.path.encode(), query_string=path.query.encode(),
                     headers=[(k.encode(), v.encode()) for k, v in request.items() if v is not None],
                     client=("test", 1), server=("localhost", 80))
        split = len(data) // 2
        chunks = [data[:split], data[split:]]
        messages = []

        async def receive():
            if not chunks:
                await asyncio.Future()
            if pause:
                pause[0].set()
                await pause[1].wait()
            return dict(type="http.request", body=chunks.pop(0), more_body=bool(chunks))

        async def send(message):
            messages.append(message)

        await self.app(scope, receive, send)
        self.response_headers = dict(messages[0]["headers"])
        content = b"".join(m.get("body", b"") for m in messages[1:])
        if b"application/json" in self.response_headers.get(b"content-type", b""):
            content = json.loads(content)
        assert messages[0]["status"] == status, (url, messages[0]["status"], content)
        return content

    async def init(self, template="tabular_batch", name="demo"):
        result = await self.call(INIT, dict(target_path=str(name), template_id=template, package_id="demo"), status=201)
        return dict(project=result["project"], expected_revision=result["revision"])

    async def state(self, path, **params):
        return await self.call(STATE + "?" + urlencode(dict(project=path, **params)))

    async def run(self, package=None):
        inputs = {}
        if package:
            csv = (package / "samples/sample_input.csv").read_bytes()
            upload = await self.call("/api/v1/uploads", dict(filename="sample.csv", content_base64=base64.b64encode(csv).decode()))
            inputs = {"table": {"upload_id": upload["upload_id"]}}
        result = await self.call(RUN, dict(package_id="demo", inputs=inputs))
        assert result["status"] == "completed" and result["executor_mode"] == "subprocess_dev"
        assert result["summary"]["conservation_passed"]
        return result


@asynccontextmanager
async def console(workspace, **kwargs):
    app = studio.create_studio_app(workspace, **kwargs)
    async with app.router.lifespan_context(app):
        yield Client(app)


@pytest.mark.parametrize("template", TEMPLATES)
async def test_init_paths_and_static_sources(tmp_path, capsys, template):
    folder = tmp_path / "nested" / "first.lilies"
    args = ["init", str(folder), "--template", template, "--package-id", "first", "--name", "新项目"]
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["nodes"] == compile_or_validate_package(folder)["nodes"]
    before = (folder / "manifest.json").read_bytes()
    assert main(args) == 1
    async with console(tmp_path / "nested") as c:
        external = tmp_path / "跨目录 + %2f" / "demo"
        body = await c.init(template, external)
        project = Path(body["project"])
        state = await c.state(project)
        assert state["valid"] and state["revision"] == body["expected_revision"]
        assert compile_or_validate_package(project)["nodes"] == [n["id"] for n in state["nodes"]]
        assert (await c.state("first.lilies"))["package_meta"]["name"] == "新项目"
        listing = await c.call(API + "/projects")
        assert str(folder) in listing["projects"] and str(project) in listing["recent"]
        await c.call(INIT, dict(target_path="first", template_id=template), status=409)
        assert not list(folder.parent.glob(".staging-*")) and (folder / "manifest.json").read_bytes() == before
        await c.call(INIT, dict(target_path="CON", template_id=template), status=400)
        await c.call(INIT, dict(target_path="bad\0name", template_id=template), status=400)
        await c.call(STATE + "?project=absent.lilies", status=404)
        await c.call(INIT, dict(target_path="bad", template_id=template, package_id="a/b"), status=400)
        assert not (folder.parent / "bad.lilies").exists()
        assert len((await c.call(API + "/templates"))["templates"]) == 3
        match = await c.call(API + "/templates/match", {"capabilities": ["模型分类", "幂等回写", "表头映射"]})
        assert match["templates"][0]["template_id"] == "llm_review_gate"
        assert match["templates"][0]["missing"] == ["幂等回写"]
    for source in (project, ROOT / "foundry/static"):
        for path in source.rglob("*"):
            if path.is_file():
                content = path.relative_to(source).as_posix().encode().lower() + b"\n" + path.read_bytes().lower()
                for term in (*FORBIDDEN_TERMS, b"colab", b"g1", b"d02", b"p01"):
                    assert term not in content, (path, term)


def link_directory(link, target):
    if os.name == "nt":
        subprocess.run(["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    else:
        link.symlink_to(target, target_is_directory=True)


async def test_locked_paths_and_delivery_links(tmp_path):
    workspace = tmp_path / "work"
    workspace.mkdir()
    outside = tmp_path / "outside"
    scaffold_package(outside / "external", "tabular_batch")
    link_directory(workspace / "linked", outside)
    async with console(workspace, lock_workspace=True) as c:
        for path in ("../outside", str(outside), "linked", "../work/linked"):
            await c.call(INIT, dict(target_path=path + "/new", template_id="http_sync"), status=403)
            await c.call(STATE + "?" + urlencode({"project": path + "/external.lilies"}), status=403)
        assert not (outside / "new.lilies").exists()
        assert not (await c.call(API + "/projects"))["projects"]
        body = await c.init()
        root = Path(body["project"])
        link_directory(root / "dist", outside)
        await c.call(BUNDLE, body, status=403)
        await c.call(BUNDLE + "/download?project=demo.lilies&filename=a.lilies.tar", status=403)
        link_directory(root / "extra", outside)
        await c.call(PREVIEW, body, status=403)
        await c.call(STATE + "?project=demo.lilies", status=403)


async def test_download_rejects_symbolic_link(tmp_path, monkeypatch):
    async with console(tmp_path, lock_workspace=True) as c:
        root = Path((await c.init())["project"])
        link = root / "dist" / "linked.lilies.tar"
        link.parent.mkdir()
        source = tmp_path / "private"
        source.write_bytes(b"private")
        try:
            link.symlink_to(source)
        except OSError as exc:
            # Some Windows test accounts lack SeCreateSymbolicLinkPrivilege.
            if getattr(exc, "winerror", None) != 1314:
                raise
            original = Path.lstat
            marker = os.stat_result((stat.S_IFLNK,) + (0,) * 9)
            monkeypatch.setattr(Path, "lstat", lambda path: marker if path == link else original(path))
        await c.call(BUNDLE + "/download?project=demo.lilies&filename=" + link.name, status=403)


async def test_external_workspace_command_and_cli_options(tmp_path, monkeypatch):
    import uvicorn

    launched = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: launched.append((app, options)))
    args = ["studio", "--workspace", str(ROOT), "--source-data-dir", str(tmp_path), "--no-browser"]
    assert await asyncio.to_thread(main, args) == 0
    app, options = launched.pop()
    assert options == dict(host="127.0.0.1", port=8765, workers=1, proxy_headers=False)
    async with app.router.lifespan_context(app):
        c = Client(app)
        body = await c.init(name=tmp_path / "new project")
        state = await c.state(body["project"])
        command = shlex.split(state["pytest_command"])
        assert command[:4] == ["python", "-m", "pytest", "-q"]
        env = dict(os.environ, PYTEST_ADDOPTS="-p no:cacheprovider", PYTHONDONTWRITEBYTECODE="1")
        result = subprocess.run([sys.executable, *command[1:]], capture_output=True, cwd=tmp_path, env=env)
        assert result.returncode == 0, (result.stdout, result.stderr)
    async with console(ROOT, lock_workspace=True) as c:
        await c.call(STATE + "?" + urlencode(dict(project=body["project"])), status=403)
        await c.call(INIT, dict(template_id="http_sync", target_path=str(tmp_path / "new")), status=403)


async def test_auth_origin_and_preview_allowlist(tmp_path, capsys):
    async with console(tmp_path) as c:
        assert not (await c.call(API + "/session"))["auth_required"]
        await c.call(API + "/projects", headers={"host": "other.test"}, status=403)
        for origin in (None, "https://localhost", "http://localhost:99", "http://localhost@other.test", "null"):
            await c.call(INIT, {}, headers={"origin": origin}, status=403)
        await c.call(API + "/auth", {"token": ""}, headers={"host": "[::1]:80", "origin": "http://[::1]"})
    async with console(tmp_path, host="0.0.0.0") as c:
        token = capsys.readouterr().out.strip().split()[-1]
        c.headers = {"host": "TEST.local:8765", "origin": "http://test.local:8765"}
        session = await c.call(API + "/session")
        assert session["auth_required"] and not session["authenticated"] and not session["default_workspace"]
        for path in ("/studio", "/studio/", "/studio/static/styles.css", "/studio/static/app.js"):
            assert await c.call(path)
        for path in ("/", "/health", "/api/v1/packages", API + "/projects", API + "/templates", "/static/app.js"):
            await c.call(path, status=401)
        await c.call(API + "/auth", {"token": token}, headers={"origin": None}, status=403)
        await c.call(API + "/auth", {"token": "wrong"}, status=401)
        await c.call(API + "/projects", headers={"x-studio-token": token})
        await c.call(API + "/auth", {"token": token})
        cookie = c.response_headers[b"set-cookie"].decode()
        assert token not in cookie and all(part in cookie.lower() for part in ("httponly", "samesite=strict", "path=/"))
        c.headers["cookie"] = cookie.split(";")[0]
        assert (await c.call(API + "/session"))["authenticated"]
        await c.call(PREVIEW, await c.init())
        assert b"html" in (await c.call("/")).lower()
        for path in ("blobs", "blobs/ingest", "environments/connectors", "models", "models/adapters",
                     "packages", "packages/import", "packages/validate", "packages/demo/activate", "runs/test/other"):
            await c.call("/api/v1/" + path, {}, status=403)
        await c.call("/api/v1/environments/copilot-policy", {}, method="PUT", status=403)
        await c.call(RUN, {}, headers={"origin": "http://test.local"}, status=403)
        await c.call("/api/v1/uploads", multipart=b"id,value\nA,4", status=400)
    async with console(tmp_path, access_token="explicit") as c:
        await c.call(API + "/projects", status=401)


async def test_revision_diagnostics_isolation_and_busy_snapshot(tmp_path):
    async with console(tmp_path) as c:
        first = await c.init()
        second = await c.init("http_sync", "second")
        root = Path(first["project"])
        original = await c.state(root)
        live = await c.call(PREVIEW, first)
        assert (await c.run(root))["quarantine_count"] == 1
        pause = asyncio.Event(), asyncio.Event()
        request = asyncio.create_task(c.call("/api/v1/uploads", multipart=b"chunk", pause=pause, status=400))
        await asyncio.wait_for(pause[0].wait(), 3)
        await c.call(PREVIEW, second, status=409)
        pause[1].set()
        await request
        manifest = root / "manifest.json"
        source = manifest.read_bytes()
        manifest.write_bytes(b"{")
        broken = await c.state(root, since=original["revision"])
        assert not broken["valid"] and not broken["unchanged"] and broken["diagnostics"][0]["file"] == "manifest.json"
        other = await c.state(second["project"])
        assert other["preview"] == live and other["valid"] and len(other["nodes"]) == 5
        manifest.write_bytes(source)
        step = root / "steps/compute_metrics.py"
        step.write_text(step.read_text(encoding="utf-8").replace("< 0", "< -5"), encoding="utf-8")
        changed = await c.state(root, force=1)
        assert changed["valid"] and changed["revision"] != original["revision"]
        assert changed["package_meta"]["version"] == original["package_meta"]["version"]
        for path in (PREVIEW, BUNDLE):
            await c.call(path, first, status=409)
        assert (await c.run(root))["quarantine_count"] == 1
        old_db = c.app.state.preview.db
        updated = dict(first, expected_revision=changed["revision"])
        replacement = await c.call(PREVIEW, updated)
        assert replacement["preview_id"] == live["preview_id"] + 1 and not old_db.db_path.exists()
        assert (await c.run(root))["quarantine_count"] == 0
        same = await c.state(root, since=updated["expected_revision"])
        assert same["unchanged"] and same["preview"] == replacement
        assert (await c.state(second["project"]))["revision"] == second["expected_revision"]


@pytest.mark.parametrize("template,filename", [("http_sync", "http_fixture.json"),
                                             ("llm_review_gate", "llm_responses.json")])
async def test_state_reports_malformed_mock_and_recovers(tmp_path, template, filename):
    async with console(tmp_path) as c:
        root = Path((await c.init(template))["project"])
        fixture = root / "mocks" / filename
        original = fixture.read_bytes()
        fixture.write_bytes(b"{")
        broken = await c.state(root)
        assert not broken["valid"]
        error, = broken["diagnostics"]
        assert error["file"] == "mocks/" + filename and error["message"]
        fixture.write_bytes(original)
        fixed = await c.state(root, since=broken["revision"])
        assert fixed["valid"] and not fixed["unchanged"] and not fixed["diagnostics"]


async def test_state_does_not_cache_mid_save_diagnostics(tmp_path, monkeypatch):
    async with console(tmp_path) as c:
        body = await c.init()
        root = Path(body["project"])
        manifest = root / "manifest.json"
        original = manifest.read_bytes()
        describe = studio._describe

        def mid_save(path):
            monkeypatch.setattr(studio, "_describe", describe)
            manifest.write_bytes(b"{")
            return describe(path)

        monkeypatch.setattr(studio, "_describe", mid_save)
        broken = await c.state(root)
        manifest.write_bytes(original)
        restored = await c.state(root)
        assert restored["valid"] and not restored["diagnostics"]
        assert restored["revision"] == body["expected_revision"] != broken["revision"]


@pytest.mark.parametrize("field,value", [("version", ""), ("version", "1.0."), ("version", "1 "),
                                        ("package_id", "aux.txt"), ("package_id", "x/y"), ("package_id", "")])
async def test_delivery_identity_must_be_portable(tmp_path, field, value):
    async with console(tmp_path) as c:
        root = Path((await c.init())["project"])
        manifest = root / "manifest.json"
        raw = json.loads(manifest.read_bytes())
        raw[field] = value
        manifest.write_text(json.dumps(raw), encoding="utf-8")
        state = await c.state(root)
        assert not state["valid"]
        error, = state["diagnostics"]
        assert error["file"] == "manifest.json" and error["field"] == field and error["message"]
        for url in (BUNDLE, PREVIEW):
            failure = await c.call(url, dict(project=str(root), expected_revision=state["revision"]), status=400)
            assert field in failure["detail"]
        assert not list((root / "dist").glob("*.tar"))


async def test_background_preview_worker_lifetime(tmp_path):
    async def start_job():
        job = await c.call(RUN + "/async", dict(package_id="demo", inputs={"table": [{"id": "A", "amount": 5}]}),
                           status=202)
        for _ in range(300):
            run = await c.call(RUN + "/" + job["run_id"])
            if run["status"] == "completed":
                break
            await asyncio.sleep(.03)
        assert run["status"] == "completed"
        worker, = [t for t in threading.enumerate() if t.name.startswith("lilies-run") and t not in before]
        return worker

    before = set(threading.enumerate())
    async with console(tmp_path) as c:
        body = await c.init()
        await c.call(PREVIEW, body)
        first = await start_job()
        await c.call(PREVIEW, body)
        assert not first.is_alive()
        second = await start_job()
    assert not second.is_alive()


@contextmanager
def local_service():
    calls = []

    class Service(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, content):
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(content).encode())

        def do_GET(self):
            calls.append((self.path, self.headers, None))
            self.respond(dict(items=[dict(id="X", value=24), dict(id="Y", value=-2)]))

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers, payload))
            if self.path == "/v1/chat/completions":
                answer = json.dumps(dict(quarantined=False, quarantine_reason=""))
                self.respond(dict(choices=[dict(message=dict(content=answer))]))
            else:
                self.respond(dict(status="created", report=payload))

    with ThreadingHTTPServer(("127.0.0.1", 0), Service) as service:
        worker = threading.Thread(target=service.serve_forever, kwargs=dict(poll_interval=0.02))
        worker.start()
        try:
            yield f"http://127.0.0.1:{service.server_port}", calls
        finally:
            service.shutdown()
            worker.join()


def ephemeral():
    return {key for key in os.environ if key.startswith(studio._TEMP)}


def check_private(c, root):
    for folder in (root, c.app.state.preview.db.db_path.parent):
        for path in folder.rglob("*"):
            if path.is_file():
                assert SECRET.encode() not in path.read_bytes(), path


async def test_mock_http_review_only_passed_and_unresolved_operations(tmp_path):
    async with console(tmp_path) as c:
        body = await c.init("http_sync")
        root = Path(body["project"])
        fixture = root / "mocks/http_fixture.json"
        original = fixture.read_bytes()
        live = await c.call(PREVIEW, body)
        run = await c.run()
        db = c.app.state.preview.db
        assert run["quarantine_count"] == 1 and len(db.get_operations(run["run_id"])) == 1
        base = RUN + "/" + run["run_id"] + "/quarantine"
        row, = await c.call(base)
        assert row["source_row_index"] == 1 and row["editable_columns"] == ["value"]
        await c.call(base + "/" + str(row["id"]), {"updates": {"value": 7}}, method="PATCH")
        child = await c.call(base + "/rerun", {})
        assert child["quarantine_count"] == 0 and child["summary"]["passed_count"] == 2
        slot, = (await c.call("/api/v1/environments/connectors"))["connectors"]
        mock = Path(slot["mock_state_path"])
        assert not mock.is_relative_to(root) and fixture.read_bytes() == original
        assert json.loads(mock.read_bytes())["counts"] == {"GET /records": 1, "POST /results": 2}
        for table, statuses in (("runs", ["pending", "running"]), ("http_operations", ["sending", "unknown"])):
            for status in statuses:
                with db.connect() as conn:
                    conn.execute(f"UPDATE {table} SET status=?", (status,))
                await c.call(PREVIEW, body, status=409)
                assert (await c.state(root))["preview"] == live
            with db.connect() as conn:
                conn.execute(f"UPDATE {table} SET status='completed'")
        await c.call(PREVIEW, body)
        assert not mock.exists()


async def test_live_connector_headers_and_memory_lifetime(tmp_path, monkeypatch):
    monkeypatch.setenv("STUDIO_TEST_KEY", SECRET)
    before = ephemeral()
    with local_service() as (url, calls):
        async with console(tmp_path) as c:
            body = await c.init("http_sync")
            root = Path(body["project"])
            for mode, credentials, expected in (
                ("none", {}, None), ("bearer", dict(secret_env_var="STUDIO_TEST_KEY"), "Bearer " + SECRET),
                ("bearer", dict(secret_env_var="env:STUDIO_TEST_KEY"), "Bearer " + SECRET),
                ("custom_header", dict(auth_header_name="X-Token", inline_secret=SECRET), SECRET),
            ):
                calls.clear()
                config = dict(mode="http", base_url=url, auth_mode=mode, **credentials)
                result = await c.call(PREVIEW, dict(body, connectors={"external_api": config}))
                assert result["has_ephemeral_secret"] == (mode == "custom_header")
                assert (await c.run())["quarantine_count"] == 1
                assert [call[0] for call in calls] == ["/records", "/results"]
                assert calls[1][1]["Idempotency-Key"] and calls[1][2] == {"id": "X", "value": 24}
                for _, headers, _ in calls:
                    assert headers.get("X-Token" if mode == "custom_header" else "Authorization") == expected
                    if mode == "custom_header":
                        assert "Authorization" not in headers
                slot, = (await c.call("/api/v1/environments/connectors"))["connectors"]
                assert slot["auth_scheme"] == ("" if mode == "custom_header" else "Bearer")
                assert SECRET not in json.dumps([slot, await c.state(root)])
            old = c.app.state.preview.db.db_path
            assert SECRET in EnvironmentStore._history[old] and len(ephemeral() - before) == 1
            await c.call(BUNDLE, body)
            check_private(c, root)
            for status, change in [(400, {"auth_header_name": name}) for name in ("Host", "bad name", "idempotency-key")] + [
                (422, {"mode": False}), (422, {"extra": 1}), (400, {"secret_env_var": "STUDIO_TEST_KEY"}),
                (400, {"inline_secret": "bad\n"}), (400, {"inline_secret": ""}), (400, {"inline_secret": "非英文"}),
            ]:
                saved = ephemeral()
                response = await c.call(PREVIEW, dict(body, connectors={"external_api": dict(config, **change)}), status=status)
                assert SECRET not in json.dumps(response) and saved == ephemeral()
                if status == 422:
                    assert all(set(e) == {"loc", "type"} for e in response["detail"])
            await c.call(PREVIEW, body)
            assert ephemeral() == before and old not in EnvironmentStore._history
            await c.call(PREVIEW, dict(body, connectors={"external_api": config}))
            await c.run()
            last = c.app.state.preview.db.db_path
        assert ephemeral() == before and last not in EnvironmentStore._history and not last.exists()


async def test_cancelled_preview_waits_for_binding_before_rollback(tmp_path, monkeypatch):
    monkeypatch.setenv(studio._ALLOWED, "https://ambient.test")
    before = ephemeral()
    async with console(tmp_path) as c:
        body = await c.init("llm_review_gate")
        model = dict(mode="openai_compatible", served_model_name="local-test", inline_secret=SECRET)
        old = dict(model, endpoint_url="https://old.test")
        live = await c.call(PREVIEW, dict(body, llm_models={"review_model": old}))
        previous, saved = os.environ[studio._ALLOWED], ephemeral()
        entered, release = asyncio.Event(), threading.Event()
        loop, bind = asyncio.get_running_loop(), studio._bind
        paths, bound = [], []

        def paused(package, *args):
            paths.append(package.package_dir.parent)
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
            bind(package, *args)
            bound.append((os.environ[studio._ALLOWED], ephemeral() - saved))

        monkeypatch.setattr(studio, "_bind", paused)
        config = dict(model, endpoint_url="https://new.test")
        request = asyncio.create_task(c.call(PREVIEW, dict(body, llm_models={"review_model": config})))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            for _ in range(2):
                request.cancel()
                await asyncio.sleep(0)
            assert not request.done() and c.app.state.lock.locked() and paths[0].exists()
        finally:
            release.set()
            with pytest.raises(asyncio.CancelledError):
                await request
        (allowed, keys), = bound
        assert allowed == "https://ambient.test,https://new.test" and len(keys) == 1
        assert not paths[0].exists() and ephemeral() == saved
        assert os.environ[studio._ALLOWED] == previous
        assert (await c.state(body["project"]))["preview"] == live
    assert ephemeral() == before


async def test_llm_mock_and_live_origin_transaction(tmp_path, monkeypatch):
    import socket

    get_address = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", lambda host, *a, **kw:
                        get_address("127.0.0.1" if host == "studio.test" else host, *a, **kw))
    original = "https://existing.test"
    monkeypatch.setenv(studio._ALLOWED, original)
    ambient = {"LILIES_MODEL_ENDPOINT": "https://ambient.test", "LILIES_COPILOT_MODEL": "ambient"}
    for key, value in ambient.items():
        monkeypatch.setenv(key, value)
    before = ephemeral()
    with local_service() as (url, calls):
        origin = url.replace("127.0.0.1", "studio.test")
        async with console(tmp_path) as c:
            assert all(key not in os.environ for key in ambient)
            body = await c.init("llm_review_gate")
            root = Path(body["project"])
            node = (await c.state(root))["nodes"][1]
            assert len(node["contract_hash"]) == 64 and node["config"]["output_field"] is None
            await c.call(PREVIEW, body)
            run = await c.run(root)
            assert run["quarantine_count"] == 1 and not calls
            row, = await c.call(RUN + "/" + run["run_id"] + "/quarantine")
            assert row["reason"] == "内容不明确"
            config = dict(mode="openai_compatible", endpoint_url=origin.upper() + "/v1/",
                          served_model_name="local-test", inline_secret=SECRET)

            async def sync(status=200, **changes):
                return await c.call(PREVIEW, dict(body, llm_models={"review_model": dict(config, **changes)}), status=status)

            await sync()
            saved = ephemeral()
            assert len(saved - before) == 1
            for address in ("https://a.test,other.test", "http://me@host", origin + "/invalid", origin + "/v1?key=x"):
                await sync(400, endpoint_url=address)
            await sync(400, endpoint_url="https://other.test", served_model_name="")
            assert os.environ[studio._ALLOWED] == original + "," + origin and ephemeral() == saved
            assert (await c.run(root))["quarantine_count"] == 0
            assert len(calls) == 2
            for path, headers, payload in calls:
                assert path == "/v1/chat/completions" and headers["Authorization"] == "Bearer " + SECRET
                assert payload["response_format"] == {"type": "json_object"} and payload["model"] == "local-test"
            check_private(c, root)
            await c.call(PREVIEW, body)
            assert os.environ[studio._ALLOWED] == original and ephemeral() == before
            await sync()
        assert os.environ[studio._ALLOWED] == original and ephemeral() == before
        assert all(os.getenv(key) == value for key, value in ambient.items())


@pytest.mark.parametrize("check", ["export", "download", "refresh", "missing"])
async def test_bundle_drift_or_removal(tmp_path, check):
    async with console(tmp_path) as c:
        body = await c.init()
        receipt = await c.call(BUNDLE, body)
        path = Path(receipt["path"])
        path.chmod(0o600)
        original = path.read_bytes()
        stamp = path.stat()
        assert (await c.state(body["project"]))["last_bundle"] == receipt
        path.write_bytes(b"!" + original[1:])
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        if check == "export":
            await c.call(BUNDLE, body, status=409)
        elif check == "download":
            await c.call(receipt["download_url"], status=409)
        elif check == "missing":
            path.unlink()
        assert (await c.state(body["project"], force=check == "refresh"))["last_bundle"] is None
        await c.call(receipt["download_url"], status=409)
        path.unlink(missing_ok=True)
        assert await c.call(BUNDLE, body) == receipt
        assert (await c.state(body["project"]))["last_bundle"] == receipt


async def test_bundle_stream_uses_verified_bytes(tmp_path, monkeypatch):
    async with console(tmp_path) as c:
        body = await c.init()
        receipt = await c.call(BUNDLE, body)
        path = Path(receipt["path"])
        send_file = studio.FileResponse.__call__

        async def replace_before_send(response, *args, **kwargs):
            path.chmod(0o600)
            path.write_bytes(b"changed")
            await send_file(response, *args, **kwargs)

        monkeypatch.setattr(studio.FileResponse, "__call__", replace_before_send)
        archive = await c.call(receipt["download_url"])
        assert hashlib.sha256(archive).hexdigest() == receipt["sha256"]
        assert (await c.state(body["project"]))["last_bundle"] is None


async def test_bundle_roundtrip_repeat_conflict_and_drift(tmp_path, monkeypatch):
    async with console(tmp_path) as c:
        body = await c.init()
        root = Path(body["project"])
        for path in ("dist/old.lilies.tar", "steps/__pycache__/old", "steps/.git/x", ".pytest_cache/y",
                     "steps/.staging-old/bad", "temp.pyc"):
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text("obsolete")
        first = await c.call(BUNDLE, body)
        path = Path(first["path"])
        assert path.parent == root / "dist" and path.name == f"demo-1.0.0-{body['expected_revision'][:8]}.lilies.tar"
        assert first == await c.call(BUNDLE, body)
        state = await c.state(root, since=body["expected_revision"])
        assert state["unchanged"] and state["last_bundle"] == first
        archive = await c.call(first["download_url"])
        assert b"application/x-tar" in c.response_headers[b"content-type"]
        assert b"attachment" in c.response_headers[b"content-disposition"]
        assert len(archive) == first["size_bytes"] and hashlib.sha256(archive).hexdigest() == first["sha256"]
        downloaded = tmp_path / "download.tar"
        downloaded.write_bytes(archive)
        with tarfile.open(downloaded) as tar:
            assert not any("dist/" in n or n.endswith(".tar") or "mocks/" in n for n in tar.getnames())
        data, packages = tmp_path / "data", tmp_path / "packages"
        import_offline_bundle(downloaded, data, packages)
        runner = WorkflowRunner.from_data_dir(data, SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
        run = runner.run(RunRequest(package_dir=packages / root.name, inputs={"table": root / "samples/sample_input.csv"}))
        assert run.quarantine_count == 1
        for name in ("../demo.lilies.tar", "a\\b.lilies.tar", "manifest.json", "a.lilies.tar\n"):
            await c.call(BUNDLE + "/download?" + urlencode(dict(project=str(root), filename=name)), status=400)
        path.chmod(0o600)
        path.write_bytes(b"preserve")
        await c.call(BUNDLE, body, status=409)
        assert (await c.state(root, since=body["expected_revision"]))["last_bundle"] is None
        await c.call(first["download_url"], status=409)
        assert path.read_bytes() == b"preserve" and len(list(path.parent.iterdir())) == 2
        copy = studio.shutil.copyfile

        def drift(source, target, **kwargs):
            copy(source, target, **kwargs)
            if source.name == "manifest.json":
                target.write_bytes(b"{}")

        monkeypatch.setattr(studio.shutil, "copyfile", drift)
        for endpoint in (BUNDLE, PREVIEW):
            await c.call(endpoint, body, status=409)
