from __future__ import annotations

import json
import math
import os
import stat
import subprocess
import tarfile
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from openpyxl import Workbook
from safetensors.torch import load_file

from foundry.cli import main
from foundry.compiler import compile_or_validate_package, export_offline_bundle, import_offline_bundle
from foundry.distill import (ForbiddenDistillationSourceError, filter_candidates, load_training_jsonl, select_step,
                             synthesize_candidates, train_lora_adapter, validate_teacher_provenance)
from lilies.cas import BlobStore, canonical_contract_hash
from lilies.db import Database
from lilies.model_host import AdapterRegistration, LiliesModelHost, ModelRegistration, ModelRegistry
from lilies.manifest import ResumeIntegrityError, compute_package_digest
from lilies.runner import RunRequest, WorkflowRunner
from lilies.sandbox import SandboxConfig, SandboxMode


def write(path, value):
    path.write_text(json.dumps(value), encoding="utf-8")
    return path


def invoke(capsys, *args, success=True):
    assert main([str(arg) for arg in args]) == (0 if success else 1)
    return json.loads(capsys.readouterr().out)


@pytest.fixture
def package(tmp_path):
    root = tmp_path / "demo.lilies"
    (root / "prompts").mkdir(parents=True)
    (root / "prompts/check.txt").write_text("Return the computed value.", encoding="utf-8")
    write(root / "manifest.json", dict(package_id="demo", version="1", name="demo", nodes=[
        dict(id="input", type="input_form", config=dict(parameters=[
            dict(name="threshold", param_type="int", default=3)])),
        dict(id="predict", type="llm_step", depends_on=["input"], config=dict(
            prompt_template="prompts/check.txt", model_slot="choice", source_step="input",
            output_schema=dict(type="object", required=["value"], additionalProperties=False,
                               properties={"value": {"type": "integer"}})))],
        model_slots=[dict(slot="choice", sha256="0" * 64, filename="adapter_model.safetensors")]))
    return root


@pytest.fixture
def records():
    # Algorithmic test oracle. Both sides of a preference pair are computed locally.
    return [dict(input_row={"n": n}, candidate_output={"value": value},
                 teacher_provider="qwen", teacher_model="qwen3-test")
            for n in range(4) for value in (str(n), n + 1, n)]


@pytest.fixture
def check(tmp_path):
    script = tmp_path / "check.py"
    script.write_text("def assert_candidate(row, result):\n    return result['value'] == row['n'], 'identity'\n")
    return script


BAD = ["openai", "gpt-4o", "o1", "o3-mini", "o4", "chatgpt", "claude-3-5-sonnet", "anthropic",
       "qwen-gpt", "deepseek-claude", "unknown", "", " ", None]


@pytest.mark.parametrize("bad", BAD)
@pytest.mark.parametrize("field", ["teacher_provider", "teacher_model"])
def test_source_at_configuration_disk_and_filter_boundaries(tmp_path, records, capsys, bad, field):
    record = {**records[0], field: bad}
    path = tmp_path / "records.jsonl"
    path.write_text("\n".join(map(json.dumps, [records[-1], record])))
    with pytest.raises(ForbiddenDistillationSourceError):
        load_training_jsonl(path)
    with pytest.raises(ForbiddenDistillationSourceError):
        filter_candidates([record], {})
    with pytest.raises(ForbiddenDistillationSourceError):
        synthesize_candidates(tmp_path, [], record["teacher_provider"], record["teacher_model"], "")
    argv = ["distill", tmp_path, "--candidates", path, "--data-dir", tmp_path, "--output-dir", tmp_path]
    # Valid CLI flags cannot launder a disallowed record.
    assert invoke(capsys, *argv, "--teacher-provider", "qwen", "--teacher-model", "qwen3",
                  success=False)["error"] == "ForbiddenDistillationSourceError"
    path.unlink()
    for key in ("teacher_provider", "teacher_model"):
        if record[key] is not None:
            argv.extend(["--" + key.replace("_", "-"), record[key]])
    assert invoke(capsys, *argv, success=False)["error"] == "ForbiddenDistillationSourceError"


