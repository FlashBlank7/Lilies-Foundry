import json
import os
import struct
import tarfile
from pathlib import Path

import pytest
import torch
from pydantic import ValidationError
from safetensors.torch import save, save_file

from foundry.cli import main
from foundry.compiler import (FoundryCompileError, _Binding, _binding_plan, check_llm_step_narrowness, compile_or_validate_package,
                              export_offline_bundle, import_offline_bundle)
from foundry.distill import (_PeftConfig, _verified_weights, diagnose_distill_bottlenecks, filter_candidates,
                             ingest_external_distill_archive)
from foundry.gguf_lora import convert_peft_to_gguf_lora
from lilies.cas import BlobNotFoundError, BlobStore
from lilies.manifest import load_package
from lilies.model_host import PROJECTION_BASE_NAME, ModelRegistration, load_adapter_weights, verify_gguf
from lilies.runner import WorkflowRunner
from test_model_host_copilot import minimal_gguf, sample


def test_physical_export(tmp_path):
    source, _ = sample(tmp_path)
    for name in ("prepare_upload.py", "mocks/config.json", "benchmarks/run.py", "tests/oracle.py",
                 "steps/helper.py", "steps/.dev", "steps/__pycache__/test_x.pyc", "steps/__pycache__/assert_x.py",
                 "steps/.private/test_x.py", "steps/helper.pyo"):
        path = source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("pass")
    bundle = tmp_path / "bundle"
    inventory = export_offline_bundle(source, tmp_path / "data", bundle)
    with tarfile.open(bundle / "blobs/sha256" / inventory["package_archive_sha256"]) as tar:
        names = {m.name.split("/", 1)[1] for m in tar if m.isfile()}
    assert names == set(inventory["package_files"])
    assert "steps/helper.py" in names and "manifest.json" in names
    assert all(n == "manifest.json" or n.startswith(("steps/", "prompts/")) for n in names)
    assert {n for n in names if n.startswith("steps/")} == {"steps/helper.py"}
    (source / "steps/assert_bad.py").touch()
    with pytest.raises(FoundryCompileError):
        export_offline_bundle(source, tmp_path / "data", tmp_path / "invalid")


def test_export_rejects_casefold_collision(tmp_path):
    package, _ = sample(tmp_path)
    for name in ("straße", "strasse"):
        (package / "prompts" / name).touch()
    with pytest.raises(FoundryCompileError, match="case-colliding"):
        compile_or_validate_package(package)
    with pytest.raises(FoundryCompileError, match="case-colliding"):
        export_offline_bundle(package, tmp_path / "data", tmp_path / "bundle")
    assert not (tmp_path / "bundle").exists()


@pytest.mark.parametrize("name", ["aux.txt", "trailing.", "trailing "])
def test_build_export_reject_nonportable_filename(tmp_path, name):
    package, _ = sample(tmp_path)
    # The extended Windows path preserves these names literally on disk.
    raw = Path("\\\\?\\" + str(package)) if os.name == "nt" else package
    reserved = raw / "prompts" / name
    reserved.touch()
    try:
        with pytest.raises(FoundryCompileError, match="unsafe package path"):
            compile_or_validate_package(package)
        with pytest.raises(FoundryCompileError, match="unsafe package path"):
            export_offline_bundle(package, tmp_path / "data", tmp_path / "bundle")
        assert not (tmp_path / "bundle").exists()
    finally:
        reserved.unlink()


