"""Acceptance against actual Foundry, Appliance, HTTP and SQLite implementations."""
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from queue import Empty, Queue
from threading import Thread
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import ProxyHandler, Request, build_opener
import asyncio
import json
import os
import runpy
import shutil
import sqlite3
import subprocess
import sys
import tarfile

import pytest

from lilies.api import create_app
from lilies.sandbox import SandboxConfig, SandboxMode
from reference_oracle import blind_metrics, evaluate, load

PACKAGE = Path(__file__).resolve().parents[1]
REPO = PACKAGE.parents[2]
PACKAGE_ID = "daily-wafer-triage"
RUNS = "/api/v1/runs"
CATALOG = "/api/v1/packages"
SLOT = "/api/v1/environments/connectors"
FORMS = "/api/v1/daily-forms"
POST = "/api/v1/predictions"
OUTCOME = POST + "/outcome"
BATCHES = load("mocks/seed_batches.json")["batches"]
DATE_1, DATE_2, DATE_3 = sorted(BATCHES)
TOKEN = "tutorial-fixture-token-d2ce7333"
V1, V2 = "1.0.0", "1.1.0"


def command(module, *argv):
    pythonpath = os.pathsep.join([str(REPO / "src"), str(REPO)])
    proc = subprocess.run(
        [sys.executable, "-B", "-m", module, *map(str, argv)], cwd=REPO,
        env={**os.environ, "PYTHONPATH": pythonpath, "PYTHONIOENCODING": "utf-8"},
        capture_output=True, encoding="utf-8", timeout=90,
    )
    assert proc.returncode == 0, (proc.args, proc.stdout, proc.stderr)
    return json.loads(proc.stdout)


async def asgi_request(app, method, path, body):
    scope = dict(type="http", asgi={"version": "3.0", "spec_version": "2.4"}, http_version="1.1",
                 method=method, scheme="http", path=path, raw_path=path.encode(), root_path="",
                 query_string=b"", headers=[(b"content-type", b"application/json")],
                 server=("localhost", 80), client=("test", 1))
    messages = []
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            await asyncio.Future()
        sent = True
        return {"type": "http.request", "body": body or b""}

    async def send(message):
        messages.append(message)

    await app(scope, receive, send)
    return messages[0]["status"], b"".join(m["body"] for m in messages[1:])


def exchange(client, method, path, *, payload=None, params=None, headers=None):
    body = None if payload is None else json.dumps(payload, allow_nan=False).encode()
    if not isinstance(client, str):
        return asyncio.run(asgi_request(client, method, path, body))
    url = client + path + ("?" + urlencode(params) if params else "")
    headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json", **(headers or {})}
    req = Request(url, data=body, method=method, headers=headers)
    try:
        response = build_opener(ProxyHandler({})).open(req, timeout=15)
    except HTTPError as exc:
        response = exc
    with response:
        return response.status, response.read()


def request(client, method, path, **kwargs):
    status, content = exchange(client, method, path, **kwargs)
    assert 200 <= status < 300, content
    return json.loads(content)


@contextmanager
def business_service(path, *, disconnect=0):
    with (path.parent / "http.log").open("w+", encoding="utf-8") as log:
        proc = subprocess.Popen(
            [sys.executable, "-B", str(PACKAGE / "mocks/service.py"), "--db", str(path),
             "--port", "0", "--disconnect-after-commit", str(disconnect)],
            stdout=subprocess.PIPE, stderr=log, text=True,
        )
        lines = Queue()
        Thread(target=lambda: lines.put(proc.stdout.readline()), daemon=True).start()
        try:
            try:
                ready = lines.get(timeout=20)
            except Empty:
                ready = ""
            assert ready, Path(log.name).read_text(encoding="utf-8")
            yield f"http://127.0.0.1:{json.loads(ready)['port']}"
        finally:
            proc.terminate()
            proc.wait(timeout=15)
            proc.stdout.close()


def package_install(package, version, foundry_data, data, packages, *, stage=False):
    expected = load("dev/dataset.lock.json")["artifact_sha256"]["dev/wafer_logreg_v1.model.json"]
    assert command("foundry.cli", "build", package)["version"] == version
    archive = data.parent / f"{PACKAGE_ID}-{version}.lilies.tar"
    contract = command("foundry.cli", "bundle", package, "--data-dir", foundry_data, "--bundle-dir", archive)
    assert set(contract["package_files"]) == {"manifest.json", "steps/predict.py"}
    blobs = {expected, contract["package_archive_sha256"]}
    with tarfile.open(archive) as tar:
        assert {entry.name for entry in tar if entry.isfile()} == {
            "bundle/bundle_manifest.json",
            *(f"bundle/package/{package.name}/{p}" for p in contract["package_files"]),
            *(f"bundle/blobs/sha256/{digest}" for digest in blobs),
        }
    command("foundry.cli", "import-bundle", archive, "--data-dir", data, "--packages-dir", packages,
            *(["--no-activate"] if stage else []))
    for digest in blobs:
        assert sha256((data / "blobs/sha256" / digest).read_bytes()).hexdigest() == digest


