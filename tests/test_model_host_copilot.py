from __future__ import annotations

import copy
import json
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
from pydantic import ValidationError

from lilies.api import create_app
from lilies.cas import BlobIntegrityError, BlobNotFoundError, canonical_contract_hash
from lilies.cli import main
from lilies.copilot import COPILOT_CONTEXT_POLICY, COPILOT_OUTPUT_SCHEMA, COPILOT_TOOL_CONTRACTS, copilot_contract_hash
from lilies.manifest import WorkflowManifest
from lilies.model_host import (AdapterRegistration, ContractHashMismatchError, ModelOutputError, ModelRegistration,
                               ModelUnavailableError, evaluate_contract_health)
from lilies.runner import RunRequest, WorkflowRunner
from lilies.sandbox import SandboxConfig, SandboxMode
from test_workbench_api import exchange, upload


POLICY = {"id": "single_turn_json", "template_version": 1, "params": {}}
SCHEMA = {"type": "object", "required": ["label"], "properties": {"label": {"type": "integer"}},
          "additionalProperties": False}


@pytest.fixture
def upstream():
    calls = []
    reply = {"content": '{"label":7}'}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, self.headers.get("Authorization"), body))
            self.send_response(reply.get("status", 200))
            if reply.get("location"):
                self.send_header("Location", reply["location"])
            self.end_headers()
            self.wfile.write(json.dumps({"choices": [{"message": {"content": reply["content"]}}]}).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}", calls, reply
    finally:
        server.shutdown()
        thread.join()
        server.server_close()


def bind(runner, model, expected):
    runner.model_registry.register_model(model)
    blob = runner.blob_store.ingest_bytes(b"weights")
    adapter = AdapterRegistration(adapter_id="patch", slot_name="semantic", base_model_id=model.model_id,
                                  blob_sha256=blob.sha256, expected_contract_hash=expected)
    runner.model_registry.bind_adapter(adapter)
    return blob


def test_real_endpoint_cas_adapter_credentials_and_schema(tmp_path, upstream, monkeypatch):
    url, calls, reply = upstream
    runner = WorkflowRunner.from_data_dir(tmp_path)
    host = runner.model_host
    model = ModelRegistration(model_id="main", provider_kind="openai_compatible", endpoint_url=url,
                              served_model_name="shared", auth_secret_ref="env:TEST_MODEL_KEY")
    blob = bind(runner, model, "0" * 64)
    monkeypatch.setenv("TEST_MODEL_KEY", "first-token")
    assert host.complete_json("main", "instruction", "row", SCHEMA) == {"label": 7}
    assert calls[-1][2]["model"] == "shared" and "extra_body" not in calls[-1][2]
    monkeypatch.setenv("TEST_MODEL_KEY", "second-token")
    assert host.complete_json("semantic", "instruction", "row", SCHEMA) == {"label": 7}
    path, auth, body = calls[-1]
    assert path == "/v1/chat/completions" and auth == "Bearer second-token"
    assert body == dict(model="patch", temperature=0, messages=[dict(role="system", content="instruction"),
                        dict(role="user", content="row")], response_format={"type": "json_object"},
                        extra_body={"lora_adapter_path": str(blob.path)})
    for bad in [None, '{"label":true}', "[]", "{", '{"label":1,"label":2}', '{"label":NaN}']:
        reply["content"] = bad
        with pytest.raises(ModelOutputError):
            host.complete_json("semantic", "", "", SCHEMA)
    reply["content"] = '{"secret":"second-token"}'
    with pytest.raises(ValueError, match="credential") as error:
        host.complete_json("main", "", "", {})
    assert "second-token" not in str(error.value)
    reply.update(status=307, location=url + "/redirected")
    before = len(calls)
    with pytest.raises(ModelUnavailableError) as error:
        host.complete_json("main", "", "", {})
    assert len(calls) == before + 1 and "second-token" not in str(error.value)
    assert "second-token" not in str(runner.model_registry.list_models())
    blob.path.chmod(0o600)
    with pytest.raises(BlobIntegrityError):
        host.complete_json("semantic", "", "", {})
    with pytest.raises(BlobIntegrityError):
        runner.model_registry.bind_adapter(AdapterRegistration(adapter_id="other", slot_name="other",
            base_model_id="main", blob_sha256=blob.sha256, expected_contract_hash="0" * 64))