@pytest.mark.parametrize("source", [("DeepSeek", "DeepSeek-AI/DeepSeek-R1"), ("deepseek", "deepseek-chat"),
                                    ("deepseek", "deepseek-reasoner"), ("QWEN", "Qwen/Qwen2.5-7B"),
                                    ("qwen", "Qwen3"), ("human_verified", "human_verified")])
def test_allowed_sources(source):
    validate_teacher_provenance(*source)


def test_missing_provenance_and_ambiguous_json(tmp_path):
    path = tmp_path / "missing.jsonl"
    path.write_text('{"input_row": {}, "candidate_output": {}}')
    with pytest.raises(ForbiddenDistillationSourceError):
        load_training_jsonl(path)
    path.write_text('{"teacher_model":"gpt","teacher_model":"qwen","teacher_provider":"qwen"}')
    with pytest.raises(ValueError, match="duplicate"):
        load_training_jsonl(path)
    with pytest.raises(ForbiddenDistillationSourceError):
        validate_teacher_provenance("human_verified", "qwen3")


def test_every_http_response_checks_actual_model(package):
    state = {}
    calls = []

    class Teacher(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, request))
            actual = next(state["models"])
            reply = dict(choices=[dict(message=dict(content=json.dumps({"value": len(calls)})))])
            if actual is not None:
                reply["model"] = actual
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(reply).encode())

    with ThreadingHTTPServer(("127.0.0.1", 0), Teacher) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            url = f"http://127.0.0.1:{server.server_port}/v1"
            for bad in BAD:
                state["models"] = iter(["Qwen3-8B", bad])
                with pytest.raises(ForbiddenDistillationSourceError):
                    synthesize_candidates(package, [{}, {}], "qwen", "qwen3", url)
            state["models"] = iter(["Qwen3-8B"])
            sample, = synthesize_candidates(package, [{"n": 3}], "qwen", "qwen3", url)
            assert sample["teacher_model"] == "Qwen3-8B"
            assert sample["candidate_output"] == {"value": len(calls)}
            path, request = calls[-1]
            assert path == "/v1/chat/completions" and request["model"] == "qwen3"
            assert request["messages"][0]["content"].startswith("Return the computed value.")
            assert json.loads(request["messages"][1]["content"]) == {"row": {"n": 3}, "params": {"threshold": 3}}
        finally:
            server.shutdown()
            worker.join()


def test_schema_assertion_partition_and_pair_identity(package, records, check):
    records.append({**records[0], "input_row": {"n": -1}})
    result = filter_candidates(records, select_step(package).output_schema, check)
    assert len(result["accepted_sft"]) == 4
    assert len(result["rejected_audit"]) == 9
    assert len(result["preference_pairs"]) == 8
    for pair in result["preference_pairs"]:
        n = json.loads(pair["prompt"])["n"]
        assert pair["chosen"] == {"value": n}
        if pair["reject_reason"] == "identity":
            assert pair["rejected"] == {"value": n + 1}
        else:
            assert pair["reject_reason"] == "schema: type"
            assert pair["rejected"] == {"value": str(n)}
    with pytest.raises(ValueError, match="must return"):
        filter_candidates(records[-2:-1], {}, assertion=lambda *args: ("no", "malformed"))


