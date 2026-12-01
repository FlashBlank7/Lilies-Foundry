from __future__ import annotations

import hashlib
import json
import os
import socket
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from pathlib import Path
from runpy import run_path
from urllib.error import HTTPError
from urllib.parse import quote, urlencode
from urllib.request import ProxyHandler, Request, build_opener

import pytest
import uvicorn

from lilies.api import create_app
from lilies.environment import ConnectorBinding
from lilies.http_step import HttpCall, MockHttpTransport
from lilies.sandbox import SandboxConfig, SandboxExecutor, SandboxMode


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "examples/g1-erp.lilies"
MOCK = run_path(str(PACKAGE / "mocks/fake_erp.py"))
expected_reports = run_path(str(PACKAGE / "tests/reference_oracle.py"))["expected_reports"]
TOKEN_ENV = "LILIES_G1_ERP_TEST_TOKEN"
RUNS = "/api/v1/runs"
CONNECTORS = "/api/v1/environments/connectors"
SALES = "/api/sales/daily"
TARGETS = "/api/targets"
REPORTS = "/api/kpi-reports"
OUTCOME = REPORTS + "/outcome"
CONNECTOR_PATHS = [SALES, TARGETS, REPORTS, OUTCOME]
NORMAL = "2026-08-07"
EMPTY = "2026-08-01"