def test_schema_analysis():
    props = {str(i): {"type": "boolean"} for i in range(5)}
    props["a/b"] = {"type": "array", "items": {"type": "object", "properties": {
        "inner": {"type": "object", "properties": {"n": {"type": ["integer", "null"]}}}}}}
    props["unresolved"] = {"anyOf": [{"$ref": "#/$defs/a"}]}
    props["bounded"] = {"type": "number", "const": 3}
    node = dict(id="decision", type="llm_step", config={"output_schema": {"type": "object", "properties": props}})
    result = check_llm_step_narrowness({"nodes": [node]})
    paths = [(w["json_pointer"], w["code"]) for w in result["schema_warnings"]]
    assert result["analysis_partial"] and paths == sorted(paths)
    assert paths == [("", "NARROW_OUTPUT_SCHEMA"), ("/properties/a~1b", "NARROW_OUTPUT_SCHEMA"),
                     ("/properties/a~1b/items/properties/inner", "NARROW_OUTPUT_SCHEMA"),
                     ("/properties/a~1b/items/properties/inner/properties/n", "MOVE_NUMERIC_CALC_TO_PYTHON_STEP")]

    node["config"]["output_schema"] = {"additionalProperties": {"type": "object", "properties": {
        "inner": {"type": "object"}}}}
    assert check_llm_step_narrowness({"nodes": [node]})["schema_warnings"] == [dict(
        node_id="decision", json_pointer="/additionalProperties/properties/inner", code="NARROW_OUTPUT_SCHEMA")]

    leaf = {"type": "object"}
    union = {"type": ["object", "array"], "maxItems": 2, "items": leaf, "prefixItems": [leaf],
             "properties": {"child": leaf}, "additionalProperties": leaf}
    node["config"]["output_schema"] = {"type": "object", "properties": {"union": union}}
    warnings = check_llm_step_narrowness({"nodes": [node]})["schema_warnings"]
    assert [w["json_pointer"] for w in warnings] == [
        "/properties/union/additionalProperties", "/properties/union/properties/child"]
    for leaf in ({"additionalProperties": False}, {"additionalProperties": {"type": "object"}}, {"required": ["a"]}):
        node["config"]["output_schema"] = {"properties": {"inner": {"additionalProperties": leaf}}}
        warnings = check_llm_step_narrowness({"nodes": [node]})["schema_warnings"]
        assert warnings[0]["json_pointer"] == "/properties/inner/additionalProperties"


def test_root_files_and_base_pin(tmp_path):
    package = tmp_path / "sample.lilies"
    package.mkdir()
    for name in ("steps", "prompts"):
        (package / name).write_text("private")
    form = dict(id="source", type="input_form", config={"inputs": [{"key": "rows", "kind": "json"}]})
    node = dict(id="label", type="llm_step", depends_on=["source"], config=dict(model_slot="base", prompt_template="",
                                                        output_schema={"type": "object"}))
    (package / "manifest.json").write_text(json.dumps(dict(package_id="sample", name="Sample", version="1",
                                                          nodes=[form, node])))
    store = tmp_path / "data"
    digest = BlobStore(store).ingest_bytes(b"base model").sha256
    build = compile_or_validate_package(package, update_model_slot=("base", digest))
    index = export_offline_bundle(package, store, tmp_path / "bundle")
    assert set(index["package_files"]) == {"manifest.json"} and index["adapter_registrations"] == []
    assert digest in index["blobs"]
    assert BlobStore(tmp_path / "bundle").resolve(digest).read_bytes() == b"base model"
    with pytest.raises(BlobNotFoundError):
        export_offline_bundle(package, tmp_path / "empty", tmp_path / "invalid")
    binding = dict(slot_name="base", blob_sha256="a"*64, expected_contract_hash=build["llm_contract_hashes"]["label"],
                   base_model_path="base")
    with pytest.raises(FoundryCompileError, match="model_slots"):
        export_offline_bundle(package, store, tmp_path / "invalid", [binding])
    assert not (tmp_path / "invalid").exists()

    bundle, data, packages = tmp_path / "bundle", tmp_path / "target", tmp_path / "packages"
    base = dict(model_id="base", provider_kind="mock", served_model_name="model", base_blob_sha256=digest)
    for config in (None, {**base, "model_id": "other"}, {**base, "base_blob_sha256": "a" * 64}):
        with pytest.raises(ValueError, match="matching base_blob_sha256"):
            import_offline_bundle(bundle, data, packages, config)
        assert not data.exists() and not packages.exists()
    base["mock_responses"] = {"row": {"answer": True}}
    assert import_offline_bundle(bundle, data, packages, base) == index
    assert import_offline_bundle(bundle, data, packages, base) == index
    with pytest.raises(ValueError, match="different base model already installed"):
        import_offline_bundle(bundle, data, packages, {**base, "mock_responses": {"row": {"answer": 1}}})
    assert import_offline_bundle(bundle, data, packages) == index
    runner = WorkflowRunner.from_data_dir(data)
    assert runner.contract_health(load_package(packages / package.name))["label"]["bound"]

    manifest_path = package / "manifest.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["nodes"][1]["config"]["model_slot"] = manifest["model_slots"][0]["slot"] = "choice"
    manifest_path.write_text(json.dumps(manifest))
    with pytest.raises(FoundryCompileError, match="missing adapter registrations for pinned slots: choice"):
        export_offline_bundle(package, store, tmp_path / "invalid")