@pytest.mark.parametrize("objective", ["sft", "dpo", "orpo"])
def test_real_training(objective, tmp_path, package, records, check):
    config = select_step(package).model_dump()
    args = dict(objective=objective, rank=3, dimension=24, seed=17, steps=12, assertion_script=check)
    out = tmp_path / objective
    receipt = train_lora_adapter(records, config, out, tmp_path, **args)
    assert receipt == json.loads((out / "distill_receipt.json").read_bytes())
    assert receipt["teacher_models"] == ["qwen3-test"]
    assert (receipt["accepted_count"], receipt["rejected_count"], receipt["pair_count"]) == (4, 8, 8)
    assert receipt["final_loss"] < receipt["initial_loss"]
    if objective == "dpo":
        assert receipt["initial_loss"] == pytest.approx(math.log(2))
    assert receipt["expected_contract_hash"] == canonical_contract_hash(config["context_policy"], [], config["output_schema"])
    cfg = json.loads((out / "adapter_config.json").read_bytes())
    assert cfg == dict(peft_type="LORA", r=3, lora_alpha=6, target_modules=["q_proj", "v_proj"],
                       base_model_name_or_path="lilies-hash-projection", base_blob_sha256=receipt["base_blob_sha256"])
    blob = BlobStore(tmp_path).resolve(receipt["adapter_blob_sha256"])
    assert blob.read_bytes() == (out / "adapter_model.safetensors").read_bytes()
    assert not blob.stat().st_mode & stat.S_IWRITE
    weights = load_file(str(blob))
    assert len(weights) == 4
    for proj in ("q_proj", "v_proj"):
        prefix = "base_model.model." + proj
        assert weights[prefix + ".lora_A.weight"].shape == (3, 24)
        learned = weights[prefix + ".lora_B.weight"]
        assert learned.shape == (24, 3) and learned.count_nonzero() > 0
    assert train_lora_adapter(records, config, tmp_path / "repeat", tmp_path, **args) == receipt


def test_build_samples_and_validated_edits(tmp_path, package, capsys):
    csv = tmp_path / "sample.csv"
    csv.write_text('"renamed, field",other\n1,2\n')
    assert invoke(capsys, "build", package, "--sample", csv)["sample_headers"] == [
        {"headers": ["renamed, field", "other"]}]
    book = Workbook()
    book.active.append(["header"])
    path = tmp_path / "sample.xlsx"
    book.save(path)
    before = (package / "manifest.json").read_bytes()
    assert compile_or_validate_package(package, path)["sample_headers"] == [{"sheet": "Sheet", "headers": ["header"]}]
    with pytest.raises(ValueError, match="unknown model slot"):
        compile_or_validate_package(package, update_model_slot=("other", "a" * 64))
    assert (package / "manifest.json").read_bytes() == before
    env = os.environ.copy()
    env.pop("PYTHONPATH", None)
    process = subprocess.run([sys.executable, "-m", "foundry.cli", "build", str(package)],
                             env=env, capture_output=True, check=True)
    assert json.loads(process.stdout)["package_id"] == "demo"
    write(package / "manifest.json", {**json.loads(before), "model_slots": []})
    bundle = tmp_path / "unpinned"
    index = export_offline_bundle(package, tmp_path / "source", bundle)
    assert import_offline_bundle(bundle, tmp_path / "data", tmp_path / "packages") == index