def request(url, path, *, method="GET", body=None, headers=None):
    data = None if body is None else json.dumps(body).encode("utf-8")
    req = Request(url + path, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        response = build_opener(ProxyHandler({})).open(req, timeout=25)
    except HTTPError as error:
        response = error
    with response:
        return response.code, json.load(response)


def get(url, path):
    status, body = request(url, path)
    assert status == 200, body
    return body


@contextmanager
def running_erp(**options):
    with MOCK["FakeERPServer"](**options) as server:
        thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            yield server
        finally:
            server.shutdown()
            thread.join(timeout=5)
            assert not thread.is_alive()


@pytest.fixture
def api(tmp_path):
    app = create_app(tmp_path / "api-data", SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
    server = uvicorn.Server(uvicorn.Config(app, access_log=False, log_level="warning", lifespan="off", ws="none"))
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        url = f"http://127.0.0.1:{listener.getsockname()[1]}"
        thread = threading.Thread(target=server.run, kwargs={"sockets": [listener]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 10
            while not server.started and thread.is_alive() and time.monotonic() < deadline:
                thread.join(timeout=0.02)
            assert server.started, "Lilies API did not start"
            yield url
        finally:
            server.should_exit = True
            thread.join(timeout=10)
            assert not thread.is_alive()


@pytest.fixture
def cli(tmp_path):
    def invoke(*args, code=0):
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONDONTWRITEBYTECODE="1")
        command = [sys.executable, "-m", "lilies.cli", "--data-dir", str(tmp_path / "cli-data"),
                   "--sandbox-mode", "subprocess_dev", *map(str, args)]
        result = subprocess.run(command, env=env, cwd=tmp_path, capture_output=True, timeout=30)
        assert result.returncode == code, result.stderr
        return json.loads(result.stdout if code == 0 else result.stderr)
    return invoke


def bind_cli(cli, url, *options):
    return cli("env", "bind-connector", "--slot", "erp", "--base-url", url, "--methods", "GET,POST",
               "--paths", ",".join(CONNECTOR_PATHS), "--secret-env", TOKEN_ENV, *options)


def bind_api(api, erp_url):
    status, body = request(api, CONNECTORS, method="POST", body={
        "slot_name": "erp", "base_url": erp_url, "allowed_methods": ["GET", "POST"],
        "allowed_path_prefixes": CONNECTOR_PATHS, "secret_ref": f"env:{TOKEN_ENV}", "timeout_seconds": 20.0,
    })
    assert status == 200, body


def run_api(api, day):
    return request(api, RUNS, method="POST", body={
        "package_dir": str(PACKAGE), "inputs": {}, "params": {"report_date": day},
    })


def assert_result(result, day):
    assert result["status"] == "completed"
    assert result["quarantine_count"] == result["summary"]["quarantined_count"] == 0
    gate = result["summary"]["nodes"]["final_gate"]
    assert gate["rows_in"] == gate["rows_out"] == result["summary"]["passed_count"] == 3
    assert gate["rows_quarantined"] == 0
    assert result["summary"]["conservation_passed"] is True
    artifact, = result["artifacts"]
    path = Path(artifact["file_path"])
    assert path.name == "kpi_summary.json" and artifact["kind"] == "json"
    data = path.read_bytes()
    assert artifact["sha256"] == hashlib.sha256(data).hexdigest()
    assert artifact["size_bytes"] == len(data)
    summary = json.loads(data)
    assert summary["date"] == day and summary["stores"] == expected_reports(day)
    assert all(row["store"] in summary["summary"] for row in summary["stores"])
    if day == EMPTY:
        assert "当日无销售数据" in summary["summary"]


def assert_erp(erp, day):
    requests = get(erp.url, "/audit/requests")
    assert all(entry["authorized"] is True for entry in requests)
    reads = [entry for entry in requests if entry["endpoint"] == f"GET {SALES}"]
    assert [entry["params"] for entry in reads] == [
        {"date": day, "page": str(page), "page_size": "50"} for page in (range(1, 4) if day == NORMAL else (1,))
    ]
    assert [entry["params"] for entry in requests if entry["endpoint"] == f"GET {TARGETS}"] == [{"date": day}]
    posts = [entry for entry in requests if entry["endpoint"] == f"POST {REPORTS}"]
    expected = expected_reports(day)
    assert [entry["params"]["idempotency_key"] for entry in posts] == [f"kpi:{day}:{row['store']}" for row in expected]
    assert all(entry["result"] == "created" for entry in posts)
    assert get(erp.url, "/audit/kpi-reports?" + urlencode({"date": day})) == expected
    return requests


def test_normal_date_through_cli(cli, monkeypatch):
    with running_erp() as erp:
        monkeypatch.setenv(TOKEN_ENV, MOCK["TOKEN"])
        bind_cli(cli, erp.url)
        result = cli("run", PACKAGE, "--inputs", "{}", "--params", json.dumps({"report_date": NORMAL}))
        assert_result(result, NORMAL)
        assert_erp(erp, NORMAL)


def test_empty_date_through_api(api, monkeypatch):
    with running_erp() as erp:
        monkeypatch.setenv(TOKEN_ENV, MOCK["TOKEN"])
        bind_api(api, erp.url)
        status, result = run_api(api, EMPTY)
        assert status == 200, result
        assert_result(result, EMPTY)
        assert_erp(erp, EMPTY)
        assert get(api, f"{RUNS}/{result['run_id']}/quarantine") == []


def test_concurrent_resume_reuses_committed_receipt(api, monkeypatch):
    expected = expected_reports(NORMAL)
    fault_store = expected[1]["store"]
    logical_key = f"kpi:{NORMAL}:{fault_store}"
    wire_key = quote(logical_key, safe=":._-")
    monkeypatch.setenv(TOKEN_ENV, MOCK["TOKEN"])
    python_steps = []
    execute = SandboxExecutor.execute

    def observe_step(sandbox, step):
        python_steps.append(Path(step.script_path).name)
        return execute(sandbox, step)

    monkeypatch.setattr(SandboxExecutor, "execute", observe_step)
    with running_erp(disconnect_after_store=fault_store) as erp:
        bind_api(api, erp.url)
        status, error = run_api(api, NORMAL)
        assert status == 500, error
        run = f"{RUNS}/{error['detail']['run_id']}"
        assert get(api, run)["status"] == "interrupted"
        ops = get(api, run + "/operations")
        assert [op["status"] for op in ops] == ["completed", "unknown"]
        assert [json.loads(op["operation_key"]) for op in ops] == [[NORMAL, row["store"]] for row in expected[:2]]
        assert ops[1]["wire_idempotency_key"] == wire_key and ops[1]["receipt"] is None
        assert get(erp.url, "/audit/kpi-reports") == expected[:2]
        before = get(erp.url, "/audit/requests")
        assert before[-1]["fault"] == "post_commit_disconnect" and before[-1]["result"] == "created"
        previous_events = get(api, run + "/events")
        previous_artifacts = get(api, run)["artifacts"]
        assert python_steps == ["compute_kpi.py"]

        rotated = "erp-rotation-test-token"
        monkeypatch.setenv(TOKEN_ENV, rotated)
        erp.state.rotate_token(rotated)

        # Keep the winning resume in flight while all three competing claims are rejected.
        entered, release = threading.Event(), threading.Event()
        dispatch = erp.state.dispatch

        def hold_outcome(method, path, query, headers, read_report):
            if path == OUTCOME:
                entered.set()
                assert release.wait(timeout=15), "outcome was never released"
            return dispatch(method, path, query, headers, read_report)

        monkeypatch.setattr(erp.state, "dispatch", hold_outcome)
        barrier = threading.Barrier(4)

        def resume():
            barrier.wait(timeout=10)
            return request(api, run + "/resume", method="POST")

        with ThreadPoolExecutor(max_workers=4) as pool:
            futures = [pool.submit(resume) for _ in range(4)]
            try:
                assert entered.wait(timeout=8), "no resume reached ERP outcome lookup"
                assert get(api, run)["status"] == "running"
                finished = as_completed(futures, timeout=8)
                conflicts = [next(finished).result() for _ in range(3)]
                assert [status for status, _ in conflicts] == [409, 409, 409]
                winner, = [future for future in futures if not future.done()]
            finally:
                release.set()
            status, result = winner.result()
            assert status == 200, result

        requests = assert_erp(erp, NORMAL)
        assert requests[:len(before)] == before
        lookup, write = requests[len(before):]
        assert lookup["endpoint"] == f"GET {OUTCOME}"
        assert lookup["params"] == {"idempotency_key": logical_key, "wire_key": wire_key}
        assert write["endpoint"] == f"POST {REPORTS}" and write["params"]["store"] == expected[2]["store"]
        ops = get(api, run + "/operations")
        assert [op["status"] for op in ops] == ["completed"] * 3
        assert [op["receipt"] for op in ops] == expected
        assert_result(result, NORMAL)
        assert result["artifacts"] == previous_artifacts
        assert python_steps == ["compute_kpi.py"]
        assert all(event["node_id"] not in {"intake", "fetch_sales", "fetch_targets", "compute_kpi"}
                   for event in result["events"][len(previous_events):])


def test_durable_offline_resume_across_cli_processes(cli, tmp_path, monkeypatch):
    monkeypatch.setenv(TOKEN_ENV, MOCK["TOKEN"])
    state = tmp_path / "offline.json"
    MOCK["write_mock_state"](state, NORMAL, disconnect_after_post=2)
    bind_cli(cli, "http://127.0.0.1", "--transport", "mock", "--mock-state-path", state)
    expected = {quote(f"kpi:{NORMAL}:{row['store']}", safe=":._-"): row for row in expected_reports(NORMAL)}
    failed = cli("run", PACKAGE, "--inputs", "{}", "--params", json.dumps({"report_date": NORMAL}), code=1)
    assert json.loads(state.read_bytes())["receipts"] == dict(list(expected.items())[:2])
    assert_result(cli("resume", failed["run_id"]), NORMAL)
    final = json.loads(state.read_bytes())
    assert final["receipts"] == expected
    assert final["counts"] == {f"GET {SALES}": 3, f"GET {TARGETS}": 1, f"POST {REPORTS}": 3, f"GET {OUTCOME}": 1}


def test_same_offline_preset_matches_tcp_pages(tmp_path):
    state = tmp_path / "offline.json"
    MOCK["write_mock_state"](state, NORMAL)
    transport = MockHttpTransport()
    with running_erp() as erp:
        binding = ConnectorBinding(slot_name="erp", base_url=erp.url, allowed_path_prefixes=CONNECTOR_PATHS,
                                   transport_mode="mock", mock_state_path=str(state))
        auth = {"Authorization": "Bearer " + MOCK["TOKEN"]}
        for day, size, lengths in [(NORMAL, 50, [50, 50, 20]), (EMPTY, 50, [0]), (NORMAL, 30, [30] * 4)]:
            for page, length in enumerate(lengths, start=1):
                query = {"page_size": size, "page": page, "date": day}
                offline = transport.send(HttpCall(binding, "GET", SALES, query, {}, None))
                assert (offline.status_code, offline.body) == request(erp.url, SALES + "?" + urlencode(query), headers=auth)
                assert (offline.body["total"], offline.body["total_pages"]) == (sum(lengths), len(lengths) if length else 0)
                assert len(offline.body["rows"]) == length
            offline = transport.send(HttpCall(binding, "GET", TARGETS, {"date": day}, {}, None))
            assert (offline.status_code, offline.body) == request(erp.url, TARGETS + "?date=" + day, headers=auth)


def test_fake_erp_auth_idempotency_and_audit_reset():
    with running_erp(token="fixture-api-key", auth_header="X-API-Key", auth_scheme="") as erp:
        report = expected_reports(NORMAL)[0]
        url = erp.url
        auth = {"X-API-Key": "fixture-api-key"}
        sales = SALES + "?" + urlencode({"date": NORMAL, "page_size": 50, "page": 3})
        outcome = OUTCOME + "?idempotency_key=report-1"
        assert request(url, sales)[0] == request(url, sales, headers={"X-API-Key": "wrong"})[0] == 401
        status, page = request(url, sales, headers=auth)
        assert status == 200 and page["total"] == 120 and page["total_pages"] == 3 and len(page["rows"]) == 20
        assert request(url, outcome, headers=auth) == (200, {"status": "not_applied", "report": None})
        for key_headers in (auth, dict(auth, **{"Idempotency-Key": ""})):
            assert request(url, REPORTS, method="POST", body=report, headers=key_headers)[0] == 422
        headers = {**auth, "Idempotency-Key": "report-1"}
        assert request(url, REPORTS, method="POST", body=report, headers=headers) == (
            200, {"status": "created", "report": report})
        assert request(url, REPORTS, method="POST", body=dict(report, total_amount=0), headers=headers) == (
            200, {"status": "duplicate_ignored", "report": report})
        assert request(url, outcome, headers=auth) == (200, {"status": "completed", "report": report})
        assert get(url, "/audit/kpi-reports") == [report]
        assert request(url, "/audit/reset", method="POST") == (200, {"status": "reset"})
        assert get(url, "/audit/requests") == get(url, "/audit/kpi-reports") == []
