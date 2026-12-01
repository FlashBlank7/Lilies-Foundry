from __future__ import annotations

import hashlib
import json
import runpy
import shutil
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from fastapi import FastAPI

from lilies.api import create_app
from lilies.cas import BlobStore, canonical_contract_hash
from lilies.cli import main
from lilies.manifest import load_package
from lilies.model_host import ContractHashMismatchError
from lilies.runner import RunRequest, WorkflowRunner
from lilies.sandbox import SandboxConfig, SandboxMode
from test_workbench_api import exchange, upload


PACKAGE = Path(__file__).resolve().parents[1] / "examples" / "g4-legal.lilies"
ORACLE = runpy.run_path(str(PACKAGE / "tests" / "reference_oracle.py"))
HEALTH = "/api/v1/contracts/health?package_id=g4-legal"
CHAT = "/api/v1/copilot/chat"
RUNS = "/api/v1/runs"
CONNECTORS = "/api/v1/environments/connectors"
MODEL_PATH = "/v1/chat/completions"
CONNECTOR_PATH = "/erp/receipts"
SANDBOX = SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV)
WEIGHTS = b"synthetic-g4-lora-for-registration"


def _copilot_reply(history):
    if history["tool_results"]:
        return dict(reply="已查询工作流记录。", suggested_actions=["查看查询结果"])
    command = history["message"].split(maxsplit=1)[0]
    tools = {
        "list": ("list_deployed_packages", {}),
        "guide": ("inspect_package_inputs", {"package_id": history["context"]["package_id"]}),
        "explain": ("explain_run_quarantine", {"run_id": history["context"]["run_id"]}),
        "please": ("trigger_deployed_workflow", {"package_id": "g4-legal", "inputs": {"clauses": []}}),
    }
    name, arguments = tools[command]
    return dict(reply="即将查询。", suggested_actions=[], tool_call=dict(name=name, arguments=arguments))


@pytest.fixture
def upstream():
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_GET(self):
            calls.append((self.path, {}))
            self.send_error(403)

        def do_POST(self):
            payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, payload))
            if self.path != MODEL_PATH:
                self.send_error(403)
                return
            message = json.loads(payload["messages"][1]["content"])
            if payload["model"] == "assistant-base":
                output = _copilot_reply(message)
            else:
                output = ORACLE["model_response"](message["row"]["clause_id"])
            content = json.dumps({"choices": [{"message": {"content": json.dumps(output)}}]}).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(content)))
            self.end_headers()
            self.wfile.write(content)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", calls
        finally:
            server.shutdown()
            worker.join()


def api(app, method, path, body=None, *, status=200):
    actual, response, _ = exchange(app, method, path, body)
    assert actual == status, response
    return response


def _llm_config(package):
    return next(node.config for node in load_package(package).manifest.nodes if node.id == "llm_review")


@dataclass
class Station:
    app: FastAPI
    package: Path
    data: Path
    fixture: Path
    clauses: list[dict]
    calls: list[tuple[str, dict]]
    endpoint: str
    digest: str
    contract_hash: str


@pytest.fixture
def station(tmp_path, upstream, monkeypatch):
    monkeypatch.delenv("LILIES_COPILOT_MODEL", raising=False)
    monkeypatch.delenv("LILIES_MODEL_BLOB_DIR", raising=False)
    endpoint, calls = upstream
    package = tmp_path / "catalog" / PACKAGE.name
    shutil.copytree(PACKAGE, package)
    fixture = package / "tests" / "clauses_slice.json"
    clauses = json.loads(fixture.read_text(encoding="utf-8"))
    data = tmp_path / "data"
    app = create_app(data, SANDBOX, packages_dir=package.parent)
    config = _llm_config(package)
    expected_hash = canonical_contract_hash(config["context_policy"], [], config["output_schema"])
    assert expected_hash == ORACLE["expected_contract_hash"](config)
    blob = BlobStore(data).ingest_bytes(WEIGHTS, hashlib.sha256(WEIGHTS).hexdigest())
    api(app, "POST", "/api/v1/models", dict(model_id="shared", provider_kind="openai_compatible",
                                           endpoint_url=endpoint, served_model_name="shared-base"))
    api(app, "POST", "/api/v1/models/adapters", dict(adapter_id="clause-patch", slot_name=config["model_slot"],
                                                    base_model_id="shared", blob_sha256=blob.sha256,
                                                    expected_contract_hash=expected_hash))
    return Station(app, package, data, fixture, clauses, calls, endpoint, blob.sha256, expected_hash)