def test_all_commands_bundle_install_retry_and_tamper(tmp_path, package, records, check, capsys):
    source = tmp_path / "source"
    out = tmp_path / "training"
    candidates = tmp_path / "records.jsonl"
    candidates.write_text("\n".join(map(json.dumps, records)))
    receipt = invoke(capsys, "distill", package, "--candidates", candidates, "--objective", "dpo",
                     "--data-dir", source, "--output-dir", out, "--assertion-script", check, "--steps", 4)
    digest = receipt["adapter_blob_sha256"]
    build = invoke(capsys, "build", package, "--update-model-slot", "choice", digest)
    config = json.loads((out / "adapter_config.json").read_bytes())
    binding = dict(slot_name="choice", blob_sha256=digest, expected_contract_hash=receipt["expected_contract_hash"],
                   base_model_path=config["base_model_name_or_path"], adapter_metadata={"adapter_config": config})
    with pytest.raises(ValueError, match="missing adapter registrations.*choice"):
        export_offline_bundle(package, source, tmp_path / "missing-binding")
    bundle = tmp_path / "delivery"
    index = invoke(capsys, "bundle", package, "--data-dir", source, "--bundle-dir", bundle,
                   "--adapter-registrations", write(tmp_path / "bindings.json", [binding]))
    assert index["manifest_sha256"] == build["manifest_sha256"]
    assert set(index["blobs"]) == {digest, receipt["base_blob_sha256"], index["package_archive_sha256"]} and index["adapter_registrations"] == [binding]
    archive = index["package_archive_sha256"]
    frozen = bundle / "blobs" / "sha256" / archive
    with tarfile.open(frozen) as tar:
        assert tar.extractfile(package.name + "/manifest.json").read() == (package / "manifest.json").read_bytes()
        assert all(member.uid == member.gid == member.mtime == 0 for member in tar)
    copy_index = export_offline_bundle(package, source, tmp_path / "repeat-bundle", [binding])
    assert copy_index == index
    data, packages = tmp_path / "data", tmp_path / "packages"
    index_file = bundle / "bundle_manifest.json"
    write(index_file, {key: value for key, value in index.items() if key != "adapter_registrations"})
    with pytest.raises(ValueError, match="missing adapter registrations.*choice"):
        import_offline_bundle(bundle, data, packages)
    write(index_file, index)
    with pytest.raises(ValueError, match="registered base"):
        import_offline_bundle(bundle, data, packages)
    assert not data.exists() and not packages.exists()
    bad_config = {**config, "r": config["r"] + 1}
    invalid = {**binding, "adapter_metadata": {"adapter_config": bad_config}}
    invalid_bundle = tmp_path / "bad-rank"
    export_offline_bundle(package, source, invalid_bundle, [invalid])

    base = dict(model_id="base", provider_kind="mock", served_model_name=config["base_model_name_or_path"])
    with pytest.raises(ValueError, match="base model paths differ"):
        import_offline_bundle(bundle, data, packages, {**base, "served_model_name": "unrelated"})
    with pytest.raises(ValueError, match="rank"):
        import_offline_bundle(invalid_bundle, data, packages, base)
    assert not data.exists() and not packages.exists()
    cmd = ["import-bundle", bundle, "--packages-dir", packages, "--data-dir", data,
           "--base-model-config", write(tmp_path / "base.json", base)]
    for _ in range(2):
        assert invoke(capsys, *cmd) == index
    assert not ((packages / package.name / "manifest.json").stat().st_mode & stat.S_IWRITE)
    assert BlobStore(data).resolve(archive).read_bytes() == frozen.read_bytes()
    installed = compile_or_validate_package(packages / package.name)
    assert installed == build
    store = BlobStore(data)
    registry = ModelRegistry(Database(data / "lilies.db"), store)
    resolved = registry.resolve("choice")
    assert resolved.model.model_id == "base"
    assert resolved.expected_hash == installed["llm_contract_hashes"]["predict"]
    assert resolved.adapter.adapter_metadata["adapter_config"] == config
    assert resolved.blob_path == store.resolve(digest)
    assert import_offline_bundle(bundle, data, packages) == index
    for relative in ("blobs/sha256/" + archive, "blobs/sha256/" + digest, f"package/{package.name}/prompts/check.txt",
                     f"package/{package.name}/manifest.json"):
        path = bundle / relative
        original = path.read_bytes()
        mode = path.stat().st_mode
        path.chmod(stat.S_IREAD | stat.S_IWRITE)
        path.write_bytes(original + b" ")
        with pytest.raises(ValueError):
            import_offline_bundle(bundle, tmp_path / "new-data", tmp_path / "new-pkgs", base)
        assert not (tmp_path / "new-data").exists()
        assert not (tmp_path / "new-pkgs").exists()
        path.write_bytes(original)
        path.chmod(mode)
    with pytest.raises(ValueError, match="digest"):
        export_offline_bundle(package, source, tmp_path / "bad", [{**binding, "blob_sha256": "f" * 64}])
    with pytest.raises(ValueError, match="contract"):
        export_offline_bundle(package, source, tmp_path / "bad", [{**binding, "expected_contract_hash": "f" * 64}])