def bind(data, client):
    command("lilies.cli", "--data-dir", data, "env", "bind-connector", "--slot", "daily_form_api",
            "--base-url", client, "--methods", "GET,POST",
            "--paths", ",".join((FORMS, POST, OUTCOME)), "--secret-env", "WAFER_DEMO_TOKEN")


def appliance(root, mode):
    data, packages, foundry_data = (root / name for name in ("data", "packages", "foundry"))
    model = PACKAGE / "dev/wafer_logreg_v1.model.json"
    digest = load("dev/dataset.lock.json")["artifact_sha256"]["dev/wafer_logreg_v1.model.json"]
    command("lilies.cli", "--data-dir", foundry_data, "blob", "ingest", model, "--expected-sha256", digest)
    package_install(PACKAGE, V1, foundry_data, data, packages)
    app = create_app(data, SandboxConfig(mode=mode), packages)
    return app, foundry_data, data, packages


def run_body(day):
    return {"package_id": PACKAGE_ID, "inputs": {}, "params": {"batch_date": day}}


def start_run(client, day):
    result = request(client, "POST", RUNS, payload=run_body(day))
    assert result["status"] == "completed"
    return result["run_id"]


def partition(expected):
    return ({key for key, val in expected.items() if not val["quarantine"]},
            {key for key, val in expected.items() if val["quarantine"]})


def writebacks(path):
    with closing(sqlite3.connect(path)) as db:
        return {key: (json.loads(body), count) for key, body, count in db.execute(
            "SELECT form_id, payload_json, write_count FROM prediction_writebacks"
        )}


def receipt_rows(path):
    with closing(sqlite3.connect(path)) as db:
        return {key: (digest, json.loads(receipt)) for key, digest, receipt in db.execute(
            "SELECT idempotency_key, payload_sha256, receipt_json FROM idempotency_receipts"
        )}


def report(client, run_id, detail=None):
    if detail is None:
        detail = request(client, "GET", f"{RUNS}/{run_id}")
    artifact, = detail["artifacts"]
    assert artifact["name"] == "daily_triage_summary.json"
    return request(client, "GET", f"{RUNS}/{run_id}/artifacts/{artifact['id']}/download")


def assert_scores(client, run_id, expected, version):
    summary = report(client, run_id)
    assert summary["model_version"] == version
    assert summary["total_rows"] == len(expected)
    assert [row["form_id"] for row in summary["rows"]] == list(expected)
    for row in summary["rows"]:
        ref = expected[row["form_id"]]
        assert abs(row["failure_probability"] - ref["probability"]) < 1e-9
        assert row["prediction_badge"] == ref["badge"]
        assert row["quarantine"] is ref["quarantine"]
        assert bool(row["quarantine_reason"]) is ref["quarantine"]
    passed, held = partition(expected)
    items = request(client, "GET", f"{RUNS}/{run_id}/quarantine")
    assert {item["raw_row"]["form_id"] for item in items} == held
    for item in items:
        raw = item["raw_row"]
        assert raw["_lilies_source_table"] == "fetch_daily_forms"
        assert raw["_source_row_index"] == item["source_row_index"] == list(expected).index(raw["form_id"])
    assert set(expected) == passed | held and not passed & held
    return passed, held


def active_version(client):
    record, = request(client, "GET", CATALOG)["packages"]
    return record["version"]


def assert_written(row, form_id, expected, version):
    assert row["form_id"] == form_id and row["model_version"] == version
    assert row["prediction_badge"] == expected[form_id]["badge"]
    assert abs(row["failure_probability"] - expected[form_id]["probability"]) < 1e-9


