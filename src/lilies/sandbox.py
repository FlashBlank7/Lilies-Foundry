from __future__ import annotations

import json
import os
import re
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass
from enum import Enum
from pathlib import Path, PurePosixPath
from typing import Any, BinaryIO, Optional

from pydantic import BaseModel, ConfigDict, Field, field_validator


class SandboxMode(str, Enum):
    DOCKER = "docker"
    SUBPROCESS_DEV = "subprocess_dev"


class SandboxUnavailableError(RuntimeError):
    """The Docker client could not start a container on the daemon."""


class SandboxCleanupError(RuntimeError):
    """Container removal could not be confirmed."""


class _Settings(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class SandboxConfig(_Settings):
    mode: SandboxMode = SandboxMode.DOCKER
    image: str = Field("lilies-python-step:latest", min_length=1, pattern=r"^[^\s-]\S*$")
    cpus: str = Field("2", pattern=r"^[0-9]+(\.[0-9]+)?$")
    memory: str = Field("1g", pattern=r"^[1-9][0-9]*[bkmgBKMG]?$")
    pids_limit: int = Field(256, ge=1)
    user: str = Field("10001:10001", pattern=r"^[1-9][0-9]*(:[1-9][0-9]*)?$")
    tmpfs_size: str = Field("128m", pattern=r"^[1-9][0-9]*[bkmgBKMG]?$")
    default_timeout_seconds: int = Field(60, ge=1, le=300)
    max_output_bytes: int = Field(262_144, ge=1)
    docker_bin: str = "docker"
    python_bin: str = sys.executable

    @field_validator("cpus")
    @classmethod
    def positive_cpus(cls, value: str) -> str:
        if float(value) <= 0:
            raise ValueError("cpus must be positive")
        return value


class SandboxRequest(_Settings):
    script_path: Path
    payload: dict[str, Any]
    read_only_mounts: dict[str, Path] = Field(default_factory=dict)
    output_dir: Path
    timeout_seconds: int = Field(60, ge=1, le=300)


@dataclass(frozen=True)
class SandboxResult:
    exit_code: int
    output: dict[str, Any]
    stdout: str
    stderr: str
    stdout_truncated: bool
    stderr_truncated: bool
    duration_ms: int
    executor_mode: SandboxMode
    timed_out: bool = False


# Duplicate the protocol descriptor before importing any step code. Children,
# native extensions and module-level prints all inherit stderr as descriptor 1.
_HARNESS = """
import json, os, runpy, sys
with os.fdopen(os.dup(1), "w", encoding="utf-8") as result:
    os.dup2(2, 1)
    sys.stdout = sys.stderr
    limit = int(os.environ["LILIES_MAX_OUTPUT_BYTES"])
    context = json.load(sys.stdin.buffer)
    step = runpy.run_path(sys.argv[1] if len(sys.argv) > 1 else "/work/step.py")
    output = step["main"](context)
    if not isinstance(output, dict):
        raise TypeError("main(context) must return a dict")
    frame = json.dumps(output, allow_nan=False, separators=(",", ":"))
    result.write(frame[:limit + 1])
    if len(frame) > limit:
        raise ValueError("step JSON exceeds max_output_bytes")
"""


def normalize_host_mount_path(path: Path, allowed_root: Optional[Path] = None) -> str:
    path = Path(path)
    if ".." in path.parts:
        raise ValueError(f"parent traversal in mount path: {path}")
    absolute = path.absolute()
    for component in (*reversed(absolute.parents), absolute):
        info = component.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError(f"unexpected redirected mount path: {component}")
    resolved = absolute.resolve(strict=True)
    if allowed_root is None:
        if absolute != resolved:
            raise ValueError(f"unexpected redirected mount path: {path}")
    elif not resolved.is_relative_to(normalize_host_mount_path(allowed_root)):
        raise ValueError(f"mount outside allowed root: {path}")
    # Docker -v uses colon delimiters (apart from the Windows drive prefix).
    if any(":" in part for part in resolved.parts[1:]):
        raise ValueError(f"unexpected colon in mount path: {path}")
    return str(resolved)


def _mounts(request: SandboxRequest) -> tuple[Path, Path, dict[str, Path]]:
    script = Path(normalize_host_mount_path(request.script_path))
    output = Path(normalize_host_mount_path(request.output_dir))
    if not script.is_file() or not output.is_dir():
        raise ValueError("expected a regular step script and an existing output directory")
    mounts = {}
    for target, source in sorted(request.read_only_mounts.items()):
        dest = PurePosixPath(target)
        if (not target.startswith("/") or str(dest) != target or target.startswith("//")
                or ".." in dest.parts or len(dest.parts) < 2
                or any(char in target for char in "\\:\x00")
                or dest.parts[1] in {"work", "tmp", "proc", "sys", "dev", "etc", "usr",
                                     "bin", "sbin", "lib", "lib64", "run"}):
            raise ValueError(f"unsafe container mount target: {target}")
        if any(str(parent) in mounts for parent in dest.parents):
            raise ValueError(f"overlapping container mounts: {target}")
        host = Path(normalize_host_mount_path(source))
        if not (host.is_file() or host.is_dir()):
            raise ValueError(f"expected a regular file or directory: {host}")
        mounts[target] = host
    for host in (script, *mounts.values()):
        if host.is_relative_to(output) or output.is_relative_to(host):
            raise ValueError("writable output directory overlaps a read-only mount")
    if any(output.iterdir()):
        raise ValueError("sandbox output directory must be empty")
    return script, output, mounts


def build_docker_command(container_name: str, request: SandboxRequest,
                         config: Optional[SandboxConfig] = None) -> list[str]:
    return _docker_command(container_name, config or SandboxConfig(), *_mounts(request))


def _docker_command(container_name: str, config: SandboxConfig, script: Path, output: Path,
                    mounts: dict[str, Path]) -> list[str]:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", container_name):
        raise ValueError("invalid container name")
    command = [
        config.docker_bin, "run", "--rm", "--name", container_name, "--pull=never",
        "--network", "none", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--user", config.user, "--read-only", "--tmpfs", f"/tmp:rw,noexec,nosuid,size={config.tmpfs_size}",
        "--cpus", config.cpus, "--memory", config.memory, "--pids-limit", str(config.pids_limit),
        "-i", "-v", f"{script}:/work/step.py:ro", "-v", f"{output}:/work/output:rw",
    ]
    for target, host in mounts.items():
        command.extend(["-v", f"{host}:{target}:ro"])
    return command + ["-e", "LILIES_OUTPUT_DIR=/work/output", "-e", "PYTHONDONTWRITEBYTECODE=1",
                      "-e", f"LILIES_MAX_OUTPUT_BYTES={config.max_output_bytes}",
                      config.image, "python", "-c", _HARNESS]


def _mounted_path(target: str, mounts: dict[str, Path]) -> Optional[Path]:
    if target in mounts:
        return mounts[target]
    for directory, host in mounts.items():
        if target.startswith(directory + "/") and host.is_dir():
            suffix = target[len(directory) + 1:]
            if "\\" in suffix or ":" in suffix:
                raise ValueError(f"invalid path in mounted directory: {target}")
            path = host.joinpath(*suffix.split("/"))
            return Path(normalize_host_mount_path(path, allowed_root=host))
    return None


def _input_paths(value: Any, mounts: dict[str, Path], host_paths: bool) -> Any:
    if isinstance(value, dict):
        return {key: _input_paths(item, mounts, host_paths) for key, item in value.items()}
    if isinstance(value, list):
        return [_input_paths(item, mounts, host_paths) for item in value]
    if isinstance(value, str) and value.startswith("/"):
        path = _mounted_path(value, mounts)
        if host_paths and path is not None:
            return str(path)
    return value


class _Capture:
    """Drain a pipe to EOF while retaining only a bounded prefix."""
    def __init__(self, pipe: BinaryIO, limit: int):
        self.data = bytearray()
        self.size = 0
        self.thread = threading.Thread(target=self._read, args=(pipe, limit), daemon=True)

    def _read(self, pipe: BinaryIO, limit: int) -> None:
        with pipe:
            while chunk := pipe.read1(65536):
                self.data.extend(chunk[:limit - len(self.data)])
                self.size += len(chunk)


def _daemon_unavailable(message: str) -> bool:
    return any(fragment in message.lower() for fragment in (
        "cannot connect to the docker daemon", "error during connect",
        "failed to connect to the docker", "is the docker daemon running",
        "permission denied while trying to connect", "connection refused",
    ))


class SandboxExecutor:
    def __init__(self, config: Optional[SandboxConfig] = None):
        self.config = config or SandboxConfig()

    def build_docker_command(self, container_name: str, request: SandboxRequest) -> list[str]:
        return build_docker_command(container_name, request, self.config)

    def _remove(self, name: str) -> None:
        try:
            result = subprocess.run([self.config.docker_bin, "rm", "-f", name],
                                    capture_output=True, timeout=10)
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise SandboxCleanupError(f"could not remove {name}: {exc}") from exc
        message = result.stderr.decode("utf-8", "replace")
        if result.returncode and "no such container" not in message.lower():
            raise SandboxCleanupError(f"could not remove {name}: {message}")

    def execute(self, request: SandboxRequest) -> SandboxResult:
        config = self.config
        if config.mode not in (SandboxMode.DOCKER, SandboxMode.SUBPROCESS_DEV):
            raise ValueError("unknown sandbox mode")
        docker = config.mode == SandboxMode.DOCKER
        name = "lilies-" + uuid.uuid4().hex
        script, output_dir, mounts = _mounts(request)
        context = {"inputs": {}, "params": {}, "blobs": {}, **request.payload}
        blobs = context["blobs"]
        if not isinstance(blobs, dict):
            raise ValueError("blobs must map slots to mounted files")
        blob_paths = {}
        for slot, target in blobs.items():
            host = _mounted_path(target, mounts) if isinstance(target, str) else None
            if host is None or not host.is_file():
                raise ValueError(f"expected mounted blob file: {target!r}")
            if not docker and host.stat().st_mode & 0o222:
                raise ValueError(f"development blob must be read-only: {target}")
            blob_paths[slot] = str(host)
        context["inputs"] = _input_paths(context["inputs"], mounts, host_paths=not docker)
        env = None
        cwd = None
        if docker:
            command = _docker_command(name, config, script, output_dir, mounts)
            context["output_dir"] = "/work/output"
        else:
            context.update(blobs=blob_paths, output_dir=str(output_dir))
            command = [config.python_bin, "-I", "-B", "-X", "utf8", "-c", _HARNESS, str(script)]
            env = {key: os.environ[key] for key in ("SystemRoot", "TEMP", "TMP", "TMPDIR") if key in os.environ}
            env["LILIES_OUTPUT_DIR"] = str(output_dir)
            env["LILIES_MAX_OUTPUT_BYTES"] = str(config.max_output_bytes)
            cwd = output_dir

        payload = json.dumps(context, allow_nan=False).encode("utf-8")
        timeout = (request.timeout_seconds if "timeout_seconds" in request.model_fields_set
                   else config.default_timeout_seconds)
        start = time.monotonic()
        deadline = start + timeout
        limit = config.max_output_bytes
        timed_out = False
        with tempfile.TemporaryFile() as stdin:
            stdin.write(payload)
            stdin.seek(0)
            try:
                process = subprocess.Popen(command, stdin=stdin, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                           cwd=cwd, env=env, start_new_session=os.name == "posix")
            except OSError as exc:
                if docker:
                    raise SandboxUnavailableError(f"could not launch Docker: {exc}") from exc
                raise
            launch_error = ""
            try:
                stdout = _Capture(process.stdout, limit)
                stderr = _Capture(process.stderr, max(8192, limit) if docker else limit)
                for stream in (stdout, stderr):
                    stream.thread.start()
                try:
                    process.wait(timeout=max(0, deadline - time.monotonic()))
                    for stream in (stdout, stderr):
                        stream.thread.join(max(0, deadline - time.monotonic()))
                    timed_out = any(stream.thread.is_alive() for stream in (stdout, stderr))
                except subprocess.TimeoutExpired:
                    timed_out = True
                if timed_out:
                    if os.name == "posix":
                        try:
                            os.killpg(process.pid, signal.SIGKILL)
                        except ProcessLookupError:
                            pass
                    else:
                        process.kill()
                    process.wait()
                elif docker and process.returncode in (1, 125):
                    message = stderr.data.decode("utf-8", "replace")
                    if _daemon_unavailable(message):
                        launch_error = message
            finally:
                if docker:
                    try:
                        self._remove(name)
                    except SandboxCleanupError as exc:
                        if launch_error and _daemon_unavailable(str(exc)):
                            raise SandboxUnavailableError(launch_error) from exc
                        raise
            if launch_error and process.returncode == 125:
                raise SandboxUnavailableError(launch_error)
            if timed_out:
                for stream in (stdout, stderr):
                    stream.thread.join(0.25)

        stdout_text = stdout.data[:limit].decode("utf-8", "replace")
        stderr_text = stderr.data[:limit].decode("utf-8", "replace")
        code = process.returncode
        output = {}
        if not timed_out and code == 0:
            try:
                if stdout.size > limit:
                    raise ValueError("step JSON exceeds max_output_bytes")
                output = json.loads(stdout.data)
                if not isinstance(output, dict):
                    raise ValueError("expected a JSON object from the step")
            except ValueError as exc:
                raise ValueError(f"invalid step result: {exc}") from exc
        return SandboxResult(code, output, stdout_text, stderr_text, stdout.size > limit,
                             stderr.size > limit, int((time.monotonic() - start) * 1000),
                             config.mode, timed_out)
