from __future__ import annotations

import io
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from lilies import sandbox
from lilies.sandbox import (
    SandboxCleanupError, SandboxConfig, SandboxExecutor, SandboxMode, SandboxRequest,
    SandboxUnavailableError, build_docker_command, normalize_host_mount_path,
)


@pytest.fixture
def request_paths(tmp_path):
    step = tmp_path / "step.py"
    step.write_text("def main(context): return {}", encoding="utf-8")
    output = tmp_path / "result dir"
    output.mkdir()
    data = tmp_path / "read me"
    data.write_text("data", encoding="utf-8")
    return dict(script_path=step, payload={}, output_dir=output,
                read_only_mounts={"/mnt/inputs/z": data, "/mnt/inputs/a": data})


def test_command(request_paths):
    request = SandboxRequest(**request_paths)
    cli = build_docker_command("test-run", request)
    assert cli[:5] == ["docker", "run", "--rm", "--name", "test-run"]
    for key, value in {"--network": "none", "--cap-drop": "ALL", "--security-opt": "no-new-privileges",
                       "--user": "10001:10001", "--tmpfs": "/tmp:rw,noexec,nosuid,size=128m",
                       "--cpus": "2", "--memory": "1g", "--pids-limit": "256"}.items():
        assert cli.count(key) == 1 and cli[cli.index(key) + 1] == value
    assert {"--read-only", "-i", "--pull=never"} <= set(cli)
    assert cli[-4:-1] == ["lilies-python-step:latest", "python", "-c"]
    assert {"LILIES_OUTPUT_DIR=/work/output", "PYTHONDONTWRITEBYTECODE=1"} <= {
        cli[i+1] for i, arg in enumerate(cli) if arg == "-e"}
    volumes = [cli[i+1] for i, arg in enumerate(cli) if arg == "-v"]
    assert volumes == [
        f"{request.script_path}:/work/step.py:ro", f"{request.output_dir}:/work/output:rw",
        *[f"{request.read_only_mounts[dest]}:{dest}:ro" for dest in sorted(request.read_only_mounts)],
    ]


def test_populated_output_directory_rejected_before_launch(request_paths, monkeypatch):
    existing = request_paths["output_dir"] / "existing"
    existing.write_bytes(b"keep")
    request = SandboxRequest(**request_paths)
    launch = Mock()
    monkeypatch.setattr(subprocess, "Popen", launch)
    with pytest.raises(ValueError, match="output directory must be empty"):
        build_docker_command("test", request)
    for mode in SandboxMode:
        with pytest.raises(ValueError, match="output directory must be empty"):
            SandboxExecutor(SandboxConfig(mode=mode)).execute(request)
    launch.assert_not_called()
    assert existing.read_bytes() == b"keep"


@pytest.mark.parametrize("target", ["relative", "/mnt/../work", "/work/output", "/mnt/data:rw",
                                    "/mnt//data", "/mnt/x/", "/proc"])
def test_invalid_container_mount(target, request_paths):
    request_paths["read_only_mounts"] = {target: request_paths["script_path"]}
    with pytest.raises(ValueError):
        build_docker_command("test", SandboxRequest(**request_paths))


def test_host_mount_validation(tmp_path, request_paths):
    step = request_paths["script_path"]
    with pytest.raises(ValueError, match="traversal"):
        normalize_host_mount_path(tmp_path / ".." / tmp_path.name / step.name)
    with pytest.raises(ValueError, match="outside"):
        normalize_host_mount_path(step, allowed_root=request_paths["output_dir"])
    with pytest.raises(FileNotFoundError):
        build_docker_command("test", SandboxRequest(**dict(request_paths, read_only_mounts={"/data": tmp_path/"gone"})))
    with pytest.raises(ValueError, match="overlaps"):
        build_docker_command("test", SandboxRequest(**dict(request_paths, output_dir=tmp_path)))