@pytest.mark.parametrize("bound,bounded", [(0, True), (2.0, True), (False, False), (1.5, False), (-1, False)])
def test_schema_array_bound(bound, bounded):
    schema = {"type": "array", "maxItems": bound, "items": {"type": "object"}}
    node = dict(id="label", type="llm_step", config={"output_schema": schema})
    assert check_llm_step_narrowness({"nodes": [node]})["schema_warnings"] == (
        [] if bounded else [dict(node_id="label", json_pointer="", code="NARROW_OUTPUT_SCHEMA")])


@pytest.mark.parametrize("literal", [{}, {"const": [{}]}, {"enum": [[], [{}]]}])
@pytest.mark.parametrize("array_type", [{}, {"type": "array"}])
@pytest.mark.parametrize("array_constraints", [{"minItems": 1, "items": {"type": "object"}}, {"minItems": 1},
                                              {"minItems": 1, "items": {}}, {"uniqueItems": True}])
def test_schema_literal_object_arrays(literal, array_type, array_constraints):
    schema = dict(array_constraints, **array_type, **literal)
    node = dict(id="label", type="llm_step", config={"output_schema": schema})
    assert check_llm_step_narrowness({"nodes": [node]})["schema_warnings"] == (
        [] if literal else [dict(node_id="label", json_pointer="", code="NARROW_OUTPUT_SCHEMA")])


@pytest.mark.parametrize("schema,partial,pointer", [
    ({"type": "string", "items": {"type": "object"}}, False, None),
    ({"type": "string", "items": {"type": "number"}}, False, None),
    ({"type": ["object", "null"], "prefixItems": [{"type": "number"}]}, True, None),
    ({"type": "array", "maxItems": 1, "properties": {"n": {"type": "number"}},
      "additionalProperties": {"type": "integer"}}, True, None),
    ({"contains": {"type": "integer"}, "unevaluatedProperties": False, "items": False}, True, None),
    ({"prefixItems": [True, {"type": "number"}]}, True, "/prefixItems/1"),
    ({"extension": {"type": "number"}, "$defs": {"type": {"type": "number"}}}, True, None),
    ({"additionalProperties": False}, False, None), ({"additionalProperties": True}, True, None),
    ({"additionalProperties": {"type": "number"}}, True, "/additionalProperties"),
    ({"additionalProperties": {"enum": [{"type": "number"}], "const": {"type": "integer"},
                               "default": {"additionalProperties": True}}}, True, None),
])
def test_schema_subschemas(schema, partial, pointer):
    node = dict(id="label", type="llm_step", config={"output_schema": schema})
    result = check_llm_step_narrowness({"nodes": [node]})
    assert result["analysis_partial"] is partial
    assert result["schema_warnings"] == ([] if pointer is None else [
        dict(node_id="label", json_pointer=pointer, code="MOVE_NUMERIC_CALC_TO_PYTHON_STEP")])


@pytest.mark.parametrize("base_path,peft_path", [("base-A", ...), ("registered", ...), ("base-B", ...),
    ("/models/base", ...), ("base-B", "/models/base"), ("/models/base", "base-B"), ("base-B", "wrong"),
    ("wrong", "base-B"), ("base-B", ""), ("base-B", None), ("base-B", "  ")])
def test_import_checks_binding_paths(tmp_path, monkeypatch, base_path, peft_path):
    package, _ = sample(tmp_path)
    source = tmp_path / "source"
    weights = {"model.q_proj.lora_" + side + ".weight": torch.ones(1, 1) for side in "AB"}
    digest = BlobStore(source).ingest_bytes(save(weights)).sha256
    build = compile_or_validate_package(package, update_model_slot=("semantic", digest))
    config = dict(peft_type="LORA", target_modules=["q_proj"], r=1, lora_alpha=1)
    if peft_path is not ...:
        config["base_model_name_or_path"] = peft_path
    binding = dict(slot_name="semantic", blob_sha256=digest, expected_contract_hash=build["llm_contract_hashes"]["read"],
                   base_model_id="registered", base_model_path=base_path, adapter_metadata={"adapter_config": config, "flag": True})
    bundle = tmp_path / "bundle"
    export_offline_bundle(package, source, bundle, [binding])
    data, packages = tmp_path / "data", tmp_path / "packages"
    runner = WorkflowRunner.from_data_dir(data)
    monkeypatch.setenv("LILIES_VLLM_ADAPTER_DIR", str(tmp_path / "layout"))
    monkeypatch.setenv("LILIES_VLLM_BASE_MODEL_PATH", "/models/base")
    runner.model_registry.register_model(ModelRegistration(model_id="registered", provider_kind="vllm",
                                                          endpoint_url="http://localhost", served_model_name="base-B"))
    if base_path in ("base-B", "/models/base") and peft_path in (..., "/models/base", "base-B"):
        import_offline_bundle(bundle, data, packages)
        installed = runner.model_registry.resolve("semantic")
        assert installed.model.model_id == "registered"
        with runner.db.connect() as conn:
            conn.execute("UPDATE registered_adapters SET adapter_metadata_json=? WHERE slot_name='semantic'",
                         (json.dumps(dict(installed.adapter.adapter_metadata, flag=1)),))
        with pytest.raises(ValueError, match="different adapter already installed"):
            import_offline_bundle(bundle, data, packages)
        return
    error = "base_model_name_or_path" if peft_path in ("", None, "  ") else "base model paths differ"
    with pytest.raises(ValueError, match=error):
        import_offline_bundle(bundle, data, packages)
    assert not packages.exists() and not runner.model_registry.list_models()["adapters"]
    assert not runner.blob_store.list_blobs()


