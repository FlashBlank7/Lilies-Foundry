"""Verify the offline transfer with a real trained adapter and loopback model servers."""
import copy
import hashlib
import io
import json
import os
import shutil
import struct
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from foundry.compiler import export_offline_bundle, import_offline_bundle
from foundry.distill import ingest_external_distill_archive
from lilies.api import create_app
from lilies.cas import BlobStore
from lilies.model_host import AdapterRegistration, ModelRegistration, ModelUnavailableError, probe_model_environment
from lilies.runner import WorkflowRunner
from lilies.sandbox import SandboxConfig, SandboxMode
from test_e2e_m5_foundry_g4_legal import (
    BASE_CONFIG, BLIND_FIXTURES, TRAINING_ASSERTION, PACKAGE, RESULT_ARCHIVE, _cli, archive_replay, assert_replay_result,
)
from test_model_host_copilot import upstream
from test_workbench_api import exchange


@pytest.fixture(scope="module")
def trained(tmp_path_factory):
    root = tmp_path_factory.mktemp("dual")
    package = root / PACKAGE.name
    shutil.copytree(PACKAGE, package)
    assert hashlib.sha256(RESULT_ARCHIVE.read_bytes()).hexdigest() == "9f891cc3d5bc0a7fe3944763d9fb2310af3c8118ca7bd286cc9600e062c07c5a"
    exported = _cli("foundry.cli", "export-hf-distill-bundle", package, "--step", "llm_review",
                    "--train-rows", BLIND_FIXTURES / "clauses_train.jsonl", "--eval-rows",
                    BLIND_FIXTURES / "clauses_blind_eval.jsonl", "--assertion-script", TRAINING_ASSERTION,
                    "--out", root / "bundle.json")
    receipt = _cli("foundry.cli", "ingest-hf-distill-result", package, RESULT_ARCHIVE, "--base-model-dir",
                   BASE_CONFIG, "--step", "llm_review", "--adapter-choice", "dpo", "--update-slot", "clause_reviewer",
                   "--assertion-script", TRAINING_ASSERTION, "--data-dir", root / "data", "--output-dir", root / "receipt")
    index = _cli("foundry.cli", "bundle", package, "--data-dir", root / "data", "--bundle-dir", root / "delivery.lilies.tar",
                 "--adapter-registrations", root / "receipt/adapter_registrations.json")
    assert exported["expected_contract_hash"] == receipt["expected_contract_hash"]
    with tarfile.open(root / "delivery.lilies.tar") as archive:
        assert json.load(archive.extractfile("bundle/bundle_manifest.json")) == index
        manifest = json.load(archive.extractfile(f"bundle/package/{package.name}/manifest.json"))
        assert manifest["model_slots"] == [dict(slot="clause_reviewer", filename="adapter_model.safetensors",
                                                sha256=receipt["adapter_blob_sha256"])]
    assert {receipt["gguf_sha256"], receipt["adapter_blob_sha256"]} <= set(index["blobs"])
    assert receipt == json.loads((root / "receipt/distill_receipt.json").read_bytes())
    assert [receipt[k] for k in ("accepted_count", "rejected_count", "pair_count")] == [55, 53, 26]
    assert receipt["diagnosis"]["diagnosis_status"] == "insufficient_evidence"
    assert receipt["diagnosis"]["recommended_action"] is None
    assert not receipt["schema_warnings"] and not receipt["analysis_partial"]
    return root, package, receipt