def test_symlink_escape(tmp_path, request_paths):
    root = request_paths["output_dir"]
    link = root / "link"
    if os.name == "nt":
        # Directory junctions exercise ancestor redirection without SeCreateSymbolicLinkPrivilege.
        import _winapi
        source = tmp_path / "source"
        source.mkdir()
        (source / "step.py").write_text("def main(ctx): return {}")
        _winapi.CreateJunction(str(source), str(link))
        link = link / "step.py"
    else:
        link.symlink_to(request_paths["script_path"])
    with pytest.raises(ValueError):
        normalize_host_mount_path(link, allowed_root=root)
    with pytest.raises(ValueError):
        build_docker_command("test", SandboxRequest(**dict(request_paths, script_path=link)))


def test_allowed_root_rejects_in_root_redirection(tmp_path):
    directory = tmp_path / "data"
    directory.mkdir()
    (directory / "value").touch()
    link = tmp_path / "alias"
    if os.name == "nt":
        import _winapi
        _winapi.CreateJunction(str(directory), str(link))
    else:
        link.symlink_to(directory, target_is_directory=True)
    for path in (link, link / "value"):
        with pytest.raises(ValueError, match="redirected mount path"):
            normalize_host_mount_path(path, allowed_root=tmp_path)
    with pytest.raises(ValueError, match="redirected mount path"):
        normalize_host_mount_path(directory / "value", allowed_root=link)


@pytest.mark.parametrize("timeout", [0, 301, True, "60"])
def test_invalid_timeout(request_paths, timeout):
    with pytest.raises(ValueError):
        SandboxRequest(**request_paths, timeout_seconds=timeout)
    with pytest.raises(ValueError):
        SandboxConfig(default_timeout_seconds=timeout)


def fake_cli(monkeypatch, code, stderr=b""):
    process = Mock(returncode=code, pid=12345, stdout=io.BytesIO(b""), stderr=io.BytesIO(stderr))
    launch = Mock(return_value=process)
    monkeypatch.setattr(subprocess, "Popen", launch)
    return process, launch


@pytest.mark.parametrize("cleanup_error", [False, True])
def test_docker_timeout(monkeypatch, request_paths, cleanup_error):
    process, launch = fake_cli(monkeypatch, -9)
    process.wait.side_effect = [subprocess.TimeoutExpired("docker", 1), -9]
    kill = process.kill
    if os.name == "posix":
        kill = Mock()
        monkeypatch.setattr(os, "killpg", kill)
    message = b"permission denied" if cleanup_error else b"Error: No such container"
    cleanup = Mock(return_value=subprocess.CompletedProcess([], 1, b"", message))
    monkeypatch.setattr(subprocess, "run", cleanup)
    executor = SandboxExecutor()
    request = SandboxRequest(**request_paths, timeout_seconds=1)
    if cleanup_error:
        with pytest.raises(SandboxCleanupError, match="permission denied"):
            executor.execute(request)
    else:
        result = executor.execute(request)
        assert result.timed_out and result.executor_mode == SandboxMode.DOCKER
    kill.assert_called_once()
    command = launch.call_args.args[0]
    assert cleanup.call_args.args[0] == ["docker", "rm", "-f", command[command.index("--name")+1]]


@pytest.mark.parametrize("code", [1, 125])
def test_no_fallback(monkeypatch, request_paths, code):
    request = SandboxRequest(**request_paths)
    _, launch = fake_cli(monkeypatch, code, b"Cannot connect to the Docker daemon")
    monkeypatch.setattr(subprocess, "run", Mock(return_value=subprocess.CompletedProcess(
        [], 1, b"", b"failed to connect to the Docker API")))
    with pytest.raises(SandboxUnavailableError, match="daemon"):
        SandboxExecutor().execute(request)
    launch.side_effect = FileNotFoundError("client missing")
    with pytest.raises(SandboxUnavailableError, match="missing"):
        SandboxExecutor().execute(request)
    assert [call.args[0][0] for call in launch.call_args_list] == ["docker", "docker"]


def test_docker_always_removes_completed_container(monkeypatch, request_paths):
    process, launch = fake_cli(monkeypatch, 0)
    process.stdout = io.BytesIO(b'{"count":1}')
    cleanup = Mock(return_value=subprocess.CompletedProcess([], 0, b"", b""))
    monkeypatch.setattr(subprocess, "run", cleanup)
    result = SandboxExecutor().execute(SandboxRequest(**request_paths))
    assert result.output == {"count": 1} and result.executor_mode is SandboxMode.DOCKER
    command = launch.call_args.args[0]
    assert cleanup.call_args.args[0] == ["docker", "rm", "-f", command[command.index("--name")+1]]