def test_external_base_disambiguated_by_peft_name(tmp_path, monkeypatch):
    runner = WorkflowRunner.from_data_dir(tmp_path)
    monkeypatch.setenv("LILIES_VLLM_ADAPTER_DIR", str(tmp_path))
    monkeypatch.setenv("LILIES_VLLM_BASE_MODEL_PATH", "/models/base")
    for name in ("one", "two"):
        runner.model_registry.register_model(ModelRegistration(model_id=name, provider_kind="vllm",
            served_model_name=name, endpoint_url="http://localhost"))
    binding = _Binding(slot_name="slot", blob_sha256="1"*64, expected_contract_hash="0"*64,
        base_model_path="/models/base", adapter_metadata={"adapter_config": {"base_model_name_or_path": "two"}})
    with runner.db.connect() as conn:
        assert _binding_plan(conn, None, [binding], None)[3]["slot"].model_id == "two"


def test_binding_plan_only_adds_gguf(tmp_path):
    runner = WorkflowRunner.from_data_dir(tmp_path)
    registry = runner.model_registry
    registry.register_model(ModelRegistration(model_id="base", provider_kind="mock", served_model_name="shared"))
    binding = _Binding(slot_name="slot", base_model_path="shared", expected_contract_hash="0"*64,
                       blob_sha256=runner.blob_store.ingest_bytes(b"primary").sha256, adapter_metadata={"flag": True})
    old = registry.bind_adapter(binding.registration("base"))
    dual = binding.model_copy(update={"adapter_metadata": {"flag": True, "gguf_sha256": "1"*64}})
    with runner.db.connect() as conn:
        def updates(incoming):
            return _binding_plan(conn, None, [incoming], None)[2]

        assert updates(binding) == []
        assert updates(dual) == [(dual.registration("base"), old)]
        for fields in ({}, {"extra": 0, "flag": True}, {"flag": 1}):
            with pytest.raises(ValueError, match="different adapter"):
                updates(dual.model_copy(update={"adapter_metadata": dict(fields, gguf_sha256="1"*64)}))
        conn.execute("UPDATE registered_adapters SET adapter_metadata_json=?",
                     (json.dumps(dual.registration("base").adapter_metadata),))
        assert updates(dual) == []
        for changes in ({"flag": True}, dict(dual.adapter_metadata, extra=1), dict(dual.adapter_metadata, gguf_sha256="2"*64)):
            with pytest.raises(ValueError, match="different adapter"):
                updates(dual.model_copy(update={"adapter_metadata": changes}))


@pytest.mark.parametrize("training_path", ["/training/base.safetensors", PROJECTION_BASE_NAME])
def test_local_binding_uses_registered_base_digest(tmp_path, training_path):
    model = ModelRegistration(model_id="installed", provider_kind="local_safetensors", served_model_name="alias",
                              base_blob_sha256="1"*64)
    config = {"base_model_name_or_path": training_path, "base_blob_sha256": model.base_blob_sha256}
    binding = _Binding(slot_name="slot", base_model_path=config["base_model_name_or_path"], blob_sha256="2"*64,
                       expected_contract_hash="0"*64, adapter_metadata={"adapter_config": config})
    runner = WorkflowRunner.from_data_dir(tmp_path)
    with runner.db.connect() as conn:
        runner.model_registry.insert_model(conn, model)
        other = model.model_copy(update={"model_id": "other", "base_blob_sha256": "4"*64})
        runner.model_registry.insert_model(conn, other)
        with pytest.raises(ValueError, match="base digests differ"):
            _binding_plan(conn, None, [binding.model_copy(update={"base_model_id": other.model_id})], None)
        for base_id in (None, model.model_id):
            selected = binding.model_copy(update={"base_model_id": base_id})
            assert _binding_plan(conn, None, [selected], None)[3] == {"slot": model}
        wrong = {"adapter_config": dict(config, base_blob_sha256="3"*64)}
        with pytest.raises(ValueError, match="base digests differ"):
            _binding_plan(conn, model, [binding.model_copy(update={"adapter_metadata": wrong})], None)