@pytest.mark.parametrize("relative", ["steps/helper.py", "prompts/check.txt"])
def test_resume_verifies_entire_package(tmp_path, package, relative):
    doc = json.loads((package / "manifest.json").read_bytes())
    doc["nodes"] = doc["nodes"][:1]
    write(package / "manifest.json", doc)
    (package / "steps").mkdir()
    file = package / relative
    file.write_text("original")
    runner = WorkflowRunner.from_data_dir(tmp_path / "data", SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
    run_id, _ = runner.prepare_run(RunRequest(package_dir=package, inputs={}))
    assert runner.db.get_run(run_id)["manifest_sha256"] == compute_package_digest(package)
    runner.db.update_run(run_id, "interrupted")
    file.write_text("changed")
    with pytest.raises(ResumeIntegrityError, match="package content changed"):
        runner.resume(run_id)
    assert runner.db.get_run(run_id)["status"] == "failed"


def test_version_install_activation_and_historical_recovery(tmp_path, capsys):
    from lilies.api import create_app
    from lilies.cli import main as appliance_cli
    from lilies.model_host import probe_model_environment
    from test_workbench_api import bind_http_batch, exchange, http_batch

    source, doc = http_batch(tmp_path / "source")
    data, packages = tmp_path / "data", tmp_path / "packages"
    bundle = tmp_path / "first"
    first = export_offline_bundle(source, tmp_path, bundle)
    assert import_offline_bundle(bundle, data, packages) == first
    original = packages / source.name
    original_digest = compute_package_digest(original)
    app = create_app(data, SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV), packages_dir=packages)
    api = "/api/v1"
    state = tmp_path / "remote.json"
    binding = bind_http_batch(app, state, interrupt=True)
    code, error, _ = exchange(app, "POST", api + "/runs", dict(package_id="alpha-batch", inputs={}))
    assert code == 500
    run = api + "/runs/" + error["detail"]["run_id"]
    assert exchange(app, "GET", run)[1]["status"] == "interrupted"

    doc.update(version="1.1.0", name="Updated")
    doc["nodes"].append(dict(id="extra", type="input_form", config={}))
    pin = BlobStore(tmp_path).ingest_bytes(b"fixture")
    doc["model_slots"] = [dict(slot="extra", filename="extra.bin", sha256=pin.sha256)]
    write(source / "manifest.json", doc)
    upgrade = tmp_path / "second.tar"
    second = export_offline_bundle(source, tmp_path, upgrade)
    install = ["import-bundle", upgrade, "--data-dir", data, "--packages-dir", packages]
    def catalog():
        code, body, _ = exchange(app, "GET", api + "/packages")
        assert code == 200 and not body["errors"]
        return body

    assert invoke(capsys, *install, "--no-activate") == second
    assert [p["version"] for p in catalog()["packages"]] == ["1.0.0"]
    assert invoke(capsys, *install) == invoke(capsys, *install) == second
    active, = catalog()["packages"]
    path = packages / ".versions/alpha-batch/1.1.0" / source.name
    assert active["version"] == "1.1.0" and Path(active["package_dir"]) == path
    code, guide, _ = exchange(app, "POST", api + "/copilot/chat", dict(message="填参引导",
                             context=dict(package_id="alpha-batch")))
    assert code == 200 and set(guide["tool_trace"][0]["result"]) == {"form", "extra"}
    assert compute_package_digest(original) == original_digest
    assert exchange(app, "GET", api + "/environments/connectors")[1]["connectors"] == [binding]
    cli = ["--data-dir", str(data)]
    probe = ["model", "probe", "--packages-dir", str(packages)]
    assert appliance_cli(cli + probe) == 0
    report = json.loads(capsys.readouterr().out)
    assert report == exchange(app, "GET", api + "/models/probe")[1] == probe_model_environment(data, packages_dir=packages)
    assert report["packages"]["alpha-batch"]["required_slots"] == ["extra"]

    state_doc = json.loads(state.read_bytes())
    state_doc["responses"] = {}
    state.write_text(json.dumps(state_doc))
    assert exchange(app, "POST", run + "/resume")[0] == 200
    history = exchange(app, "GET", run + "?compact=true")[1]
    assert history["package"]["version"] == "1.0.0" and Path(history["package"]["package_dir"]) == original
    assert [n["id"] for n in history["package"]["nodes"]] == ["form", "read", "apply", "gate", "send"]
    row, = exchange(app, "GET", run + "/quarantine")[1]
    assert exchange(app, "PATCH", run + "/quarantine/" + str(row["id"]), dict(updates={"value": 7}))[0] == 200
    code, child, _ = exchange(app, "POST", run + "/quarantine/rerun", {})
    assert code == 200 and child["summary"]["passed_count"] == 2
    child_info = exchange(app, "GET", api + "/runs/" + child["run_id"])[1]
    assert child_info["package_version"] == "1.0.0" and child_info["package_dir"] == str(original)
    assert json.loads(state.read_bytes())["counts"] == {"GET /items": 1, "GET /check": 1, "POST /write": 2}

    (source / "steps/apply.py").write_text("# changed\n")
    changed = tmp_path / "changed"
    export_offline_bundle(source, tmp_path, changed)
    with pytest.raises(ValueError, match="different package"):
        import_offline_bundle(changed, data, packages)
    assert catalog()["packages"] == [active]
    options = ["--packages-dir", str(packages)]
    assert appliance_cli(cli + ["package", "activate", "alpha-batch", "1.0.0", *options]) == 0
    selected = json.loads(capsys.readouterr().out)["installed_versions"]
    assert appliance_cli(cli + ["package", "versions", "alpha-batch", *options]) == 0
    assert json.loads(capsys.readouterr().out)["installed_versions"] == selected == catalog()["installed_versions"]
    assert {(v["version"], v["active"]) for v in selected} == {("1.0.0", True), ("1.1.0", False)}
    assert [p["package_dir"] for p in catalog()["packages"]] == [str(original)]
    assert probe_model_environment(data, packages_dir=packages)["packages"]["alpha-batch"]["required_slots"] == []