@pytest.mark.parametrize("version,folder", [(V1, PACKAGE), (V2, PACKAGE / "dev/v1.1.0_upgrade")])
def test_empty_and_extreme_batch(tmp_path, version, folder):
    main = runpy.run_path(str(folder / "steps/predict.py"))["main"]
    model = PACKAGE / "dev/wafer_logreg_v1.model.json"
    rows = []
    context = dict(upstream_outputs={"fetch_daily_forms": {"items": rows}}, blobs={"risk_model": str(model)},
                   params={"review_margin": 0.08 if version == V1 else 0.05, "batch_date": DATE_1},
                   output_dir=str(tmp_path))
    assert evaluate(rows, version) == {}
    assert blind_metrics(evaluate(rows, version)) == dict(tp=0, tn=0, fp=0, fn=0)
    result = main(context)
    assert result["expected_total_rows"] == 0 and result["records"] == []
    assert json.loads((tmp_path / result["daily_triage_summary"]).read_bytes())["rows"] == []
    clean = next(r for r in BATCHES[DATE_1] if not evaluate([r], version)[r["form_id"]]["quarantine"])
    sensors = {f["name"]: 1e308 for f in json.loads(model.read_bytes())["features"]}
    rows.extend([dict(clean, **sensors, form_id="extreme"), clean])
    held, passed = main(context)["records"]
    assert held["quarantine"] and held["prediction_badge"] == "🟡 待人工复核"
    assert "超出模型数值范围" in held["quarantine_reason"]
    assert not passed["quarantine"]
    expected = evaluate(rows, version)
    for row in (held, passed):
        key = row["form_id"]
        assert row["quarantine"] is expected[key]["quarantine"]
        assert_written(row, key, expected, version)


def test_provenance_and_held_out_labels():
    lock = load("dev/dataset.lock.json")
    truth = load("tests/ground_truth_blind.json")["labels"]
    all_rows = [row for rows in BATCHES.values() for row in rows]
    assert len(all_rows) == 68
    assert set(truth) == {row["form_id"] for row in all_rows}
    assert lock["rows"] == 1567 and lock["classes"] == {"pass": 1463, "fail": 104}
    assert lock["split"]["demo_batches"] == {day: len(rows) for day, rows in BATCHES.items()}
    assert lock["split"]["train_before"] <= DATE_1
    for name, digest in lock["artifact_sha256"].items():
        assert sha256((PACKAGE / name).read_bytes()).hexdigest() == digest
    model = load("dev/wafer_logreg_v1.model.json")
    assert len(model["features"]) == 14
    assert all(set(row) == {"form_id", "batch_date", "inspected_at", *(f["name"] for f in model["features"])}
               for row in all_rows)
    assert all(row["inspected_at"] == truth[row["form_id"]]["inspected_at"] for row in all_rows)
    metrics = blind_metrics(evaluate(all_rows, V1))
    assert sum(metrics.values()) == len(all_rows)
    assert metrics["tp"] + metrics["fn"] == sum(v["failed"] for v in truth.values()) > 0