def test_canonical_metrics_forbid_top_level_evaluation(tmp_path):
    package, _ = sample(tmp_path)
    contract = compile_or_validate_package(package)["llm_contract_hashes"]["read"]
    result = tmp_path / "result"
    result.mkdir()
    evaluation = dict(count=0, rows=[], exact_rate=0, grounded_rate=0, json_object_rate=0, schema_rate=0,
                      valid_json_rate=0)
    metrics = dict(expected_contract_hash=contract, teacher_model="qwen", accepted_count=0, rejected_count=0,
                   pair_count=0, unexpected=evaluation)
    (result / "distill_metrics.json").write_text(json.dumps(metrics))
    with pytest.raises(ValidationError) as error:
        ingest_external_distill_archive(package, result, tmp_path / "assert.py", tmp_path / "data", tmp_path / "out")
    assert [(e["loc"], e["type"]) for e in error.value.errors()] == [(("unexpected",), "extra_forbidden")]
    assert not (tmp_path / "data").exists()


def test_sft_import_with_empty_dpo_log(tmp_path):
    package, _ = sample(tmp_path)
    result = tmp_path / "result"
    adapter = result / "sft_adapter"
    adapter.mkdir(parents=True)
    row, chosen = {"i": 7}, {"label": 7}
    metrics = dict(expected_contract_hash=compile_or_validate_package(package)["llm_contract_hashes"]["read"],
                   teacher_model="human_verified", accepted_count=1, rejected_count=0, pair_count=0)
    candidate = dict(input_row=row, candidate_output=chosen, teacher_provider="human_verified", teacher_model="human_verified")
    config = dict(peft_type="LORA", r=1, lora_alpha=1, target_modules=["q_proj"], base_model_name_or_path="base")
    for name, value in (("distill_metrics.json", metrics), ("candidates.jsonl", candidate),
                        ("sft_train.jsonl", dict(input_row=row, chosen=chosen)), ("sft_adapter/adapter_config.json", config)):
        (result / name).write_text(json.dumps(value))
    (result / "dpo_train.jsonl").touch()
    save_file({"model.q_proj.lora_" + side + ".weight": torch.ones(1, 1) for side in "AB"},
              str(adapter / "adapter_model.safetensors"))
    check = tmp_path / "check.py"
    check.write_text("def assert_candidate(row, output):\n    return row['i'] == output['label'], ''\n")
    args = package, result, check, tmp_path / "data", tmp_path / "receipt"
    with pytest.raises(ValueError, match="no eligible examples"):
        ingest_external_distill_archive(*args, adapter_choice="dpo")
    receipt = ingest_external_distill_archive(*args, adapter_choice="sft")
    assert (receipt["accepted_count"], receipt["rejected_count"], receipt["pair_count"]) == (1, 0, 0)

    (result / "candidates.jsonl").write_text(json.dumps(dict(candidate, assistant_text=None)))
    assert ingest_external_distill_archive(*args[:-1], tmp_path / "nullable", adapter_choice="sft")["accepted_count"] == 1

    (result / "dpo_train.jsonl").rename(result / "preference_pairs.jsonl")
    assert ingest_external_distill_archive(*args[:-1], tmp_path / "legacy", adapter_choice="sft")["pair_count"] == 0