@pytest.mark.parametrize("changes", ["version", "params", "tools", "schema"])
def test_contract_drift(changes):
    policy, tools, schema = copy.deepcopy((COPILOT_CONTEXT_POLICY, COPILOT_TOOL_CONTRACTS, COPILOT_OUTPUT_SCHEMA))
    expected = copilot_contract_hash()
    assert evaluate_contract_health(policy, tools[::-1], schema, expected).status == "green"
    assert evaluate_contract_health(policy, tools, schema, None).matched is None
    if changes == "version":
        policy["template_version"] += 1
    elif changes == "params":
        policy["params"]["value"] = 4
    elif changes == "tools":
        tools[1]["parameters_schema"]["required"] = []
    else:
        schema["properties"]["reply"]["minLength"] = 2
    for enforce, status in [(False, "amber"), (True, "red")]:
        health = evaluate_contract_health(policy, tools, schema, expected, enforce=enforce)
        assert health.status == status and health.matched is False
        assert health.expected_hash == expected != health.actual_hash


def sample(root, *, rows=False):
    package = root / "sample.lilies"
    (package / "prompts").mkdir(parents=True)
    (package / "prompts" / "read").write_text("Read each value.", encoding="utf-8")
    form = dict(id="form", type="input_form", config=dict(inputs=[dict(key="items", kind="records")]))
    step = dict(id="read", type="llm_step", depends_on=["form"], config=dict(
        prompt_template="prompts/read", output_schema=SCHEMA, model_slot="semantic"))
    nodes = [form, step]
    if rows:
        step["config"].update(source_step="form", records_key="items", output_field="result")
        nodes.append(dict(id="gate", type="gate_step", depends_on=["read"], config=dict(
            source_step="read", editable_columns=["value"], conservation_rules=[dict(kind="row_count")])))
    doc = dict(package_id="sample", name="Sample", version="1", nodes=nodes)
    (package / "manifest.json").write_text(json.dumps(doc))
    return package, doc