def test_all_gguf_tensor_bytes(trained):
    root, _, receipt = trained
    store = BlobStore(root / "data", create=False)
    with tarfile.open(RESULT_ARCHIVE) as archive:
        weights = archive.extractfile("dpo_adapter/adapter_model.safetensors").read()
    assert store.resolve(receipt["adapter_blob_sha256"]).read_bytes() == weights
    size, = struct.unpack_from("<Q", weights)
    source = json.loads(weights[8:8+size])
    source.pop("__metadata__", None)
    raw = store.resolve(receipt["gguf_sha256"]).read_bytes()
    buf = io.BytesIO(raw)

    def unpack(fmt):
        return struct.unpack("<" + fmt, buf.read(struct.calcsize("<" + fmt)))

    def string():
        return buf.read(unpack("Q")[0]).decode()

    assert unpack("4sIQQ") == (b"GGUF", 3, 224, 5)
    meta = {}
    for _ in range(5):
        key, kind = string(), unpack("I")[0]
        value = string() if kind == 8 else unpack({4: "I", 6: "f"}[kind])[0]
        meta[key] = (kind, value)
    assert meta == {"general.architecture": (8, "qwen2"), "general.type": (8, "adapter"),
                    "adapter.type": (8, "lora"), "adapter.lora.alpha": (6, pytest.approx(16.)),
                    "general.alignment": (4, 32)}
    entries = {}
    for _ in range(224):
        name = string()
        entries[name] = unpack("IQQIQ")
    assert list(entries) == sorted(entries)
    start = (buf.tell() + 31) & ~31
    assert not any(raw[buf.tell():start])
    expected = {}
    for layer in range(28):
        for module, label in (("q", "q"), ("k", "k"), ("v", "v"), ("o", "output")):
            for side in "AB":
                name = f"blk.{layer}.attn_{label}.weight.lora_{side.lower()}"
                key = f"base_model.model.model.layers.{layer}.self_attn.{module}_proj.lora_{side}.weight"
                expected[name] = source.pop(key)
    assert not source and entries.keys() == expected.keys()
    offset = 0
    for name, (dims, width, height, kind, actual) in entries.items():
        item = expected[name]
        begin, end = item["data_offsets"]
        assert (dims, kind, actual, item["dtype"]) == (2, 1, offset, "F16")
        assert [height, width] == item["shape"]
        assert (width, height) in ((1536, 8), (8, 1536), (8, 256))
        assert raw[start+offset:start+offset+end-begin] == weights[8+size+begin:8+size+end]
        stop = offset + end - begin
        offset = (stop + 31) & ~31
        assert not any(raw[start+stop:start+offset])
    assert len(raw) == start + offset


def api(app, method, url, body=None):
    status, result, _ = exchange(app, method, url, body)
    assert status == 200, result
    return result


def test_delivery_routing_probe_and_replay(trained, tmp_path, upstream):
    root, package, receipt = trained
    url, calls, reply = upstream
    primary, secondary = (receipt[k] for k in ("adapter_blob_sha256", "gguf_sha256"))
    binding = receipt["adapter_registration"]
    slot = binding["slot_name"]
    old = copy.deepcopy(binding)
    assert old["adapter_metadata"].pop("gguf_sha256") == secondary
    bundles = []
    for name, reg in (("primary", old), ("dual.lilies.tar", binding)):
        bundle = tmp_path / name
        index = export_offline_bundle(package, root / "data", bundle, [reg])
        assert index["blobs"] == sorted({primary, index["package_archive_sha256"]} |
                                        (set() if name == "primary" else {secondary}))
        if bundle.is_file():
            with tarfile.open(bundle) as archive:
                assert json.load(archive.extractfile("bundle/bundle_manifest.json")) == index
                for digest in (primary, secondary):
                    content = archive.extractfile("bundle/blobs/sha256/" + digest).read()
                    assert hashlib.sha256(content).hexdigest() == digest
        bundles.append(bundle)
    data, packages = tmp_path / "data", tmp_path / "packages"
    base = dict(model_id="gpu", provider_kind="vllm", endpoint_url=url, served_model_name=binding["base_model_path"])
    for bundle in [*bundles, bundles[1]]:
        import_offline_bundle(bundle, data, packages, base)
    runner = WorkflowRunner.from_data_dir(data)
    linked = data / "blobs/llamacpp" / (secondary + ".gguf")
    assert linked.samefile(runner.blob_store.resolve(secondary)) and not linked.stat().st_mode & 0o222
    assert runner.model_registry.resolve(slot).adapter.blob_sha256 == primary
    reply["/v1/models"] = {"data": [{"id": slot}]}
    reply["/health"] = {"status": "ok"}
    target = dict(id=1, path="/models/loras/" + linked.name)
    reply["/lora-adapters"] = [dict(id=0, path="other.gguf"), target]
    runner.model_registry.register_model(ModelRegistration(**dict(base, model_id="cpu", provider_kind="llama_cpp")))
    adapter = runner.model_registry.resolve(slot).adapter
    runner.model_registry.bind_adapter(AdapterRegistration(**dict(adapter.model_dump(), base_model_id="cpu",
                                       adapter_id="other-patch", slot_name="cpu-slot")))
    app = create_app(data, SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV), packages_dir=packages)
    assert api(app, "GET", "/api/v1/models/probe")["recommended_tier"] == "vllm"
    reply["/v1/models"]["data"].clear()
    report = probe_model_environment(data, packages_dir=packages)
    assert report["recommended_tier"] == "llama_cpp"
    assert report["packages"][package.stem]["runnable_in_lite"] is False
    runner.model_host.complete_json("cpu-slot", "", "", {})
    assert calls[-1][2]["lora"] == [{"id": 1, "scale": 1.0}]
    reply["/lora-adapters"].remove(target)
    report = probe_model_environment(data)
    assert report["slots"]["cpu"]["ready"] and not report["slots"]["cpu-slot"]["ready"]
    assert report["recommended_tier"] == "llama_cpp"
    del reply["/health"]
    assert probe_model_environment(data)["recommended_tier"] == "lite_only"
    with pytest.raises(ModelUnavailableError):
        runner.model_host.complete_json("cpu-slot", "", "", {})
    assert len(calls) == 1

    inputs, gold, reply["handler"] = archive_replay(receipt["distill_metrics"])
    reply["/v1/models"]["data"].append({"id": slot})
    result = api(app, "POST", "/api/v1/runs", dict(package_id=package.stem, inputs=inputs))
    comparisons = assert_replay_result(app, result, gold)
    assert len(calls) == 25 and all(req["model"] == slot for _, _, req in calls[1:])
    assert scored_workflow(packages, app, comparisons) == (15, 9)