def _assert_review(station, run_id):
    expected = ORACLE["expected_report"](station.clauses)
    run_url = f"{RUNS}/{run_id}"
    run = api(station.app, "GET", run_url)
    assert run["status"] == "completed"
    summary = run["summary"]
    assert summary["conservation_passed"] is True
    assert summary["passed_count"] == expected["passed_count"] == 20
    assert summary["quarantined_count"] == expected["quarantined_count"] == 4
    assert summary["nodes"]["review_gate"]["rows_in"] == expected["total_count"] == 24

    quarantined = api(station.app, "GET", run_url + "/quarantine")
    expected_rows = [(index, row) for index, row in enumerate(expected["rows"]) if row["quarantine_reason"]]
    assert [(q["source_row_index"], q["raw_row"]["clause_id"], q["reason"]) for q in quarantined] == [
        (index, row["clause_id"], row["quarantine_reason"]) for index, row in expected_rows
    ]
    assert all(q["node_id"] == "review_gate" and q["editable_columns"] == ["clause_text", "statutes"]
               for q in quarantined)

    artifact, = run["artifacts"]
    assert (artifact["name"], artifact["kind"]) == ("legal_review_report", "json")
    status, content, headers = exchange(station.app, "GET", run_url + f"/artifacts/{artifact['id']}/download")
    assert status == 200 and b"legal_review_report.json" in headers[b"content-disposition"]
    assert hashlib.sha256(content).hexdigest() == artifact["sha256"]
    report = json.loads(content)
    assert report == expected
    passed = [row["review"] for row in report["rows"] if row["disposition"] == "passed"]
    assert {row["status"] for row in passed} == {"risk_found", "no_risk_found"}
    assert {row["risk_level"] for row in passed} == {"high", "medium", "low", None}


def test_green_contract_and_full_review_over_api(station):
    app = station.app
    health = api(app, "GET", HEALTH)["nodes"]["llm_review"]
    assert health["status"] == "green" and health["matched"] is True and health["bound"] is True
    assert health["expected_hash"] == health["actual_hash"] == station.contract_hash
    blob_path = BlobStore(station.data).resolve(station.digest, verify=True)
    blob = api(app, "GET", f"/api/v1/blobs/{station.digest}")
    assert blob["valid"] is True and blob["size_bytes"] == len(WEIGHTS) and blob_path.read_bytes() == WEIGHTS
    adapter, = api(app, "GET", "/api/v1/models")["adapters"]
    assert adapter["blob_sha256"] == station.digest and adapter["expected_contract_hash"] == station.contract_hash

    result = api(app, "POST", RUNS, dict(package_id="g4-legal", inputs={"clauses": station.clauses}))
    _assert_review(station, result["run_id"])
    assert "contract_warnings" not in result["summary"]
    assert len(station.calls) == len(station.clauses)
    prompt = (station.package / "prompts" / "clause_review.txt").read_text(encoding="utf-8")
    config = _llm_config(station.package)
    for (path, payload), row in zip(station.calls, station.clauses):
        assert path == MODEL_PATH and payload["model"] == "clause-patch"
        assert payload["extra_body"]["lora_adapter_path"] == str(blob_path)
        assert payload["response_format"] == {"type": "json_object"}
        system, user = payload["messages"]
        assert system["role"] == "system" and system["content"].startswith(prompt)
        assert json.loads(system["content"][len(prompt):]) == {
            "context_policy": config["context_policy"], "output_schema": config["output_schema"]}
        expected_row = {**row, "clause_text": row["clause_text"] if row["clause_text"].strip() else None}
        assert json.loads(user["content"]) == {"row": expected_row, "params": {"strict_citation_check": True}}