def dev(**config):
    return SandboxExecutor(SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV, **config))


def test_dev_real_step(monkeypatch, request_paths, tmp_path):
    monkeypatch.setenv("LILIES_TEST_SECRET", "host-only")
    blob = tmp_path / "blob"
    blob.write_bytes(b"abc")
    blob.chmod(0o444)
    request_paths["script_path"].write_text(
        'import os\nfrom pathlib import Path\nprint("import log")\n'
        'def main(ctx):\n'
        '    print("step log")\n'
        '    assert "LILIES_TEST_SECRET" not in os.environ\n'
        '    assert os.getcwd() == ctx["output_dir"] == os.environ["LILIES_OUTPUT_DIR"]\n'
        '    data = Path(ctx["inputs"]["file"]).read_text() + Path(ctx["blobs"]["s"]).read_text()\n'
        '    Path(ctx["output_dir"], "result").write_text(data)\n'
        '    return ctx["params"]\n', encoding="utf-8")
    request_paths["read_only_mounts"]["/mnt/blobs/s"] = blob
    request_paths["payload"] = {"inputs": {"file": "/mnt/inputs/z"}, "params": {"value": "值"},
                                "blobs": {"s": "/mnt/blobs/s"}}
    try:
        result = dev().execute(SandboxRequest(**request_paths))
    finally:
        blob.chmod(0o600)
    assert result.exit_code == 0, result.stderr
    assert result.output == json.loads(result.stdout) == {"value": "值"}
    assert result.stderr.splitlines() == ["import log", "step log"]
    assert not (result.stdout_truncated or result.stderr_truncated or result.timed_out)
    assert result.executor_mode is SandboxMode.SUBPROCESS_DEV
    assert (request_paths["output_dir"] / "result").read_text() == "dataabc"
    assert request_paths["payload"]["blobs"]["s"] == "/mnt/blobs/s"


def test_dev_requires_declared_read_only_blobs(request_paths):
    with pytest.raises(ValueError, match="read-only"):
        dev().execute(SandboxRequest(**dict(request_paths, payload={"blobs": {"slot": "/mnt/inputs/a"}})))
    with pytest.raises(ValueError, match="mounted blob"):
        dev().execute(SandboxRequest(**dict(request_paths, payload={"blobs": {"slot": "missing"}})))


def test_directory_mount(request_paths, tmp_path):
    source = tmp_path / "source"
    source.mkdir()
    (source / "value").write_text("ok")
    request_paths.update(read_only_mounts={"/mnt/data": source}, payload={"inputs": ["/mnt/data/value"]})
    request_paths["script_path"].write_text(
        'from pathlib import Path\ndef main(ctx): return {"v": Path(ctx["inputs"][0]).read_text()}')
    assert dev().execute(SandboxRequest(**request_paths)).output == {"v": "ok"}
    request_paths["payload"] = {"inputs": ["/mnt/data/../step.py"]}
    with pytest.raises(ValueError, match="traversal"):
        dev().execute(SandboxRequest(**request_paths))


def test_real_timeout(request_paths):
    request_paths["script_path"].write_text("import time\ndef main(ctx): time.sleep(60)")
    result = dev(default_timeout_seconds=1).execute(SandboxRequest(**request_paths))
    assert result.timed_out and result.exit_code != 0 and result.output == {}
    assert 900 <= result.duration_ms < 5000


def test_bounded_output(request_paths):
    request_paths["script_path"].write_text(
        'def main(ctx):\n    print("log" * 100000)\n    return {"v": "x" * 10000}')
    result = dev(max_output_bytes=40).execute(SandboxRequest(**request_paths))
    assert result.stdout_truncated and result.stderr_truncated
    assert len(result.stdout) == len(result.stderr) == 40
    assert result.output == {} and result.exit_code != 0


def test_invalid_step_result(request_paths):
    request_paths["script_path"].write_text("def main(ctx): return []")
    result = dev().execute(SandboxRequest(**request_paths))
    assert result.exit_code != 0 and "must return a dict" in result.stderr and result.output == {}