def scored_workflow(packages, app, comparisons):
    """Run the held-out exact-score acceptance gate after production inference."""
    project = packages / "blind-score.lilies"
    (project / "steps").mkdir(parents=True)
    (project / "steps/score.py").write_text(
        "def main(context):\n"
        "    rows = context['inputs']['answers']\n"
        "    for row in rows:\n"
        "        row['quarantined'] = row['blocked'] or any(row['actual'][k] != v for k,v in row['expected'].items())\n"
        "        row['quarantine_reason'] = 'blind_exact_mismatch' if row['quarantined'] else None\n"
        "    return {'records': rows}\n")
    nodes = [dict(id="input", type="input_form", config={"inputs": [{"key": "answers", "kind": "json"}]}),
             dict(id="score", type="python_step", depends_on=["input"], config={"script": "steps/score.py"}),
             dict(id="gate", type="gate_step", depends_on=["score"], config={"source_step": "score",
                  "conservation_rules": [{"kind": "row_count"}]})]
    (project / "manifest.json").write_text(json.dumps(dict(name="Blind score", package_id=project.stem,
                                                          version="1", nodes=nodes)))
    run = api(app, "POST", "/api/v1/runs", dict(package_id=project.stem, inputs={"answers": comparisons}))
    summary = run["summary"]
    assert run["status"] == "completed" and summary["conservation_passed"]
    rejected = api(app, "GET", "/api/v1/runs/" + run["run_id"] + "/quarantine")
    assert len(rejected) == 9 and summary["nodes"]["gate"]["rows_in"] == 24
    return summary["passed_count"], summary["quarantined_count"]


def test_probe_fresh_home(tmp_path):
    fresh = tmp_path / "missing"
    env = dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1] / "src"))
    result = subprocess.run([sys.executable, "-m", "lilies.cli", "--data-dir", str(fresh), "model", "probe", "--json"],
                            env=env, cwd=tmp_path, capture_output=True, check=True)
    report = json.loads(result.stdout)
    assert report["recommended_tier"] == "lite_only" and report["slots"] == {}
    assert report["cpu_logical_cores"] == os.cpu_count() and not list(tmp_path.iterdir())


@pytest.mark.parametrize("defect", ["metrics-both", "duplicate", "link", "hardlink", "traversal",
                                    "config", "candidate", "training", "trainer", "metadata", "zero"])