@pytest.mark.parametrize("outputs,action", [
    (["not JSON", "rule:x"], "NARROW_LLM_SCHEMA"),
    (["rule:x", "old", "old", "old"], "SPLIT_DETERMINISTIC_TO_PYTHON_STEP"),
    (["semantic:mismatch", "semantic:other"], "AUGMENT_CONTRASTIVE_DPO_OR_UPGRADE_BASE"),
    (["old citation reason", "semantic:other"], None),
    (["pass"], None),
])
def test_stage_attribution(outputs, action):
    records = [dict(input_row={"i": i}, candidate_output=v if v == "not JSON" else {"v": v},
                    teacher_provider="human_verified", teacher_model="human_verified") for i, v in enumerate(outputs)]
    result = filter_candidates(records, {"type": "object"}, assertion=lambda row, obj: (obj["v"] == "pass", obj["v"]))
    diagnosis = diagnose_distill_bottlenecks(result)
    assert diagnosis["recommended_action"] == action and diagnosis["seen"] == len(records)
    assert diagnosis["failed"] == sum(diagnosis[k + "_failed"] for k in ("format", "semantic", "rule", "unclassified"))
    if not diagnosis["failed"]:
        assert set(diagnosis["failure_shares"].values()) == {None}
    assert diagnose_distill_bottlenecks(result, {"seen": 10, "passed": 9}, 0.9)["recommended_action"] == "READY_FOR_DELIVERY"


@pytest.mark.parametrize("arch,selector", [("llama", ["q_proj"]), ("qwen2", "all-linear"), ("qwen3", "[qv]_proj"),
                                          ("qwen2", ["self_attn.q_proj"])])
def test_external_converter(tmp_path, monkeypatch, arch, selector):
    (tmp_path / "adapter_config.json").write_text(json.dumps(dict(peft_type="LORA", target_modules=selector)))
    (tmp_path / "config.json").write_text(json.dumps(dict(model_type=arch)))
    output = tmp_path / "out.gguf"
    monkeypatch.delenv("LILIES_LLAMA_CPP_CONVERTER", raising=False)
    with pytest.raises(ValueError, match="LILIES_LLAMA_CPP_CONVERTER.*" + arch):
        convert_peft_to_gguf_lora(tmp_path, tmp_path, output)
    converter = tmp_path / "convert.py"
    converter.write_text("import sys, pathlib\n"
                         "assert sys.argv[1:4] == ['--base', sys.argv[-1], '--outtype']\n"
                         "assert sys.argv[4:6] == ['f16', '--outfile']\n"
                         f"pathlib.Path(sys.argv[6]).write_bytes({minimal_gguf()!r})")
    monkeypatch.setenv("LILIES_LLAMA_CPP_CONVERTER", str(converter))
    assert len(convert_peft_to_gguf_lora(tmp_path, tmp_path, output)) == 64
    assert output.read_bytes() == minimal_gguf()
    converter.write_text(f"import sys, pathlib\npathlib.Path(sys.argv[6]).write_bytes({minimal_gguf()[:8]!r})")
    with pytest.raises(ValueError, match="truncated GGUF"):
        convert_peft_to_gguf_lora(tmp_path, tmp_path, output)
    assert output.read_bytes() == minimal_gguf()


@pytest.mark.parametrize("data", [minimal_gguf()[:8], struct.pack("<4sIQQ", b"GGUF", 3, 0, 0),
                                 minimal_gguf().replace(struct.pack("<IQQ4s", 8, 1, 4, b"test"), struct.pack("<IQIQ", 9, 1, 8, 0)),
                                 minimal_gguf()[:-1], minimal_gguf().replace(b".lora_b", b".lora_a"),
                                 minimal_gguf(offsets=(0, 0)), minimal_gguf(offsets=(0, 64)),
                                 minimal_gguf(offsets=(32, 0)), minimal_gguf(offsets=(32, 64)),
                                 minimal_gguf(alignment=0), minimal_gguf(alignment=24), minimal_gguf("general.alignment")],
                         ids=["eight-byte-header", "zero-tensors", "nested-array", "short-payload", "duplicate-side", "overlap",
                              "gap", "out-of-order", "leading-gap", "zero-alignment", "non-power-of-two", "wrong-type"])
def test_invalid_gguf(tmp_path, data):
    path = tmp_path / "invalid.gguf"
    path.write_bytes(data)
    with pytest.raises(ValueError, match="GGUF"):
        verify_gguf(path)


def test_removed_gguf_ingest_option(capsys):
    with pytest.raises(TypeError, match="gguf_path"):
        ingest_external_distill_archive(".", ".", ".", ".", ".", gguf_path="other.gguf")
    assert main(["ingest-hf-distill-result", ".", ".", "--assertion-script", ".", "--data-dir", ".",
                 "--output-dir", ".", "--gguf-path", "other.gguf"]) == 1
    assert "unrecognized arguments: --gguf-path" in json.loads(capsys.readouterr().out)["message"]