def test_row_quarantine_drift_and_checkpoint_resume(tmp_path, monkeypatch):
    runner = WorkflowRunner.from_data_dir(tmp_path / "data", SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
    blob = bind(runner, ModelRegistration(model_id="main", served_model_name="base", provider_kind="mock"), "0" * 64)
    package, doc = sample(tmp_path, rows=True)
    doc["nodes"][0]["config"]["inputs"].insert(0, dict(key="other", kind="records"))
    (package / "steps").mkdir()
    (package / "steps/reverse.py").write_text(
        "def main(context):\n    return {'records': context['upstream_outputs']['read']['records'][::-1]}\n")
    doc["nodes"].insert(2, dict(id="reverse", type="python_step", depends_on=["read"],
                                config=dict(script="steps/reverse.py", output_keys=["records"])))
    doc["nodes"][-1]["depends_on"] = ["reverse"]
    doc["nodes"][-1]["config"]["source_step"] = "reverse"
    doc["model_slots"] = [dict(slot="semantic", sha256=blob.sha256, filename="patch.bin")]
    (package / "manifest.json").write_text(json.dumps(doc))
    calls = []

    def mock(system, user):
        assert "Read each value." in system
        value = json.loads(user)["row"]["value"]
        calls.append(value)
        return {"label": value}

    runner.model_host.mock_responses = mock
    complete = runner.db.complete_node

    def interrupted(*args):
        if args[1] == "gate":
            raise RuntimeError("worker stopped")
        return complete(*args)

    monkeypatch.setattr(runner.db, "complete_node", interrupted)
    req = RunRequest(package_dir=package, run_id="batch", inputs={"other": [{"value": 9}],
                                                                "items": [{"value": 5}, {"value": False}]})
    with pytest.raises(RuntimeError, match="worker stopped"):
        runner.run(req)
    assert runner.db.get_run("batch")["summary"]["contract_warnings"]["read"]
    checkpoint = runner.db.checkpoints("batch")["read"]
    assert checkpoint["output"]["records"][0] == {"value": 5, "result": {"label": 5}}
    assert checkpoint["output"]["records"][1]["quarantined"] is True
    lineage = runner.db.checkpoints("batch")["reverse"]["context"]
    assert lineage["source_table"] == "items" and lineage["source_indices"]["records"] == [1, 0]
    monkeypatch.setattr(runner.db, "complete_node", complete)
    result = runner.resume("batch")
    assert calls == [5, False] and result.quarantine_count == 1
    warning = result.summary["contract_warnings"]["read"]
    assert any(e["node_id"] == "read" and e["message"] == warning for e in result.events)
    assert runner.db.get_quarantine_rows("batch")[0]["source_row_index"] == 1
    row, = runner.db.get_quarantine_rows("batch")
    assert row["row_index"] == 0
    runner.db.review_row("batch", row["id"], {"value": 8})
    run_id, rerun = runner.prepare_rerun("batch")
    assert rerun().quarantine_count == 0
    assert runner.db.checkpoints(run_id)["form"]["output"]["inputs"] == {
        "other": [{"value": 9}], "items": [{"value": 5}, {"value": 8}]}
    doc["nodes"][1]["config"]["enforce_contract_hash"] = True
    (package / "manifest.json").write_text(json.dumps(doc))
    with pytest.raises(ContractHashMismatchError):
        runner.run(req.model_copy(update={"run_id": "blocked"}))
    assert runner.db.get_run("blocked")["status"] == "failed" and calls == [5, False, 5, 8]


def test_api_single_shot_health_and_cli(tmp_path, upstream, capsys):
    url, calls, _ = upstream
    root, data = tmp_path / "packages", tmp_path / "data"
    package, doc = sample(root)
    app = create_app(data, packages_dir=root)
    models = "/api/v1/models"
    assert exchange(app, "POST", models, dict(model_id="base", served_model_name="shared", provider_kind="vllm",
                                               endpoint_url=url))[0] == 200
    health_url = "/api/v1/contracts/health?package_id=sample"
    code, health, _ = exchange(app, "GET", health_url)
    assert code == 200 and health["copilot"]["actual_hash"] == copilot_contract_hash()
    assert health["nodes"]["read"]["status"] == "unpinned"
    runner = WorkflowRunner.from_data_dir(data)
    digest = runner.blob_store.ingest_bytes(b"adapter").sha256
    expected = health["nodes"]["read"]["actual_hash"]
    args = ["--data-dir", str(data)]
    assert main(args + ["model", "bind-adapter", "--adapter-id", "patch", "--base-model-id", "base",
                        "--slot-name", "semantic", "--blob-sha256", digest, "--expected-contract-hash", expected]) == 0
    assert main(args + ["contract", "check", str(package)]) == 0
    assert json.loads(capsys.readouterr().out.splitlines()[-1])["nodes"]["read"]["status"] == "green"
    assert exchange(app, "GET", health_url)[1]["nodes"]["read"]["matched"] is True
    code, result, _ = exchange(app, "POST", "/api/v1/runs", dict(package_id="sample", inputs={"items": []}))
    assert code == 200 and runner.db.checkpoints(result["run_id"])["read"]["output"] == {"label": 7}
    assert json.loads(calls[-1][2]["messages"][1]["content"]) == {"inputs": {"items": []}, "params": {}}
    doc["nodes"][1]["config"]["context_policy"] = dict(POLICY, template_version=2)
    (package / "manifest.json").write_text(json.dumps(doc))
    assert exchange(app, "GET", health_url)[1]["nodes"]["read"]["status"] == "amber"
    doc["nodes"][1]["config"]["enforce_contract_hash"] = True
    (package / "manifest.json").write_text(json.dumps(doc))
    assert exchange(app, "GET", health_url)[1]["nodes"]["read"]["status"] == "red"
    assert main(args + ["copilot", "ask", "填参引导", "--package-id", "sample", "--packages-dir", str(root)]) == 0
    assert json.loads(capsys.readouterr().out)["tool_trace"][0]["name"] == "inspect_package_inputs"


def test_copilot_four_tools_and_deployed_boundary(tmp_path):
    root = tmp_path / "deployed"
    package, doc = sample(root)
    doc["nodes"] = doc["nodes"][:1]
    (package / "manifest.json").write_text(json.dumps(doc))
    app = create_app(tmp_path / "data", packages_dir=root)

    def ask(message, **context):
        return exchange(app, "POST", "/api/v1/copilot/chat", dict(message=message, context=context))[:2]

    assert ask("list workflows")[1]["tool_trace"][0]["result"][0]["status"] == "lite"
    form = ask("填参引导", package_id="sample")[1]["tool_trace"][0]
    assert form["name"] == "inspect_package_inputs" and form["result"]["form"]["inputs"][0]["required"]
    _, file = upload(app, "data.json", b'[{"value":5}]')
    for value in ([{"value": 5}], {"upload_id": file["upload_id"]}):
        code, result = ask("启动 " + json.dumps({"inputs": {"items": value}}), package_id="sample")
        assert code == 200
        tool, = result["tool_trace"]
        assert tool["name"] == "trigger_deployed_workflow"
        report = ask("解释当前异常行", run_id=tool["result"]["run_id"])[1]["tool_trace"][0]["result"]
        assert report["status"] == "completed" and report["step_events"] and report["reasons"] == {}
    assert ask('run sample {"inputs":{"items":"/private/file"}}')[0] == 403
    assert ask('run missing {"inputs":{}}')[0] == 404
    assert ask('run sample {"package_dir":"/tmp","inputs":{}}')[0] == 400
    assert ask('run sample {"inputs":{"items":{"upload_id":"unknown"}}}')[0] == 400
    for msg in ["Edit the workflow nodes", "modify the prompt file", "write directly to an external database",
                "修改 Python 脚本", "调用外部 HTTP 接口"]:
        code, reply = ask(msg)
        assert code == 200 and "权限" in reply["reply"] and reply["tool_trace"] == []
    assert len(exchange(app, "GET", "/api/v1/runs")[1]["runs"]) == 2


def test_model_copilot_loop_limit_and_trigger_authority(tmp_path, upstream):
    url, calls, reply = upstream
    app = create_app(tmp_path, packages_dir=tmp_path / "catalog")
    model = dict(model_id="assistant", served_model_name="base", provider_kind="llama_cpp", endpoint_url=url)
    assert exchange(app, "POST", "/api/v1/models", model)[0] == 200
    chat = {"message": "list workflows", "model_id": "assistant"}

    def propose(name, arguments):
        reply["content"] = json.dumps(dict(reply="ok", suggested_actions=[], tool_call=dict(name=name, arguments=arguments)))
        return exchange(app, "POST", "/api/v1/copilot/chat", chat)[:2]

    code, result = propose("list_deployed_packages", {})
    assert code == 200 and len(result["tool_trace"]) == len(calls) == 3
    assert len(json.loads(calls[-1][2]["messages"][1]["content"])["tool_results"]) == 2
    assert propose("trigger_deployed_workflow", {"package_id": "x", "inputs": {}})[1]["tool_trace"] == []
    assert propose("execute_script", {})[0] == 400
    assert exchange(app, "GET", "/api/v1/runs")[1]["runs"] == []


def test_model_schema_invariants(tmp_path):
    for url in ["https://unlisted.example", "http://user@localhost:1", "http://localhost?x", "file:///tmp"]:
        with pytest.raises(ValidationError):
            ModelRegistration(model_id="id", served_model_name="x", provider_kind="openai_compatible", endpoint_url=url)
    with pytest.raises(ValidationError):
        ModelRegistration(model_id="id", served_model_name="x", provider_kind="mock", auth_secret_ref="raw-key")
    _, doc = sample(tmp_path, rows=True)
    doc["nodes"][1]["depends_on"] = []
    with pytest.raises(ValidationError, match="direct dependency"):
        WorkflowManifest.model_validate(doc)


def test_managed_vllm_layout_and_registry_entrypoints(tmp_path, upstream, monkeypatch):
    url, calls, _ = upstream
    data, layout = tmp_path / "data", tmp_path / "views"
    monkeypatch.setenv("LILIES_VLLM_ADAPTER_DIR", str(layout))
    monkeypatch.delenv("LILIES_VLLM_BASE_MODEL_PATH", raising=False)
    assert main(["--data-dir", str(data), "model", "register", "--model-id", "base", "--provider-kind", "vllm",
                 "--served-model-name", "shared", "--endpoint-url", url]) == 0
    runner = WorkflowRunner.from_data_dir(data)
    blob = runner.blob_store.ingest_bytes(b"adapter-weights")
    app = create_app(data)
    adapter = dict(adapter_id="one", slot_name="slot", base_model_id="base", blob_sha256=blob.sha256,
                   expected_contract_hash="0"*64, adapter_metadata={"adapter_config": {"r": 4, "peft_type": "LORA"}})
    assert exchange(app, "POST", "/api/v1/models/adapters", adapter)[0] == 200
    assert exchange(app, "GET", "/api/v1/models")[1]["adapters"][0]["adapter_metadata"] == adapter["adapter_metadata"]
    with ThreadPoolExecutor(2) as workers:
        calls_in_flight = [workers.submit(runner.model_host.complete_json, "slot", "", "", SCHEMA) for _ in range(2)]
        assert [request.result() for request in calls_in_flight] == [{"label": 7}, {"label": 7}]
    assert calls[-1][2]["model"] == "one"
    assert "extra_body" not in calls[-1][2] and "lora" not in calls[-1][2]
    assert (layout / "one/adapter_model.safetensors").samefile(blob.path)
    assert json.loads((layout / "one/adapter_config.json").read_text())["base_model_name_or_path"] == "shared"
    monkeypatch.setenv("LILIES_VLLM_BASE_MODEL_PATH", "/models/base")
    assert runner.model_host.complete_json("slot", "", "", SCHEMA) == {"label": 7}
    assert json.loads((layout / "one/adapter_config.json").read_text())["base_model_name_or_path"] == "/models/base"
    runner.blob_store.resolve(blob.sha256, verify=True)


def test_mock_map_and_local_schema_references(tmp_path):
    runner = WorkflowRunner.from_data_dir(tmp_path)
    runner.model_registry.register_model(ModelRegistration(model_id="base", provider_kind="mock", served_model_name="x"))
    runner.model_host.mock_responses = {"system": {"value": "default"}, "input": '{"value":"per-input"}'}
    schema = {"type": "object", "$defs": {"text": {"type": "string"}}, "properties": {"value": {"$ref": "#/$defs/text"}}}
    assert runner.model_host.complete_json("base", "system", "input", schema) == {"value": "per-input"}
    assert runner.model_host.complete_json("base", "system", "other", schema) == {"value": "default"}
    with pytest.raises(ValueError, match="schema"):
        runner.model_host.complete_json("base", "system", "other", {"$ref": "https://unlisted.invalid/shape"})


def test_llama_cpp_selects_preloaded_adapter_per_request(tmp_path, upstream):
    url, calls, _ = upstream
    runner = WorkflowRunner.from_data_dir(tmp_path)
    runner.model_registry.register_model(ModelRegistration(
        model_id="main", provider_kind="llama_cpp", endpoint_url=url, served_model_name="base"))
    digest = runner.blob_store.ingest_bytes(b"adapter").sha256
    for index, metadata in enumerate([None, {"lora_id": 6}]):
        slot = f"slot-{index}"
        registration = dict(adapter_id=f"patch-{index}", base_model_id="main", slot_name=slot, blob_sha256=digest,
                            expected_contract_hash="0" * 64)
        runner.model_registry.bind_adapter(AdapterRegistration(**registration, adapter_metadata=metadata))
        runner.model_host.complete_json(slot, "", "", SCHEMA)
        path, _, payload = calls[-1]
        assert path == "/v1/chat/completions" and payload["model"] == "base"
        assert payload["lora"] == [{"id": 6 if metadata else 0, "scale": 1.0}]
        assert "extra_body" not in payload
    for invalid in (True, -1, 0.5, "1"):
        with pytest.raises(ValidationError):
            AdapterRegistration(**registration, adapter_metadata={"lora_id": invalid})
    runner.model_host.complete_json("main", "", "", SCHEMA)
    assert "lora" not in calls[-1][2]


@pytest.mark.parametrize("entry", ["api", "cli"])
def test_mock_registration_survives_restart(tmp_path, monkeypatch, entry):
    package, _ = sample(tmp_path)
    data = tmp_path / "data"
    responses = {json.dumps({"inputs": {"items": []}, "params": {}}): {"label": 42}}
    if entry == "api":
        app = create_app(data)
        body = dict(model_id="semantic", served_model_name="base", provider_kind="mock", mock_responses=responses)
        assert exchange(app, "POST", "/api/v1/models", body)[0] == 200
        assert exchange(app, "GET", "/api/v1/models")[1]["models"][0]["mock_responses"] == responses
        assert exchange(app, "POST", "/api/v1/models", dict(body, mock_responses=[]))[0] == 400
    else:
        fixture = tmp_path / "responses.json"
        fixture.write_text(json.dumps(responses))
        monkeypatch.setenv("LILIES_MOCK_RESPONSES_FILE", str(fixture))
        assert main(["--data-dir", str(data), "model", "register", "--model-id", "semantic",
                     "--served-model-name", "base", "--provider-kind", "mock"]) == 0
        fixture.unlink()
        monkeypatch.delenv("LILIES_MOCK_RESPONSES_FILE")
    runner = WorkflowRunner.from_data_dir(data)
    result = runner.run(RunRequest(package_dir=package, inputs={"items": []}))
    assert runner.db.checkpoints(result.run_id)["read"]["output"] == {"label": 42}


@pytest.mark.parametrize("tool_schema", [False, True])
def test_local_reference_targets_affect_contract(tool_schema):
    def digest(schema):
        tools = [dict(name="read", description="", parameters_schema=schema)] if tool_schema else []
        return canonical_contract_hash(POLICY, tools, {} if tool_schema else schema)

    target = {"properties": {"value": {"type": "integer"}, "next": {"$ref": "#/components/schemas/Foo"}}}
    schema = {"properties": {"row": {"$ref": "#/components/schemas/Foo"}},
              "components": {"schemas": {"Foo": {"$ref": "#/private/1/a~1b~0%20c"}, "unused": {}}},
              "private": [None, {"a/b~ c": target}]}
    before = digest(schema)
    target["debug"] = {"private": True}
    schema["components"]["schemas"]["unused"]["type"] = "boolean"
    assert digest(schema) == before
    target["properties"]["value"]["type"] = "string"
    assert digest(schema) != before
    nested = {"$defs": {"child": dict(schema, **{"$id": "urn:child"})}}
    before = digest(nested)
    target["properties"]["value"]["type"] = "boolean"
    assert digest(nested) != before


def test_base_binding_cas_and_strict_unpinned_preflight(tmp_path, upstream):
    url, calls, _ = upstream
    package, doc = sample(tmp_path)
    runner = WorkflowRunner.from_data_dir(tmp_path / "data")
    blob = runner.blob_store.ingest_bytes(b"base")
    runner.model_registry.register_model(ModelRegistration(model_id="semantic", provider_kind="vllm", endpoint_url=url,
        served_model_name="base", base_blob_sha256=blob.sha256))
    doc["model_slots"] = [dict(slot="semantic", filename="base.bin", sha256=blob.sha256)]
    manifest = package / "manifest.json"
    doc["nodes"][1]["config"]["enforce_contract_hash"] = True
    manifest.write_text(json.dumps(doc))
    req = RunRequest(package_dir=package, inputs={"items": []})
    with pytest.raises(ContractHashMismatchError, match="No expected"):
        runner.run(req)
    doc["nodes"][1]["config"]["enforce_contract_hash"] = False
    doc["model_slots"][0]["sha256"] = "0" * 64
    manifest.write_text(json.dumps(doc))
    with pytest.raises(BlobNotFoundError):
        runner.run(req)
    doc["model_slots"][0]["sha256"] = runner.blob_store.ingest_bytes(b"other").sha256
    manifest.write_text(json.dumps(doc))
    with pytest.raises(ValueError, match="weight digest"):
        runner.run(req)
    assert calls == []
    doc["model_slots"][0]["sha256"] = blob.sha256
    manifest.write_text(json.dumps(doc))
    assert runner.run(req).status == "completed" and len(calls) == 1


def test_copilot_policy_revocation_and_model_contract(tmp_path, upstream):
    url, calls, reply = upstream
    data, root = tmp_path / "data", tmp_path / "catalog"
    sample(root)
    app = create_app(data, packages_dir=root)
    policy = "/api/v1/environments/copilot-policy"
    chat = "/api/v1/copilot/chat"
    model = dict(model_id="assistant", provider_kind="vllm", served_model_name="base", endpoint_url=url)
    assert exchange(app, "POST", "/api/v1/models", model)[0] == 200
    defaults = exchange(app, "GET", policy)[1]["copilot_allowed_tools"]
    assert set(defaults) == set(app.state.copilot.tools) and len(defaults) == 4
    allowed = ["list_deployed_packages"]
    for invalid in (["change_workflow"], [True], "list_deployed_packages", allowed * 2):
        assert exchange(app, "PUT", policy, {"copilot_allowed_tools": invalid})[0] == 400
    assert exchange(app, "GET", policy)[1]["copilot_allowed_tools"] == defaults
    assert exchange(app, "PUT", policy, {"copilot_allowed_tools": allowed})[0] == 200
    assert list(app.state.copilot.tools) == allowed
    app = create_app(data, packages_dir=root)
    assert list(app.state.copilot.tools) == allowed
    for command in ("启动", "trigger_deployed_workflow sample {}", "增加一个节点", "修改 manifest",
                    "把节点删除", "写库", "write to an external system"):
        code, result, _ = exchange(app, "POST", chat, {"message": command, "model_id": "assistant"})
        assert code == 200 and "权限" in result["reply"] and result["tool_trace"] == []
        assert result["contract_health"]["actual_hash"] == copilot_contract_hash(allowed) != copilot_contract_hash()
    assert calls == [] and exchange(app, "GET", "/api/v1/runs")[1]["runs"] == []
    reply["content"] = json.dumps(dict(reply="ok", suggested_actions=[]))
    assert exchange(app, "POST", chat, dict(message="list workflows", model_id="assistant"))[0] == 200
    prompt = calls[-1][2]["messages"][0]["content"]
    assert allowed[0] in prompt and all(name not in prompt for name in set(defaults) - set(allowed))
    reply["content"] = json.dumps(dict(reply="ok", suggested_actions=[], tool_call=dict(
        name="inspect_package_inputs", arguments={"package_id": "sample"})))
    assert exchange(app, "POST", chat, dict(message="list workflows", model_id="assistant"))[0] == 400
    assert exchange(app, "PUT", policy, {"copilot_allowed_tools": []})[0] == 200
    assert app.state.copilot.tools == {}
    health = exchange(app, "GET", "/api/v1/contracts/health?package_id=sample")[1]["copilot"]
    assert health["actual_hash"] == copilot_contract_hash([]) != copilot_contract_hash(allowed)


def test_row_schema_error_can_fail_the_step_and_transport_errors_always_do(tmp_path):
    runner = WorkflowRunner.from_data_dir(tmp_path / "data")
    runner.model_registry.register_model(ModelRegistration(model_id="semantic", provider_kind="mock", served_model_name="x"))
    package, doc = sample(tmp_path, rows=True)
    req = RunRequest(package_dir=package, inputs={"items": [{"value": 1}]})
    with pytest.raises(ModelUnavailableError):
        runner.run(req)
    doc["nodes"][1]["config"]["quarantine_on_error"] = False
    (package / "manifest.json").write_text(json.dumps(doc))
    runner.model_host.mock_responses = lambda system, user: "[]"
    with pytest.raises(ModelOutputError) as exc:
        runner.run(req)
    assert runner.db.get_run(exc.value.run_id)["status"] == "failed"
    assert "read" not in runner.db.checkpoints(exc.value.run_id)