def test_reject_before_cas(tmp_path, defect):
    archive = tmp_path / "input.tar"
    with tarfile.open(RESULT_ARCHIVE) as src, tarfile.open(archive, "w") as out:
        def add(name, data, kind=tarfile.REGTYPE):
            entry = tarfile.TarInfo(name)
            entry.type, entry.size = kind, len(data)
            out.addfile(entry, io.BytesIO(data))
        for member in src:
            data = src.extractfile(member).read()
            if member.name == "dpo_adapter/adapter_config.json" and defect == "config":
                data = json.dumps(dict(json.loads(data), hidden_source="other")).encode()
            if member.name == "candidates.jsonl" and defect == "candidate":
                row, tail = data.split(b"\n", 1)
                data = json.dumps(dict(json.loads(row), source="other")).encode() + b"\n" + tail
            if member.name == "sft_records.jsonl" and defect == "training":
                data = data.split(b"\n", 1)[1]
            if member.name == "dpo_adapter/adapter_model.safetensors" and defect in ("metadata", "zero"):
                size, = struct.unpack_from("<Q", data)
                header = json.loads(data[8:8 + size])
                payload = data[8 + size:]
                if defect == "metadata":
                    header["__metadata__"] = {"source": "other"}
                else:
                    payload = bytes(len(payload))
                header = json.dumps(header).encode()
                header += b" " * (-len(header) % 8)
                data = struct.pack("<Q", len(header)) + header + payload
            add(member.name, data)
        if defect == "metrics-both":
            add("distill_metrics.json", b"{}")
        elif defect == "duplicate":
            add("candidates.jsonl", b"{}")
        elif defect in ("link", "hardlink", "traversal"):
            add("../escape" if defect == "traversal" else "entry", b"",
                {"link": tarfile.SYMTYPE, "hardlink": tarfile.LNKTYPE}.get(defect, tarfile.REGTYPE))
        elif defect == "trainer":
            add("trainer_log_history.json", b'[{"step":1,"teacher":"unknown"}]')
    with pytest.raises(ValueError):
        ingest_external_distill_archive(PACKAGE, archive, TRAINING_ASSERTION,
                                       tmp_path / "data", tmp_path / "receipt")
    assert not (tmp_path / "data").exists()

def test_canonical_directory_and_primary_only(tmp_path):
    result = tmp_path / "result"
    result.mkdir()
    with tarfile.open(RESULT_ARCHIVE) as archive:
        for member in archive:
            if member.name.startswith("dpo_adapter/"):
                continue
            name = {"colab_metrics.json": "distill_metrics.json", "sft_records.jsonl": "sft_train.jsonl",
                    "preference_pairs.jsonl": "dpo_train.jsonl"}.get(member.name, member.name)
            path = result / name
            path.parent.mkdir(exist_ok=True)
            content = archive.extractfile(member).read()
            if name == "distill_metrics.json":
                metrics = json.loads(content)
                metrics["evaluations"] = {key: metrics.pop(key) for key in (
                    "raw_student_1.5b", "sft_lora_1.5b", "dpo_lora_1.5b", "teacher_blind_eval")}
                content = json.dumps(metrics).encode()
            path.write_bytes(content)
    receipt = ingest_external_distill_archive(PACKAGE, result, TRAINING_ASSERTION, tmp_path / "data",
                                             tmp_path / "receipt", adapter_choice="sft")
    assert "gguf_sha256" not in receipt and "gguf_sha256" not in receipt["adapter_registration"]["adapter_metadata"]
    assert len(BlobStore(tmp_path / "data").list_blobs()) == 1


@pytest.mark.parametrize("damage", ["unlisted", "wrong-version"])
def test_invalid_secondary_rejected_before_install(trained, tmp_path, damage):
    root, package, receipt = trained
    bundle = tmp_path / "bundle"
    index = export_offline_bundle(package, root / "data", bundle, [receipt["adapter_registration"]])
    digest = receipt["gguf_sha256"]
    index["blobs"].remove(digest)
    if damage == "wrong-version":
        replacement = BlobStore(bundle).ingest_bytes(b"GGUF" + (2).to_bytes(4, "little")).sha256
        (bundle / "blobs/sha256" / digest).chmod(0o600)
        (bundle / "blobs/sha256" / digest).unlink()
        index["blobs"] = sorted([*index["blobs"], replacement])
        index["adapter_registrations"][0]["adapter_metadata"]["gguf_sha256"] = replacement
    (bundle / "bundle_manifest.json").write_text(json.dumps(index))
    reg = dict(model_id="base", provider_kind="llama_cpp", endpoint_url="http://localhost",
               served_model_name=receipt["adapter_registration"]["base_model_path"])
    with pytest.raises(ValueError):
        import_offline_bundle(bundle, tmp_path / "data", tmp_path / "packages", reg)
    assert not (tmp_path / "data").exists() and not (tmp_path / "packages").exists()