def test_gguf_identifier_boundaries(tmp_path):
    path = tmp_path / "adapter.gguf"
    for alignment in (1, 2, 4, 64):
        path.write_bytes(minimal_gguf("k"*65535, "x"*56, alignment=alignment))
        verify_gguf(path)
    for key in ("general TAGS", "General.tags", "a..b", "k"*65536):
        path.write_bytes(minimal_gguf(key))
        with pytest.raises(ValueError, match="metadata key"):
            verify_gguf(path)
    for prefix in ("x"*57, "nul\0", "two words", "é", "\x7f"):
        path.write_bytes(minimal_gguf(tensor_prefix=prefix))
        with pytest.raises(ValueError, match="GGUF LoRA tensor"):
            verify_gguf(path)


def test_gguf_pair_ranks_must_match(tmp_path):
    path = tmp_path / "adapter.gguf"
    original = struct.pack("<IQQIQ", 2, 1, 1, 1, 32)
    wider = struct.pack("<IQQIQ", 2, 2, 1, 1, 32)
    path.write_bytes(minimal_gguf().replace(original, wider) + bytes(2))
    with pytest.raises(ValueError, match="GGUF LoRA pair ranks differ"):
        verify_gguf(path)


def test_peft_bias_and_auto_mapping(tmp_path):
    mapping = {"base_model_class": "Qwen2ForCausalLM", "parent_library": "transformers"}
    cfg = dict(peft_type="LORA", base_model_name_or_path="shared", r=1, lora_alpha=1,
               target_modules=["q_proj"], auto_mapping=mapping)
    parsed = _PeftConfig.model_validate(cfg)
    assert parsed.bias == "none" and parsed.auto_mapping == mapping
    assert _PeftConfig.model_validate(dict(cfg, auto_mapping=None)).auto_mapping is None
    with pytest.raises(ValidationError, match="auto_mapping"):
        _PeftConfig.model_validate(dict(cfg, auto_mapping=[]))
    for bias in ("all", "lora_only", "invalid", None):
        config = dict(cfg, bias=bias)
        if bias in ("all", "lora_only"):
            assert _PeftConfig.model_validate(config).bias == bias
        else:
            with pytest.raises(ValidationError, match="bias"):
                _PeftConfig.model_validate(config)
        with pytest.raises(ValueError, match="bias"):
            _verified_weights(tmp_path / "adapter_model.safetensors", config)
        (tmp_path / "adapter_config.json").write_text(json.dumps(config))
        with pytest.raises(ValueError, match="bias"):
            convert_peft_to_gguf_lora(tmp_path, tmp_path, tmp_path / "out.gguf")


def test_peft_layer_selectors(tmp_path, monkeypatch):
    cfg = dict(peft_type="LORA", r=1, lora_alpha=1, target_modules=["q_proj"], base_model_name_or_path="base")
    (tmp_path / "config.json").write_text('{"model_type":"qwen2"}')
    monkeypatch.delenv("LILIES_LLAMA_CPP_CONVERTER", raising=False)
    for key, scalar, invalid in (("layers_to_transform", 0, True), ("layers_pattern", "layers", 1),
                                 ("exclude_modules", "skip", False)):
        for value in (scalar, [scalar], [], None):
            config = dict(cfg, **{key: value})
            assert _PeftConfig.model_validate(config).model_dump()[key] == value
            if key != "layers_pattern" and value is not None:
                (tmp_path / "adapter_config.json").write_text(json.dumps(config))
                with pytest.raises(ValueError, match="LILIES_LLAMA_CPP_CONVERTER"):
                    convert_peft_to_gguf_lora(tmp_path, tmp_path, tmp_path / "out.gguf")
        with pytest.raises(ValidationError):
            _PeftConfig.model_validate(dict(cfg, **{key: invalid}))