def test_delivery_lifecycle(tmp_path, monkeypatch):
    monkeypatch.setenv("WAFER_DEMO_TOKEN", TOKEN)
    client, foundry_data, data, packages = appliance(tmp_path, SandboxMode.SUBPROCESS_DEV)
    first, second = (evaluate(BATCHES[day], V1) for day in (DATE_1, DATE_2))
    first_pass, _ = partition(first)
    business = tmp_path / "business.sqlite"
    # First batch passes, one repaired row passes, then disconnect on the second day's first write.
    with business_service(business, disconnect=len(first_pass) + 2) as remote:
        bind(data, remote)
        assert exchange(client, "GET", "/")[0] == 200
        assert active_version(client) == V1
        binding = request(client, "GET", SLOT)
        assert exchange(remote, "GET", FORMS, headers={"Authorization": "Bearer invalid"})[0] == 401
        assert request(remote, "GET", FORMS, params={"batch_date": DATE_1})["items"] == BATCHES[DATE_1]

        parent = start_run(client, DATE_1)
        passed, held = assert_scores(client, parent, first, V1)
        writes_before = writebacks(business)
        receipts_before = receipt_rows(business)
        assert passed == set(writes_before) and not held & set(writes_before)
        assert all(count == 1 and body["model_version"] == V1 and
                   body["prediction_badge"] == first[key]["badge"] and
                   abs(body["failure_probability"] - first[key]["probability"]) < 1e-9
                   for key, (body, count) in writes_before.items())

        repairs = request(client, "GET", f"{RUNS}/{parent}/quarantine")
        item, = [row for row in repairs if row["raw_row"]["form_id"] == "secom-1235"]
        missing = item["raw_row"]
        sensor = "sensor_059"
        assert missing[sensor] is None and sensor in item["editable_columns"] and "缺少关键" in item["reason"]
        donor = next(row for row in BATCHES[DATE_1] if row["form_id"] == "secom-1229")
        observed = donor[sensor]
        other_reading = next(row[sensor] for row in BATCHES[DATE_1] if row[sensor] not in (None, observed))
        saved_page = request(remote, "GET", FORMS, params={"batch_date": DATE_1, "page_size": 10})
        assert saved_page["items"] == BATCHES[DATE_1][:10] and saved_page["total_pages"] == 3
        # Change both order and a measurement on the live source after the parent run.
        with closing(sqlite3.connect(business)) as db, db:
            db.execute("UPDATE daily_forms SET position=-position WHERE batch_date=?", (DATE_1,))
            db.execute("UPDATE daily_forms SET form_json=? WHERE form_id=?",
                       (json.dumps(dict(donor, **{sensor: other_reading})), donor["form_id"]))
        saved_next = request(remote, "GET", FORMS, params={
            "batch_date": DATE_1, "page_size": 10, "page": 2, "snapshot": saved_page["snapshot"]})
        assert saved_next["items"] == BATCHES[DATE_1][10:20]
        live_rows = request(remote, "GET", FORMS, params={"batch_date": DATE_1})["items"]
        assert [r["form_id"] for r in live_rows] == [r["form_id"] for r in reversed(BATCHES[DATE_1])]
        assert next(r[sensor] for r in live_rows if r["form_id"] == donor["form_id"]) != observed
        http_log = business.parent / "http.log"
        log_before = http_log.read_text(encoding="utf-8")

        # Reuse a real observed value to simulate an operator correction of the missing cell.
        request(client, "PATCH", f"{RUNS}/{parent}/quarantine/{item['id']}", payload={"updates": {sensor: observed}})
        child = request(client, "POST", f"{RUNS}/{parent}/quarantine/rerun", payload={})["run_id"]
        reviewed_rows = [dict(row, **{sensor: observed}) if row["form_id"] == missing["form_id"] else row
                         for row in BATCHES[DATE_1]]
        reviewed = evaluate(reviewed_rows, V1)
        child_pass, _ = assert_scores(client, child, reviewed, V1)
        assert child_pass == passed | {missing["form_id"]}
        new_requests = http_log.read_text(encoding="utf-8").removeprefix(log_before)
        assert "GET /api/v1/daily-forms " not in new_requests
        assert new_requests.count("POST /api/v1/predictions ") == 1
        assert request(client, "GET", f"{RUNS}/{child}")["parent_run_id"] == parent
        children = writebacks(business)
        assert set(children) == child_pass
        assert children[missing["form_id"]][1] == 1
        assert_written(children[missing["form_id"]][0], missing["form_id"], reviewed, V1)
        assert {k: children[k] for k in passed} == writes_before
        assert {k: receipt_rows(business)[k] for k in receipts_before} == receipts_before
        assert len(receipt_rows(business)) == len(receipts_before) + 1

        # Verify SQLite's real replay contract independently of Appliance receipt inheritance.
        replay_body, _ = children[missing["form_id"]]
        wire = f"triage:{missing['form_id']}:{V1}"
        headers = {"Idempotency-Key": wire}
        replay = request(remote, "POST", POST, payload=replay_body, headers=headers)
        assert replay == {"status": "duplicate_ignored", "report": receipt_rows(business)[wire][1]}
        assert exchange(remote, "POST", POST, payload=dict(replay_body, prediction_badge="different"), headers=headers)[0] == 409
        assert writebacks(business) == children

        status, failed = exchange(client, "POST", RUNS, payload=run_body(DATE_2))
        assert status == 500, failed
        interrupted = json.loads(failed)["detail"]["run_id"]
        assert request(client, "GET", f"{RUNS}/{interrupted}")["status"] == "interrupted"
        pending, = request(client, "GET", f"{RUNS}/{interrupted}/operations")
        key = pending["wire_idempotency_key"]
        assert pending["status"] == "unknown"
        committed, = set(writebacks(business)) - child_pass
        assert key == f"triage:{committed}:{V1}"
        saved_receipts = receipt_rows(business)
        assert key in saved_receipts and writebacks(business)[committed][1] == 1

        log_before_resume = http_log.read_text(encoding="utf-8")
        assert command("lilies.cli", "--data-dir", data, "--sandbox-mode", "subprocess_dev",
                       "resume", interrupted)["status"] == "completed"
        second_pass, second_held = assert_scores(client, interrupted, second, V1)
        resumed = writebacks(business)
        assert set(resumed) == child_pass | second_pass
        assert not second_held & set(resumed)
        assert request(client, "GET", f"{RUNS}/{interrupted}")["package"]["version"] == V1
        for form_id, (body, count) in resumed.items():
            assert count == 1
            assert_written(body, form_id, second if form_id in second_pass else reviewed, V1)
        assert {k: receipt_rows(business)[k] for k in saved_receipts} == saved_receipts
        operations = request(client, "GET", f"{RUNS}/{interrupted}/operations")
        completed, = [op for op in operations if op["wire_idempotency_key"] == key]
        assert completed["status"] == "completed" and completed["receipt"] == saved_receipts[key][1]
        resume_requests = http_log.read_text(encoding="utf-8").removeprefix(log_before_resume)
        assert resume_requests.count("GET /api/v1/predictions/outcome ") == 1
        assert resume_requests.count("POST /api/v1/predictions ") == len(second_pass) - 1

        old_detail = request(client, "GET", f"{RUNS}/{parent}")
        old_events = request(client, "GET", f"{RUNS}/{parent}/events")
        old_report = report(client, parent, old_detail)
        upgrade = tmp_path / "upgrade" / f"{PACKAGE_ID}.lilies"
        shutil.copytree(PACKAGE / "dev/v1.1.0_upgrade", upgrade)
        package_install(upgrade, V2, foundry_data, data, packages, stage=True)
        assert active_version(client) == V1
        prefix = ("--data-dir", data, "package")
        versions = command("lilies.cli", *prefix, "versions", PACKAGE_ID, "--packages-dir", packages)
        assert {v["version"]: v["active"] for v in versions["installed_versions"]} == {V1: True, V2: False}
        command("lilies.cli", *prefix, "activate", PACKAGE_ID, V2, "--packages-dir", packages)
        assert active_version(client) == V2
        upgraded = start_run(client, DATE_2)
        upgraded_scores = evaluate(BATCHES[DATE_2], V2)
        next_pass, next_held = assert_scores(client, upgraded, upgraded_scores, V2)
        latest = writebacks(business)
        for key in next_pass:
            body, count = latest[key]
            assert_written(body, key, upgraded_scores, V2)
            assert count == (2 if key in second_pass else 1)
        assert any(latest[k][0]["prediction_badge"] == "🟠 重点巡检" for k in next_pass)
        assert not next_held & {k for k, (body, _) in latest.items() if body["model_version"] == V2}
        assert request(client, "GET", SLOT) == binding
        assert request(client, "GET", f"{RUNS}/{parent}") == old_detail
        assert request(client, "GET", f"{RUNS}/{parent}/events") == old_events
        assert old_detail["package"]["version"] == V1
        assert report(client, parent, old_detail) == old_report
        command("lilies.cli", *prefix, "activate", PACKAGE_ID, V1, "--packages-dir", packages)
        assert active_version(client) == V1
        assert request(client, "GET", f"{RUNS}/{upgraded}")["package"]["version"] == V2
        assert writebacks(business) == latest
        rolled_back = start_run(client, DATE_3)
        assert request(client, "GET", f"{RUNS}/{rolled_back}")["package"]["version"] == V1
        third = evaluate(BATCHES[DATE_3], V1)
        third_pass, _ = assert_scores(client, rolled_back, third, V1)
        assert third_pass and set(third).isdisjoint(latest)
        after_rollback = writebacks(business)
        assert set(after_rollback) == set(latest) | third_pass
        for form_id in third_pass:
            body, count = after_rollback[form_id]
            assert count == 1
            assert_written(body, form_id, third, V1)