def test_runtime_and_teacher_use_same_explicit_draft(tmp_path, records):
    schema = {"$schema": "http://json-schema.org/draft-03/schema#", "disallow": "object",
              "type": "object", "required": ["value"],
              "properties": {"value": {"$schema": "http://json-schema.org/draft-03/schema#", "disallow": "integer"}}}
    db = Database(tmp_path / "db")
    db.init_schema()
    registry = ModelRegistry(db, BlobStore(tmp_path))
    registry.register_model(ModelRegistration(model_id="test", provider_kind="mock", served_model_name="test"))
    host = LiliesModelHost(registry, {"prompt": {"value": 0}})
    assert host.complete_json("test", "", "prompt", schema) == {"value": 0}
    assert len(filter_candidates(records, schema)["accepted_sft"]) == len(records)


def test_failed_binding_rolls_back_files_schema_and_registry(tmp_path, package, records, check, monkeypatch):
    source = tmp_path / "source"
    receipt = train_lora_adapter(records, select_step(package).model_dump(), tmp_path / "train", source,
                                 rank=2, dimension=12, steps=6, assertion_script=check)
    adapter = receipt["adapter_blob_sha256"]
    compile_or_validate_package(package, update_model_slot=("choice", adapter))
    config = json.loads((tmp_path / "train/adapter_config.json").read_bytes())
    binding = dict(slot_name="choice", blob_sha256=adapter, expected_contract_hash=receipt["expected_contract_hash"],
                   base_model_path=config["base_model_name_or_path"], adapter_metadata={"adapter_config": config})
    bundle = tmp_path / "bundle"
    export_offline_bundle(package, source, bundle, [binding])
    data, packages = tmp_path / "data", tmp_path / "packages"
    existing = BlobStore(data)
    prior = existing.ingest_bytes(b"prior")
    db = Database(data / "lilies.db")
    db.init_schema()
    registry = ModelRegistry(db, existing)
    registry.register_model(ModelRegistration(model_id="prior", provider_kind="mock", served_model_name="prior"))
    registry.bind_adapter(AdapterRegistration(adapter_id="old", slot_name="old", base_model_id="prior",
                          blob_sha256=prior.sha256, expected_contract_hash="0" * 64))
    def dump():
        with db.connect(read_only=True) as conn:
            return list(conn.iterdump())
    before = dump()
    prior_registry = registry.list_models()
    base = dict(model_id="base", provider_kind="local_safetensors", served_model_name="base",
                base_blob_sha256=receipt["base_blob_sha256"])
    with pytest.raises(ValueError, match="base digests differ"):
        import_offline_bundle(bundle, data, packages, {**base, "base_blob_sha256": prior.sha256})
    with monkeypatch.context() as patch:
        def fault(*args):
            raise RuntimeError("injected database write failure")
        patch.setattr(ModelRegistry, "insert_adapter", fault)
        with pytest.raises(RuntimeError, match="injected"):
            import_offline_bundle(bundle, data, packages, base)
    assert dump() == before and list(packages.iterdir()) == []
    assert [blob.sha256 for blob in existing.list_blobs()] == [prior.sha256]
    with monkeypatch.context() as patch:
        def fail_rename(staged, destination):
            assert destination == packages / package.name and not destination.exists()
            assert registry.resolve("choice").blob_path == existing.resolve(adapter)
            raise OSError("injected publish failure")
        patch.setattr(Path, "rename", fail_rename)
        with pytest.raises(OSError, match="injected publish failure"):
            import_offline_bundle(bundle, data, packages, base)
    assert registry.list_models() == prior_registry and list(packages.iterdir()) == []
    import_offline_bundle(bundle, data, packages, base)
    assert registry.resolve("old").model.model_id == "prior"
    assert registry.resolve("choice").model.provider_kind == "local_safetensors"