def test_peft_string_module_selectors(tmp_path):
    path = tmp_path / "adapter_model.safetensors"
    weights = {"base_model.model.self_attn.q_proj.lora_" + side + ".weight": torch.ones(1, 1) for side in "AB"}
    save_file(weights, str(path))
    config = dict(peft_type="LORA", r=1, lora_alpha=1, base_model_name_or_path="base")
    for selector in ("all-linear", "[qv]_proj", r"self_attn\.[qv]_proj", ["self_attn.q_proj"], ["base_model.model.self_attn.q_proj"]):
        cfg = _PeftConfig.model_validate(dict(config, target_modules=selector))
        assert load_adapter_weights(path, cfg.model_dump()).keys() == weights.keys()
    for selector in ("proj", "[vk]_proj", "[", ["attn.q_proj"], ["self_attn.q_proj", "self_attn.v_proj"]):
        with pytest.raises(ValueError):
            load_adapter_weights(path, dict(config, target_modules=selector))
    with pytest.raises(ValidationError):
        _PeftConfig.model_validate(dict(config, target_modules=""))
    for key in ("rank_pattern", "alpha_pattern"):
        for value in ({}, None):
            cfg = _PeftConfig.model_validate(dict(config, target_modules=["q_proj"], **{key: value}))
            assert load_adapter_weights(path, cfg.model_dump()).keys() == weights.keys()
        for value in ({"q_proj": 1}, []):
            invalid = dict(config, target_modules=["q_proj"], **{key: value})
            with pytest.raises(ValidationError, match=key):
                _PeftConfig.model_validate(invalid)
            with pytest.raises(ValueError, match=key):
                load_adapter_weights(path, invalid)
    weights.pop(next(iter(weights)))
    save_file(weights, str(path))
    with pytest.raises(ValueError, match="incomplete"):
        load_adapter_weights(path, dict(config, target_modules="all-linear"))


def test_explicit_head_dim_and_bfloat16(tmp_path):
    cfg = dict(peft_type="LORA", r=2, lora_alpha=8, target_modules=["o_proj"], base_model_name_or_path="shared", use_bdlora=None)
    assert _PeftConfig.model_validate(cfg).use_bdlora is None
    output = tmp_path / "out.gguf"
    for value in ({}, {"rank": 2}, False):
        with pytest.raises(ValidationError, match="use_bdlora"):
            _PeftConfig.model_validate(dict(cfg, use_bdlora=value))
        (tmp_path / "adapter_config.json").write_text(json.dumps(dict(cfg, use_bdlora=value)))
        with pytest.raises(ValueError, match="use_bdlora"):
            convert_peft_to_gguf_lora(tmp_path, tmp_path, output)
    (tmp_path / "adapter_config.json").write_text(json.dumps(cfg))
    base = dict(model_type="qwen3", architectures=["Qwen3ForCausalLM"], num_hidden_layers=1, hidden_size=8,
                num_attention_heads=4, num_key_value_heads=2, head_dim=4)
    (tmp_path / "config.json").write_text(json.dumps(base))
    prefix = "model.layers.0.self_attn.o_proj.lora_"
    weights = {prefix + "A.weight": torch.ones(2, 16, dtype=torch.bfloat16),
               prefix + "B.weight": torch.ones(8, 2, dtype=torch.bfloat16)}
    save_file(weights, str(tmp_path / "adapter_model.safetensors"))
    convert_peft_to_gguf_lora(tmp_path, tmp_path, output)
    assert b"qwen3" in output.read_bytes() and output.read_bytes().endswith(struct.pack("<16f", *[1.] * 16))
    original = output.read_bytes()
    (tmp_path / "config.json").write_text(json.dumps(dict(base, num_hidden_layers=2)))
    with pytest.raises(ValueError, match="incomplete dense LoRA"):
        convert_peft_to_gguf_lora(tmp_path, tmp_path, output)
    assert output.read_bytes() == original
    base["head_dim"] = 2
    (tmp_path / "config.json").write_text(json.dumps(base))
    with pytest.raises(ValueError, match="shape"):
        convert_peft_to_gguf_lora(tmp_path, tmp_path, output)

@pytest.mark.parametrize("name,kind", [("bundle/../outside", tarfile.REGTYPE),
                                      ("bundle/package/prompts/aux.txt", tarfile.REGTYPE),
                                      ("bundle/package/prompts/trailing. ", tarfile.REGTYPE),
                                      ("bundle/package/prompts/control\x01", tarfile.REGTYPE),
                                      ("bundle/package/linked", tarfile.SYMTYPE)])
def test_delivery_file_rejects_unsafe_entries(tmp_path, name, kind):
    archive = tmp_path / "delivery.lilies.tar"
    with tarfile.open(archive, "w") as writer:
        member = tarfile.TarInfo(name)
        member.type = kind
        writer.addfile(member)
    with pytest.raises(ValueError, match="unsafe"):
        import_offline_bundle(archive, tmp_path / "data", tmp_path / "packages")
    assert list(tmp_path.iterdir()) == [archive]