def test_docker_matches_subprocess(tmp_path, monkeypatch):
    docker = shutil.which("docker")
    if not docker or subprocess.run([docker, "info", "--format", "{{.ServerVersion}}"],
                                    capture_output=True, timeout=25).returncode:
        pytest.skip("Docker daemon is not reachable")
    image = SandboxConfig().image
    if subprocess.run([docker, "image", "inspect", image], capture_output=True, timeout=25).returncode:
        subprocess.run([docker, "build", "-f", "docker/python-step.Dockerfile", "-t", image, "."],
                       cwd=REPO, check=True, timeout=300)

    monkeypatch.setenv("WAFER_DEMO_TOKEN", TOKEN)
    business = tmp_path / "business.sqlite"
    results = []
    with business_service(business) as remote:
        for mode in (SandboxMode.SUBPROCESS_DEV, SandboxMode.DOCKER):
            client, _, data, _ = appliance(tmp_path / mode.value, mode)
            bind(data, remote)
            run = start_run(client, DATE_3)
            assert_scores(client, run, evaluate(BATCHES[DATE_3], V1), V1)
            results.append(report(client, run))
    for a, b in zip(results[0]["rows"], results[1]["rows"]):
        assert abs(a.pop("failure_probability") - b.pop("failure_probability")) < 1e-12
    assert results[0] == results[1]