def test_train_against_explicit_base_file(tmp_path, package, records, check):
    cfg = select_step(package).model_dump()
    options = dict(rank=2, dimension=12, steps=8, assertion_script=check)
    first = train_lora_adapter(records, cfg, tmp_path / "first", tmp_path, **options)
    path = BlobStore(tmp_path).resolve(first["base_blob_sha256"])
    second = train_lora_adapter(records, cfg, tmp_path / "second", tmp_path,
                                base_model_name_or_path=str(path), **options)
    assert second["base_blob_sha256"] == first["base_blob_sha256"]
    assert second["adapter_blob_sha256"] == first["adapter_blob_sha256"]
    with pytest.raises(ValueError, match="dimension"):
        train_lora_adapter(records, cfg, tmp_path / "invalid", tmp_path, base_model_name_or_path=str(path),
                           **{**options, "dimension": 13})


def test_lite_profile_does_not_load_neural_dependencies():
    probe = """
import sys
class LiteProfile:
    def find_spec(self, fullname, *args):
        if fullname.split('.')[0] in ('torch', 'safetensors'):
            raise AssertionError('eager neural dependency: ' + fullname)
sys.meta_path.insert(0, LiteProfile())
from lilies.runner import WorkflowRunner
from lilies.model_host import ModelRegistration
ModelRegistration(model_id='lite', provider_kind='mock', served_model_name='lite')
"""
    subprocess.run([sys.executable, "-c", probe], check=True, env={
        **os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[1] / "src")})


def test_local_forward_learns_conditional_copy_on_new_values(tmp_path, package):
    schema = {"type": "object", "required": ["tag", "value"], "properties": {
        "tag": {"enum": ["a", "b"]}, "value": {"type": "integer"}}}
    config = dict(select_step(package).model_dump(), output_schema=schema)
    def sample(mode, n):
        return dict(input_row={"mode": mode, "value": n},
                    candidate_output={"tag": "a" if mode == "left" else "b", "value": n},
                    teacher_model="qwen3-test", teacher_provider="qwen")
    rows = [sample(mode, n) for mode in ("left", "right") for n in range(10)]
    receipt = train_lora_adapter(rows, config, tmp_path / "train", tmp_path, steps=40)
    db = Database(tmp_path / "lilies.db")
    db.init_schema()
    registry = ModelRegistry(db, BlobStore(tmp_path))
    registry.register_model(ModelRegistration(model_id="base", provider_kind="local_safetensors",
                            served_model_name="projection", base_blob_sha256=receipt["base_blob_sha256"]))
    cfg = json.loads((tmp_path / "train/adapter_config.json").read_bytes())
    registry.bind_adapter(AdapterRegistration(adapter_id="adapted", slot_name="bound", base_model_id="base",
                          blob_sha256=receipt["adapter_blob_sha256"], expected_contract_hash=receipt["expected_contract_hash"],
                          adapter_metadata={"adapter_config": cfg}))
    host = LiliesModelHost(registry)
    unseen = [sample(mode, n) for mode in ("left", "right") for n in range(20, 25)]
    def correct(slot):
        return sum(host.complete_json(slot, "", json.dumps({"row": x["input_row"]}), schema) == x["candidate_output"]
                   for x in unseen)
    assert correct("base") < correct("bound") == len(unseen)