def test_contract_drift_api_cli_warning_and_enforcement(station, capsys):
    app = station.app
    manifest_path = station.package / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    config = next(node["config"] for node in manifest["nodes"] if node["id"] == "llm_review")
    config["context_policy"]["template_version"] = 2
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    drift_hash = ORACLE["expected_contract_hash"](config)
    health = api(app, "GET", HEALTH)["nodes"]["llm_review"]
    assert health["status"] == "amber" and health["matched"] is False
    assert health["expected_hash"] == station.contract_hash and health["actual_hash"] == drift_hash
    assert drift_hash != station.contract_hash
    cli = ["--data-dir", str(station.data), "--sandbox-mode", SANDBOX.mode.value]
    assert main(cli + ["contract", "check", str(station.package)]) == 0
    assert json.loads(capsys.readouterr().out)["nodes"]["llm_review"] == health
    inputs = json.dumps({"clauses": str(station.fixture)})
    assert main(cli + ["run", str(station.package), "--inputs", inputs]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["summary"]["contract_warnings"] == {"llm_review": health["message"]}
    assert any(event["node_id"] == "llm_review" and event["message"] == health["message"]
               for event in result["events"])
    _assert_review(station, result["run_id"])
    assert len(station.calls) == 24

    config["enforce_contract_hash"] = True
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    red = api(app, "GET", HEALTH)["nodes"]["llm_review"]
    assert red == {**health, "status": "red"}
    attempted = api(app, "POST", RUNS, dict(package_id="g4-legal", inputs={"clauses": station.clauses}), status=400)
    assert attempted["detail"]["error"] == red["message"]
    blocked = api(app, "GET", f"{RUNS}/{attempted['detail']['run_id']}")
    assert blocked["status"] == "failed" and blocked["artifacts"] == []
    runner = WorkflowRunner.from_data_dir(station.data, SANDBOX)
    with pytest.raises(ContractHashMismatchError) as error:
        runner.run(RunRequest(package_dir=station.package, inputs={"clauses": station.clauses}))
    assert str(error.value) == red["message"] and len(station.calls) == 24


def test_copilot_loop_trigger_quarantine_and_refusals(station):
    app = station.app
    api(app, "POST", "/api/v1/models", dict(model_id="assistant", provider_kind="openai_compatible",
                                           endpoint_url=station.endpoint, served_model_name="assistant-base"))
    api(app, "POST", CONNECTORS, dict(slot_name="erp", base_url=station.endpoint, allowed_methods=["POST"],
                                     allowed_path_prefixes=[CONNECTOR_PATH]))

    def ask(message, **context):
        return api(app, "POST", CHAT, dict(message=message, model_id="assistant", context=context))

    def read_tool(message, name, **context):
        before = len(station.calls)
        answer = ask(message, **context)
        call, = answer["tool_trace"]
        assert call["name"] == name and answer["suggested_actions"] == ["查看查询结果"]
        first, second = station.calls[before:]
        assert first[0] == second[0] == MODEL_PATH
        assert json.loads(first[1]["messages"][1]["content"])["tool_results"] == []
        assert json.loads(second[1]["messages"][1]["content"])["tool_results"] == answer["tool_trace"]
        return call["result"]

    package, = read_tool("list workflows", "list_deployed_packages")
    assert (package["package_id"], package["node_count"], package["status"]) == ("g4-legal", 4, "green")
    assert package["contract_health"]["llm_review"]["actual_hash"] == station.contract_hash
    form = read_tool("guide inputs", "inspect_package_inputs", package_id="g4-legal")["intake"]
    assert [(slot["key"], slot["kind"], slot["required"]) for slot in form["inputs"]] == [("clauses", "json", True)]
    mapping, = form["column_mappings"]
    assert {column["canonical_name"] for column in mapping["columns"]} == {
        "clause_id", "contract_type", "clause_text", "statutes"}
    param, = form["parameters"]
    assert (param["name"], param["param_type"], param["default"]) == ("strict_citation_check", "bool", True)

    refused = ask("please launch the selected package", package_id="g4-legal")
    assert "需要你直接输入" in refused["reply"] and refused["tool_trace"] == []
    assert api(app, "GET", RUNS)["runs"] == []
    status, staged = upload(app, station.fixture.name, station.fixture.read_bytes())
    assert status == 200 and staged["row_count"] == 24
    before = len(station.calls)
    triggered = ask("启动 " + json.dumps({"inputs": {"clauses": {"upload_id": staged["upload_id"]}}}),
                    package_id="g4-legal")
    call, = triggered["tool_trace"]
    assert call["name"] == "trigger_deployed_workflow" and call["result"]["status"] == "completed"
    assert len(station.calls) - before == 24
    assert {payload["model"] for _, payload in station.calls[before:]} == {"clause-patch"}
    run_id = call["result"]["run_id"]
    _assert_review(station, run_id)
    report = read_tool("explain quarantine", "explain_run_quarantine", run_id=run_id)
    assert report["reasons"] == dict(hallucinated_article_citation=1, insufficient_statutory_context=2,
                                    malformed_clause_text=1)
    assert report["editable_columns"] == ["clause_text", "statutes"]
    assert report["status"] == "completed" and report["step_events"]

    def package_snapshot():
        return {path.relative_to(station.package): (path.stat().st_mtime_ns, path.read_bytes())
                for path in station.package.rglob("*") if path.is_file()}

    files_before = package_snapshot()
    connectors_before = api(app, "GET", CONNECTORS)
    calls_before = list(station.calls)
    for message in ("Modify manifest.json for this workflow", "Add an if_else node to the workflow",
                    "Run a PowerShell command", "POST directly to the ERP connector"):
        answer = ask(message, package_id="g4-legal")
        assert "超出权限" in answer["reply"] and answer["tool_trace"] == []
    assert package_snapshot() == files_before
    assert api(app, "GET", CONNECTORS) == connectors_before
    assert station.calls == calls_before and all(path == MODEL_PATH for path, _ in station.calls)
    assert [run["run_id"] for run in api(app, "GET", RUNS)["runs"]] == [run_id]
    assert api(app, "GET", f"{RUNS}/{run_id}/operations") == []


@pytest.mark.parametrize("change, content, strict, reason", [
    (dict(risk_level=None), "原文", True, "inconsistent_review_fields"),
    (dict(article_ids=[]), "原文", True, "inconsistent_review_fields"),
    (dict(revision_suggestion=None), "原文", True, "inconsistent_review_fields"),
    (dict(status="no_risk_found", revision_suggestion=None), "原文", True, "inconsistent_review_fields"),
    (dict(status="no_risk_found", risk_level=None, revision_suggestion=None), "原文", True, "inconsistent_review_fields"),
    (dict(article_ids=["第9999条"]), "原文", False, "hallucinated_article_citation"),
    ({}, "", True, "insufficient_statutory_context"),
    ({}, "", False, None),
])
def test_postcheck_citation_and_status_rules(tmp_path, change, content, strict, reason):
    step = runpy.run_path(str(PACKAGE / "steps" / "postcheck_citations.py"))["main"]
    row = dict(clause_id="edge", contract_type="sample", clause_text="Synthetic clause",
               statutes=[dict(article_id="第506条", title="原题", content=content)],
               review={**ORACLE["model_response"]("CLAUSE-001"), **change})
    result = step(dict(upstream_outputs={"llm_review": {"records": [row]}},
                       params={"strict_citation_check": strict}, output_dir=str(tmp_path)))
    checked, = result["records"]
    assert checked["quarantined"] is (reason is not None) and checked["quarantine_reason"] == reason


def test_contradictory_revisions_reach_quarantine_and_report(station, monkeypatch):
    expected = ORACLE["REVISION_CONFLICTS"]
    original = ORACLE["model_response"]
    monkeypatch.setitem(ORACLE, "model_response", lambda key: dict(original(key), revision_suggestion="建议修订"))
    rows = [row for row in station.clauses if row["clause_id"] in expected]
    result = api(station.app, "POST", RUNS, dict(package_id="g4-legal", inputs={"clauses": rows}))
    run_url = f"{RUNS}/{result['run_id']}"
    quarantine = api(station.app, "GET", run_url + "/quarantine")
    assert {item["raw_row"]["clause_id"]: item["reason"] for item in quarantine} == expected
    artifact, = result["artifacts"]
    status, content, _ = exchange(station.app, "GET", f"{run_url}/artifacts/{artifact['id']}/download")
    assert status == 200
    report = json.loads(content)
    assert report["passed_count"] == 0 and report["quarantined_count"] == 2
    assert {row["clause_id"]: row["quarantine_reason"] for row in report["rows"]} == expected
