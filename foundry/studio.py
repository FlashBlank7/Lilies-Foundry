"""Internal, single-process development console with one live appliance snapshot."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets
import shlex
import shutil
import tempfile
from contextlib import AsyncExitStack, asynccontextmanager, suppress
from pathlib import Path, PureWindowsPath
from typing import Literal, Optional
from urllib.parse import urlencode, urlsplit

from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool

from lilies.api import create_app
from lilies.cas import BlobStore
from lilies.db import Database
from lilies.environment import ConnectorBinding, EnvironmentStore
from lilies.manifest import LoadedPackage, load_package
from lilies.model_host import MockModelRegistration, ModelRegistration, ModelRegistry
from lilies.sandbox import SandboxConfig, SandboxMode
from .compiler import (_digest, _package_name, _portable_relpath, _read, _regular, compile_or_validate_package,
                       export_offline_bundle, import_offline_bundle)
from .templates import recommend_templates, scaffold_package

_STATIC = Path(__file__).with_name("static")
_API = "/api/studio"
_COOKIE = "lilies_studio_session"
_ALLOWED = "LILIES_MODEL_ALLOWED_ENDPOINTS"
_TEMP = "_LILIES_STUDIO_EPHEMERAL_"
_FILENAME = re.compile(r"[A-Za-z0-9._-]+\.lilies\.tar")
_WRITES = {
    "POST": re.compile(r"/api/v1/(uploads|runs(/async|/[^/]+/(resume|quarantine/rerun))?|copilot/chat)"),
    "PATCH": re.compile(r"/api/v1/runs/[^/]+/quarantine/[0-9]+"),
}


class _Body(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


class _Login(_Body):
    token: str


class _Match(_Body):
    capabilities: list[str]


class _Init(_Body):
    target_path: str
    template_id: str
    package_id: Optional[str] = None
    name: Optional[str] = None


class _Build(_Body):
    project: str
    expected_revision: str


class _Credential(_Body):
    inline_secret: Optional[str] = None
    secret_env_var: Optional[str] = None

    def reference(self, variables):
        if self.inline_secret and self.secret_env_var:
            raise HTTPException(400, "临时密码与环境变量只能选择一种")
        if self.secret_env_var:
            key = self.secret_env_var.removeprefix("env:")
            if not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", key) or key.upper().startswith(_TEMP):
                raise HTTPException(400, "环境变量名称无效")
            value = os.getenv(key)
        elif self.inline_secret is not None:
            key, value = _TEMP + secrets.token_hex(6), self.inline_secret
        else:
            return None
        if not value or not value.isascii() or not value.isprintable():
            raise HTTPException(400, "密码不存在或包含不可用字符，请使用非空可打印 ASCII 字符")
        if not self.secret_env_var:
            variables.append(key)
            os.environ[key] = value
        return "env:" + key


class _Connector(_Credential):
    mode: Literal["mock", "http"] = "mock"
    base_url: Optional[str] = None
    auth_mode: Literal["none", "bearer", "custom_header"] = "none"
    auth_header_name: Optional[str] = None


class _Model(_Credential):
    mode: Literal["mock", "openai_compatible"] = "mock"
    endpoint_url: Optional[str] = None
    served_model_name: Optional[str] = None


class _Preview(_Build):
    sandbox_mode: Literal["docker", "subprocess_dev"] = "subprocess_dev"
    connectors: dict[str, _Connector] = Field(default_factory=dict)
    llm_models: dict[str, _Model] = Field(default_factory=dict)


def _local(host):
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.lower() == "localhost"


def _origin(value, model=False):
    url = urlsplit(value)
    if (not value.isascii() or re.search(r"[\s,\\?#@\x00-\x1f\x7f]", value)
            or url.scheme not in ("http", "https") or not url.hostname or url.port == 0
            or url.path not in (("", "/", "/v1", "/v1/") if model else ("",))):
        raise ValueError("地址格式错误")
    if model:
        return url.scheme + "://" + url.netloc.lower()
    return url.scheme, url.hostname.lower(), url.port or (443 if url.scheme == "https" else 80)


def _access(app, local, authenticated):
    async def guard(scope, receive, send):
        if scope["type"] != "http":
            return await app(scope, receive, send)
        request = Request(scope)
        headers, method, path = request.headers, request.method, scope["path"]
        public = (method == "GET" and (path in ("/studio", "/studio/", _API + "/session")
                                        or path.startswith("/studio/static/"))
                  or method == "POST" and path == _API + "/auth")
        try:
            host, = headers.getlist("host")
            origin = _origin(scope["scheme"] + "://" + host)
            if local and not _local(origin[1]):
                raise ValueError
            if method not in ("GET", "HEAD", "OPTIONS"):
                source, = headers.getlist("origin")
                if _origin(source) != origin:
                    raise ValueError
        except ValueError:
            return await JSONResponse({"detail": "主机或请求来源不受信任"}, 403)(scope, receive, send)
        if not public and not authenticated(request):
            return await JSONResponse({"detail": "请先登录"}, 401)(scope, receive, send)
        return await app(scope, receive, send)
    return guard


def _checked(path):
    try:
        _regular(path)
    except FileNotFoundError:
        pass
    except ValueError:
        raise HTTPException(403, "项目路径不允许链接、目录联接或特殊文件") from None
    return path


def _resolve(workspace, raw, locked, new=False):
    if not raw.strip() or "\0" in raw:
        raise HTTPException(400, "项目路径无效")
    path = Path(raw)
    if locked and ".." in path.parts:
        raise HTTPException(403, "路径不可越出工作区")
    if not path.name or path.name == "..":
        raise HTTPException(400, "请指定项目目录名")
    if any(PureWindowsPath(p).is_reserved() or p != ".." and p.endswith((" ", "."))
           or ":" in p for p in path.parts if p != path.anchor):
        raise HTTPException(400, "请检查路径中的保留名称或非法字符")
    path = workspace / path
    if locked:
        if not path.is_relative_to(workspace):
            raise HTTPException(403, "路径不可越出工作区")
        part = workspace
        for name in path.relative_to(workspace).parts:
            part = _checked(part / name)
    if new and not path.name.endswith(".lilies"):
        if path.exists() or path.is_symlink():
            raise FileExistsError(path)
        path = _checked(path.with_name(path.name + ".lilies"))
    path = path.resolve()
    if locked and not path.is_relative_to(workspace):
        raise HTTPException(403, "路径不可越出工作区")
    _package_name(path.name)
    if not new and not _checked(path / "manifest.json").is_file():
        raise HTTPException(404, "项目缺少 manifest.json")
    return path


def _inventory(root):
    pending, files = [_checked(root)], []
    while pending:
        for path in pending.pop().iterdir():
            name = path.name.lower()
            if (name in ("dist", ".git", "__pycache__", ".pytest_cache")
                    or name.startswith(".staging-") or name.endswith(".pyc")):
                continue
            if _checked(path).is_dir():
                pending.append(path)
            else:
                files.append(dict(path=path.relative_to(root).as_posix(), size_bytes=path.stat().st_size,
                                  sha256=_digest(path)))
    files.sort(key=lambda f: f["path"])
    return hashlib.sha256(json.dumps(files).encode()).hexdigest(), files


def _stage(root, expected, temp) -> LoadedPackage:
    revision, files = _inventory(root)
    if revision != expected:
        raise HTTPException(409, "源码已更新，请刷新后重试")
    staged = temp / root.name
    staged.mkdir()
    try:
        for entry in files:
            source, target = root / entry["path"], staged / entry["path"]
            for parent in reversed(Path(entry["path"]).parents):
                _checked(root / parent)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(_checked(source), target, follow_symlinks=False)
        stable = _inventory(staged)[0] == expected and _inventory(root)[0] == expected
    except FileNotFoundError:
        stable = False
    if not stable:
        raise HTTPException(409, "暂存期间源码发生变化，请重新同步")
    package = load_package(staged)
    for error in _identity_errors(package.manifest):
        raise ValueError(f"{error['field']} {error['message']}")
    return package


def _slots(manifest):
    return sorted({n.config["model_slot"] for n in manifest.nodes if n.type == "llm_step"})


def _identity_errors(manifest):
    for field in ("package_id", "version"):
        try:
            if len(_portable_relpath(getattr(manifest, field), set())) == 1:
                continue
        except ValueError:
            pass
        yield dict(file="manifest.json", field=field, message="必须是非空的单个路径名，不能使用保留名或以点、空格结尾")


def _describe(root):
    def quoted(path):
        value = path.as_posix()
        return "'" + value.replace("'", "''") + "'" if os.name == "nt" else shlex.quote(value)

    config = Path(__file__).resolve().parents[1] / "pyproject.toml"
    info = dict(package_meta={}, nodes=[], edges=[], connector_slots=[], llm_slots=[], diagnostics=[],
                pytest_command=f"python -m pytest -q -c {quoted(config)} {quoted(root / 'tests')}")
    try:
        report = compile_or_validate_package(root)
        manifest = load_package(root).manifest
        info["diagnostics"].extend(_identity_errors(manifest))
        nodes = [n.model_dump(mode="json") for n in manifest.topological_order()]
        for node in nodes:
            node["contract_hash"] = report["llm_contract_hashes"].get(node["id"])
        info.update(package_meta=dict(name=manifest.name, **report), nodes=nodes,
                    edges=[dict(source=p, target=n["id"]) for n in nodes for p in n["depends_on"]],
                    connector_slots=[s.model_dump() for s in manifest.connector_slots], llm_slots=_slots(manifest))
    except ValidationError as exc:
        info["diagnostics"] = [dict(file="manifest.json", field=".".join(map(str, e["loc"])), message=e["msg"])
                               for e in exc.errors(include_input=False)]
    except (OSError, ValueError) as exc:
        info["diagnostics"] = [dict(file=getattr(exc, "filename", None) or "manifest.json", field="", message=str(exc))]
    for fixture in sorted(_checked(root / "mocks").glob("*.json")):
        try:
            if _checked(fixture).is_file():
                _read(fixture)
        except (OSError, ValueError) as exc:
            info["diagnostics"].append(dict(file=fixture.relative_to(root).as_posix(), field="", message=str(exc)))
    info["valid"] = not info["diagnostics"]
    return info


def _stamp(stat):
    return stat.st_mtime_ns, stat.st_size, stat.st_ino, stat.st_ctime_ns, stat.st_mode


class _Receipt:
    def __init__(self, info, stamp):
        self.info = info
        self.checked = stamp, True

    def verify(self, snapshot=None, *, force=False):
        path = Path(self.info["path"])
        try:
            _checked(path.parent)
            stat = _checked(path).stat()
            if stat.st_size != self.info["size_bytes"]:
                return None
            stamp = _stamp(stat)
            if snapshot is not None:
                # Serve the exact bytes we hash, even if dist changes during transmission.
                shutil.copyfile(path, snapshot, follow_symlinks=False)
                path = _checked(snapshot)
            previous, valid = self.checked
            if force or snapshot is not None or stamp != previous:
                valid = _digest(path) == self.info["sha256"]
                self.checked = stamp, valid
            return self.info if valid else None
        except (OSError, HTTPException):
            return None


def _bundle(root, revision, data):
    with tempfile.TemporaryDirectory() as temp:
        package = _stage(root, revision, Path(temp))
        manifest = package.manifest
        filename = f"{manifest.package_id}-{manifest.version}-{revision[:8]}.lilies.tar"
        if not _FILENAME.fullmatch(filename):
            raise HTTPException(400, "包标识或版本号无法用于交付文件名")
        dist = _checked(root / "dist")
        dist.mkdir(exist_ok=True)
        target = _checked(dist / filename)
        with tempfile.TemporaryDirectory(dir=dist) as output:
            packed = Path(output) / filename
            export_offline_bundle(package.package_dir, data, packed)
            stat, digest = packed.stat(), _digest(packed)
            try:
                if os.name == "nt":
                    packed.rename(target)
                else:
                    os.link(packed, target)
            except FileExistsError:
                if not _checked(target).is_file() or _digest(target) != digest:
                    raise HTTPException(409, "同名交付包内容不同，已保留原文件") from None
    query = urlencode(dict(project=str(root), filename=filename))
    info = dict(project=str(root), revision=revision, filename=filename, path=str(target), sha256=digest,
                size_bytes=stat.st_size, download_url=_API + "/project/bundle/download?" + query)
    return _Receipt(info, _stamp(stat))


def _set_env(key, value):
    if value is None:
        os.environ.pop(key, None)
    else:
        os.environ[key] = value


def _bind(package: LoadedPackage, db, body, variables, allowed):
    staged, manifest = package.package_dir, package.manifest
    models = _slots(manifest)
    if (body.connectors.keys() - {s.slot for s in manifest.connector_slots}
            or body.llm_models.keys() - set(models)):
        raise HTTPException(400, "配置中含有项目未声明的槽位")
    for index, slot in enumerate(manifest.connector_slots):
        cfg = body.connectors.get(slot.slot, _Connector())
        ref = cfg.reference(variables)
        custom = cfg.auth_mode == "custom_header"
        if (cfg.mode == "mock" and cfg.auth_mode != "none") or (cfg.auth_mode == "none") != (ref is None):
            raise HTTPException(400, "接口模式、鉴权方式与密码配置不一致")
        mock = None
        url = cfg.base_url
        if cfg.mode == "mock":
            url, mock = "http://localhost", db.db_path.parent / f"mock-{index}.json"
            fixture = staged / "mocks/http_fixture.json"
            if fixture.exists():
                shutil.copyfile(fixture, mock)
        EnvironmentStore(db).bind_connector(ConnectorBinding(
            slot_name=slot.slot, base_url=url, transport_mode=cfg.mode, allowed_methods=slot.required_methods,
            allowed_path_prefixes=slot.required_paths, mock_state_path=str(mock) if mock else None,
            auth_header_name=cfg.auth_header_name if custom else "Authorization",
            auth_scheme="" if custom else "Bearer", secret_ref=ref))
    origins = sorted({_origin(m.endpoint_url or "", model=True) for m in body.llm_models.values() if m.mode != "mock"})
    _set_env(_ALLOWED, ",".join(filter(None, [allowed, *origins])) if origins else allowed)
    registry = ModelRegistry(db, BlobStore(db.db_path.parent))
    for slot in models:
        config = body.llm_models.get(slot, _Model())
        ref = config.reference(variables)
        if config.mode == "mock":
            if ref:
                raise HTTPException(400, "离线模型无需密码")
            fixture = staged / "mocks/llm_responses.json"
            model = MockModelRegistration(model_id=slot, provider_kind="mock", served_model_name="studio-mock",
                                          mock_responses=_read(fixture) if fixture.exists() else {})
        else:
            model = ModelRegistration(model_id=slot, provider_kind=config.mode, endpoint_url=config.endpoint_url,
                                      served_model_name=(config.served_model_name or "").strip(), auth_secret_ref=ref)
        registry.register_model(model)


class _Snapshot:
    def __init__(self):
        self.stack = AsyncExitStack()
        self.variables = []

    def prepare(self, root, body, source, allowed, number):
        temp = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        package = _stage(root, body.expected_revision, temp)
        bundle, data, packages = temp / "preview.tar", temp / "data", temp / "packages"
        export_offline_bundle(package.package_dir, source, bundle)
        import_offline_bundle(bundle, data, packages)
        self.db = Database(data / "lilies.db")
        self.stack.callback(self.forget)
        _bind(package, self.db, body, self.variables, allowed)
        self.app = create_app(data, SandboxConfig(mode=SandboxMode(body.sandbox_mode)), packages_dir=packages)
        self.info = dict(project=str(root), revision=body.expected_revision, url="/", preview_id=number,
                         has_ephemeral_secret=bool(self.variables))

    def forget(self):
        for name in self.variables:
            os.environ.pop(name, None)
        with EnvironmentStore._history_lock:
            EnvironmentStore._history.pop(self.db.db_path, None)

    def busy(self):
        if any(run["status"] in ("pending", "running") for run in self.db.list_runs(compact=True)):
            return True
        with self.db.connect(read_only=True) as conn:
            return bool(conn.execute("SELECT 1 FROM http_operations WHERE status IN ('sending','unknown') LIMIT 1").fetchone())


def create_studio_app(workspace: Path = Path("."), *, lock_workspace: bool = False, host: str = "127.0.0.1",
                      access_token: Optional[str] = None, source_data_dir: Optional[Path] = None) -> FastAPI:
    workspace = Path(workspace).resolve()
    source = Path(source_data_dir or workspace / "data").resolve()
    local = _local(host)
    if access_token is not None and not access_token.strip():
        raise ValueError("访问口令不能为空")
    if not local and not access_token:
        access_token = secrets.token_urlsafe(18)
        print(f"[Foundry Studio] 内网访问已开启，访问口令: {access_token}", flush=True)
    session_id = secrets.token_urlsafe(32)
    cache, recent, receipts, downloads = {}, {}, {}, {}
    inflight = 0
    allowed = os.getenv(_ALLOWED)

    @asynccontextmanager
    async def lifespan(app):
        nonlocal allowed
        app.state.lock = asyncio.Lock()
        allowed = os.getenv(_ALLOWED)
        saved = {key: os.environ.pop(key, None) for key in ("LILIES_MODEL_ENDPOINT", "LILIES_COPILOT_MODEL")}
        try:
            yield
        finally:
            try:
                if app.state.preview:
                    await app.state.preview.stack.aclose()
                    app.state.preview = None
            finally:
                _set_env(_ALLOWED, allowed)
                for key, value in saved.items():
                    _set_env(key, value)

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.state.preview = None

    def authenticated(request):
        return (not access_token or hmac.compare_digest(request.cookies.get(_COOKIE, "").encode(), session_id.encode())
                or hmac.compare_digest(request.headers.get("x-studio-token", "").encode(), access_token.encode()))

    app.add_middleware(_access, local=local, authenticated=authenticated)

    @app.exception_handler(RequestValidationError)
    async def invalid(request, exc):
        return JSONResponse({"detail": [dict(loc=e["loc"], type=e["type"]) for e in exc.errors()]}, 422)

    @app.exception_handler(ValueError)
    @app.exception_handler(OSError)
    async def failed(request, exc):
        if isinstance(exc, FileExistsError):
            return JSONResponse({"detail": "目标已存在，未覆盖原文件"}, 409)
        if isinstance(exc, ValidationError):
            error = exc.errors(include_input=False)[0]
            message = ".".join(map(str, error["loc"])) + " " + error["msg"]
        else:
            message = str(exc)
        return JSONResponse({"detail": message}, 400)

    @app.get("/studio")
    @app.get("/studio/")
    async def studio():
        return FileResponse(_STATIC / "index.html")

    app.mount("/studio/static", StaticFiles(directory=_STATIC))

    @app.get(_API + "/session")
    async def session(request: Request):
        ok = authenticated(request)
        return dict(auth_required=bool(access_token), authenticated=ok, lock_workspace=lock_workspace,
                    default_workspace=str(workspace) if ok else "")

    @app.post(_API + "/auth")
    async def login(body: _Login, response: Response):
        if access_token and not hmac.compare_digest(body.token.encode(), access_token.encode()):
            raise HTTPException(401, "访问口令不正确")
        response.set_cookie(_COOKIE, session_id, path="/", httponly=True, samesite="strict")
        return dict(authenticated=True)

    def project_path(raw, new=False):
        return _resolve(workspace, raw, lock_workspace, new)

    @app.get(_API + "/projects")
    async def projects():
        found = []
        pending = [(workspace, 0)] if workspace.is_dir() else []
        while pending:
            parent, depth = pending.pop()
            for item in parent.iterdir():
                try:
                    if item.name.startswith(".") or not _checked(item).is_dir():
                        continue
                    if item.name.endswith(".lilies"):
                        found.append(str(project_path(str(item))))
                    elif not depth:
                        pending.append((item, 1))
                except (HTTPException, ValueError, OSError):
                    continue
        return dict(projects=sorted(found), recent=list(reversed(recent.values())))

    @app.get(_API + "/templates")
    async def templates():
        return dict(templates=recommend_templates())

    @app.post(_API + "/templates/match")
    async def match(body: _Match):
        return dict(templates=recommend_templates(body.capabilities))

    @app.post(_API + "/project/init", status_code=201)
    async def init(body: _Init):
        root = project_path(body.target_path, new=True)
        await run_in_threadpool(scaffold_package, root, body.template_id, body.package_id, body.name)
        recent[os.path.normcase(root)] = str(root)
        return dict(project=str(root), revision=_inventory(root)[0])

    @app.get(_API + "/project/state")
    async def state(project: str, since: Optional[str] = None, force: bool = False):
        root = project_path(project)
        key = os.path.normcase(root)
        revision, _ = await run_in_threadpool(_inventory, root)
        for _ in range(2):
            entry = cache.get(key)
            if not force and entry and entry["revision"] == revision:
                break
            info = await run_in_threadpool(_describe, root)
            post_revision, files = await run_in_threadpool(_inventory, root)
            if post_revision == revision:
                entry = cache[key] = dict(info, revision=revision, files=files)
                break
            revision = post_revision
        else:
            raise HTTPException(409, "校验期间源码持续变化，请稍后刷新")
        recent[key] = str(root)
        receipt = receipts.get(key)
        last = await run_in_threadpool(receipt.verify, force=force) if receipt else None
        live = app.state.preview
        return dict(entry, project=str(root), unchanged=not force and since == revision,
                    preview=live.info if live else None, last_bundle=last)

    @app.post(_API + "/project/bundle")
    async def bundle(body: _Build):
        root = project_path(body.project)
        key = os.path.normcase(root)
        try:
            receipt = await run_in_threadpool(_bundle, root, body.expected_revision, source)
        except HTTPException as exc:
            if exc.status_code == 409 and key in receipts:
                receipts[key].checked = None, False
            raise
        receipts[key] = downloads[Path(receipt.info["path"])] = receipt
        return receipt.info

    @app.get(_API + "/project/bundle/download")
    def download(project: str, filename: str):
        if not _FILENAME.fullmatch(filename):
            raise HTTPException(400, "交付包文件名无效")
        path = _checked(_checked(project_path(project) / "dist") / filename)
        if receipt := downloads.get(path):
            temp = tempfile.TemporaryDirectory()
            snapshot = Path(temp.name) / filename
            if not receipt.verify(snapshot):
                temp.cleanup()
                raise HTTPException(409, "交付包已丢失或内容与导出记录不符，请重新导出")
            return FileResponse(snapshot, filename=filename, media_type="application/x-tar",
                                background=BackgroundTask(temp.cleanup))
        if not path.is_file():
            raise HTTPException(404, "交付包不存在")
        return FileResponse(path, filename=filename, media_type="application/x-tar")

    @app.post(_API + "/project/preview")
    async def preview(body: _Preview):
        root = project_path(body.project)
        async with app.state.lock:
            old = app.state.preview
            if inflight or old and old.busy():
                raise HTTPException(409, "当前预览仍有请求、运行或未决写入，请先完成或恢复运行")
            previous = os.getenv(_ALLOWED)
            candidate = _Snapshot()
            number = old.info["preview_id"] + 1 if old else 1
            build = asyncio.create_task(run_in_threadpool(candidate.prepare, root, body, source, allowed, number))
            try:
                await asyncio.shield(build)
                child = candidate.app
                await candidate.stack.enter_async_context(child.router.lifespan_context(child))
            except BaseException:
                # A cancelled request cannot stop the thread that owns the candidate stack and environment.
                drained = asyncio.gather(build, return_exceptions=True)
                while not drained.done():
                    with suppress(asyncio.CancelledError):
                        await asyncio.shield(drained)
                _set_env(_ALLOWED, previous)
                await candidate.stack.aclose()
                raise
            app.state.preview = candidate
            if old:
                await old.stack.aclose()
            return candidate.info

    async def dispatch(scope, receive, send):
        nonlocal inflight
        if scope["type"] != "http":
            return await send({"type": "websocket.close"})
        method = scope["method"]
        if method not in ("GET", "HEAD", "OPTIONS") and (
                method not in _WRITES or not _WRITES[method].fullmatch(scope["path"])):
            raise HTTPException(403, "预览禁止管理写操作")
        async with app.state.lock:
            live = app.state.preview
            if live is None:
                raise HTTPException(404, "请先同步预览")
            inflight += 1
        try:
            await live.app(scope, receive, send)
        finally:
            async with app.state.lock:
                inflight -= 1

    app.mount("/", dispatch)
    return app
