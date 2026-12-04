from __future__ import annotations

import hashlib
import json
import os
import runpy
import shutil
import subprocess
import sys
from collections import Counter
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread

import pytest
from jsonschema import validate as validate_schema
from safetensors.torch import load_file

from foundry.distill import filter_candidates, select_step, synthesize_candidates
from lilies.api import create_app
from lilies.cas import BlobStore
from lilies.db import Database
from lilies.model_host import LiliesModelHost, ModelRegistry
from lilies.sandbox import SandboxConfig, SandboxMode
from test_workbench_api import exchange, upload


ROOT = Path(__file__).resolve().parents[1]
PACKAGE = ROOT / "examples" / "g4-legal.lilies"
ASSERTION = PACKAGE / "tests" / "assert_candidate.py"
STEP = "llm_review"
FIELDS = ("clause_id", "contract_type", "clause_text", "statutes")
PARAMS = {"strict_citation_check": True}
RUNS = "/api/v1/runs"
CHAT = "/api/v1/copilot/chat"
HEALTH = "/api/v1/contracts/health?package_id=g4-legal"


def _read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
    return path


def _jsonl(path, rows):
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in rows), encoding="utf-8")
    return path


def _input(case):
    return {key: case[key] for key in FIELDS}


@pytest.fixture(scope="module")
def split():
    cases = _read(PACKAGE / "tests" / "distill_corpus.json")
    train = [case for case in cases if case["split"] == "train"]
    blind = [case for case in cases if case["split"] == "blind_test"]
    assert len(cases) == len({case["clause_id"] for case in cases}) == 48
    assert len(train) == 36 and len(blind) == 12
    train_families = Counter(case["template_family"] for case in train)
    blind_families = Counter(case["template_family"] for case in blind)
    assert train_families == {f"fam_{i:02d}": 6 for i in range(1, 7)}
    assert blind_families == {"fam_07": 6, "fam_08": 6}
    assert set(train_families).isdisjoint(blind_families)
    train_texts = {case["clause_text"].strip() for case in train}
    blind_texts = {case["clause_text"].strip() for case in blind}
    assert len(train_texts) == len(train) and len(blind_texts) == len(blind)
    assert train_texts.isdisjoint(blind_texts)
    articles = {f"第{i}条" for i in (496, 498, 506, 563, 577, 585)}
    assert {s["article_id"] for row in train for s in row["statutes"]} == articles
    assert all(s["article_id"] in articles for row in blind for s in row["statutes"])
    original = _read(PACKAGE / "tests" / "clauses_slice.json")
    sources = {source["article_id"]: source for row in original for source in row["statutes"]}
    assert all(case["clause_text"].strip() for case in cases)
    assert all(source == sources[source["article_id"]] for case in cases for source in case["statutes"])
    assert all("expected_output" not in case for case in train)
    assert all(case["fixture_risk_level"] in (None, "medium", "high") for case in train)
    return train, blind


def _cli(module, *args, success=True):
    env = {**os.environ, "PYTHONPATH": str(ROOT / "src"), "PYTHONDONTWRITEBYTECODE": "1",
           "OMP_NUM_THREADS": "1", "MKL_NUM_THREADS": "1"}
    result = subprocess.run([sys.executable, "-m", module, *(str(arg) for arg in args)],
                            cwd=ROOT, env=env, capture_output=True, encoding="utf-8", timeout=90)
    assert result.returncode == (0 if success else 1), (result.stdout, result.stderr)
    return json.loads(result.stdout)


def _review(status, reason, *, risk=None, source=None):
    return dict(status=status, risk_level=risk, reason=reason,
                article_ids=[source["article_id"]] if source else [],
                revision_suggestion=source["content"] if source else None)


def _training_reply(row):
    # Construct the loopback reply from the training annotation and retrieved
    # text. Only the four input fields cross the HTTP or model boundary.
    sources = row["statutes"]
    primary = sources[0]
    level = row["fixture_risk_level"]
    if level is None:
        return _review("no_risk_found", primary["title"])
    return _review("risk_found", primary["title"], risk=level, source=primary)


def _training_variants(train):
    """Retrieval augmentation using only documents attached to the training partition."""
    examples = []
    for row in train:
        sources = row["statutes"]
        if len(sources) < 2:
            continue
        response = _training_reply(row)
        # Removing a distractor preserves the judgement. Keeping only that
        # distractor removes the supporting evidence for this training example.
        examples.append(({**row, "statutes": sources[:1]}, response))
        examples.append(({**row, "statutes": sources[1:]},
                         _review("insufficient_context", "insufficient_context")))
        examples.append(({**row, "statutes": []}, _review("insufficient_context", "insufficient_context")))
    return examples


def _training_exchange(train):
    positives = [_training_reply(row) for row in train]
    variants = _training_variants(train)
    train = train + [row for row, _ in variants]
    positives += [response for _, response in variants]
    negatives = []
    for index, (row, chosen) in enumerate(zip(train, positives)):
        if index % 3 == 0:
            negative = {**chosen, "article_ids": ["《民法典》第999条"]}
        elif index % 3 == 1:
            status = "no_risk_found" if row["statutes"] else "insufficient_context"
            negative = {**_review(status, chosen["reason"]), "revision_suggestion": chosen["reason"]}
        else:
            negative = {**chosen, "reason": False}
        negatives.append(negative)
    inputs = [_input(row) for row in train]
    return inputs + inputs, positives + negatives


@contextmanager
def _teacher(replies):
    calls = []
    pending = iter(replies)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            calls.append((self.path, request))
            model, output = next(pending)
            response = json.dumps(dict(model=model, choices=[dict(message=dict(content=json.dumps(output)))]))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(response.encode("utf-8"))

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", calls
        finally:
            server.shutdown()
            worker.join()


def _assert_teacher_calls(calls, rows, model):
    assert len(calls) == len(rows)
    for (url, request), row in zip(calls, rows):
        assert set(row) == set(FIELDS)
        assert url == "/v1/chat/completions" and request["model"] == model
        system, user = request["messages"]
        assert system["role"] == "system" and user["role"] == "user"
        assert json.loads(user["content"]) == {"row": row, "params": PARAMS}


def test_corpus_partitions_and_domain_assertions(split):
    train, blind = split
    validate = runpy.run_path(str(ASSERTION))["assert_candidate"]
    schema = select_step(PACKAGE, STEP).output_schema
    for case in blind:
        # Validate the annotation schema directly. Fixture annotations are never teacher records.
        validate_schema(case["expected_output"], schema)
        assert validate(_input(case), case["expected_output"]) == (True, "")

    row = train[0]
    risk = _training_reply(row)
    assert validate(row, risk) == (True, "")
    assert validate({**row, "statutes": row["statutes"][:1]}, risk) == (True, "")
    assert validate({"statutes": [{}]}, risk) == (False, "invalid_statutes")
    for field, value in (("risk_level", None), ("article_ids", []), ("revision_suggestion", None)):
        assert validate(row, {**risk, field: value}) == (False, "inconsistent_risk_fields")
    for status in ("no_risk_found", "insufficient_context"):
        review = _review(status, status)
        for field in ("risk_level", "article_ids", "revision_suggestion"):
            assert validate(row, {**review, field: risk[field]}) == (False, "inconsistent_non_risk_fields")
    assert validate({**row, "statutes": []}, _review("no_risk_found", "no_risk_found")) == (
        False, "missing_statutory_context")


@pytest.mark.parametrize("forbidden_model", ["gpt-4o-2024-08-06", "claude-3-5-sonnet-20241022"])
def test_distill_rejects_forbidden_teacher_responses_before_writing(split, tmp_path, forbidden_model):
    train, _ = split
    rows = [_input(row) for row in train[:2]]
    data, output = tmp_path / "data", tmp_path / "adapter"
    replies = zip(("deepseek-v3", forbidden_model), map(_training_reply, train[:2]))
    with _teacher(replies) as (endpoint, calls):
        error = _cli("foundry.cli", "distill", PACKAGE, "--step", STEP,
                     "--rows", _jsonl(tmp_path / "rows.jsonl", rows), "--teacher-provider", "deepseek",
                     "--teacher-model", "deepseek-chat", "--endpoint-url", endpoint, "--assertion-script",
                     ASSERTION, "--output-dir", output, "--data-dir", data, success=False)
    _assert_teacher_calls(calls, rows, "deepseek-chat")
    assert error["error"] == "ForbiddenDistillationSourceError"
    assert not list((data / "blobs" / "sha256").glob("*")) and not output.exists()


def _assert_filter(records, rows, outputs, schema):
    filtered = filter_candidates(records, schema, ASSERTION)
    count = len(rows) // 2
    accepted, rejected, pairs = (filtered[key] for key in ("accepted_sft", "rejected_audit", "preference_pairs"))
    assert [json.loads(item["prompt"]) for item in accepted] == rows[:count]
    assert [item["chosen"] for item in accepted] == outputs[:count]
    expected_reasons = ["hallucinated_article_citation", "inconsistent_non_risk_fields", "schema: type"]
    assert [item["reject_reason"] for item in rejected] == [expected_reasons[i % 3] for i in range(count)]
    assert [item["rejected"] for item in rejected] == outputs[count:]
    assert pairs == [dict(prompt=good["prompt"], chosen=good["chosen"], rejected=bad["rejected"],
                          reject_reason=bad["reject_reason"]) for good, bad in zip(accepted, rejected)]
    assert [item["prompt"] for item in rejected] == [item["prompt"] for item in accepted]


def _check_training(receipt, output, data, model, contract_hash, objective):
    assert receipt == _read(output / "distill_receipt.json")
    assert receipt["objective"] == objective and receipt["teacher_models"] == [model]
    assert (receipt["accepted_count"], receipt["rejected_count"], receipt["pair_count"]) == (144, 144, 144)
    assert receipt["final_loss"] < receipt["initial_loss"]
    assert receipt["expected_contract_hash"] == contract_hash
    digest = receipt["adapter_blob_sha256"]
    blob = data / "blobs" / "sha256" / digest
    assert blob.read_bytes() == (output / "adapter_model.safetensors").read_bytes()
    assert hashlib.sha256(blob.read_bytes()).hexdigest() == digest
    weights = load_file(str(blob))
    rank, dimension = receipt["rank"], receipt["dimension"]
    assert len(weights) == 4
    for projection in ("q_proj", "v_proj"):
        prefix = f"base_model.model.{projection}"
        a = weights[f"{prefix}.lora_A.weight"]
        b = weights[f"{prefix}.lora_B.weight"]
        assert a.shape == (rank, dimension) and b.shape == (dimension, rank)
        assert b.count_nonzero().item() > 0


def _distill(train, package, source, tmp_path, contract_hash):
    rows, outputs = _training_exchange(train)
    options = ["--step", STEP, "--assertion-script", ASSERTION, "--data-dir", source,
               "--rank", 16, "--dimension", 1536, "--steps", 150]
    sft = tmp_path / "sft"
    with _teacher(zip(["deepseek-v3"] * len(rows), outputs)) as (endpoint, calls):
        receipt = _cli("foundry.cli", "distill", package, *options, "--output-dir", sft,
                       "--rows", _jsonl(tmp_path / "train.jsonl", rows), "--teacher-provider", "deepseek",
                       "--teacher-model", "deepseek-chat", "--endpoint-url", endpoint, "--objective", "sft")
    _assert_teacher_calls(calls, rows, "deepseek-chat")
    _check_training(receipt, sft, source, "deepseek-v3", contract_hash, "sft")

    with _teacher(zip(["qwen3-32b"] * len(rows), outputs)) as (endpoint, calls):
        records = synthesize_candidates(package, rows, "qwen", "qwen3-32b", endpoint, step_id=STEP)
    _assert_teacher_calls(calls, rows, "qwen3-32b")
    assert {(record["teacher_provider"], record["teacher_model"]) for record in records} == {("qwen", "qwen3-32b")}
    _assert_filter(records, rows, outputs, select_step(package, STEP).output_schema)
    candidates = _jsonl(tmp_path / "candidates.jsonl", records)
    for objective in ("dpo", "orpo"):
        output = tmp_path / objective
        preference_receipt = _cli("foundry.cli", "distill", package, *options, "--output-dir", output,
                                  "--candidates", candidates, "--objective", objective)
        _check_training(preference_receipt, output, source, "qwen3-32b", contract_hash, objective)
    return receipt, _read(sft / "adapter_config.json")


def _api(app, method, url, body=None):
    status, payload, _ = exchange(app, method, url, body)
    assert status == 200, payload
    return payload


def _assert_blind_run(app, run_id, blind):
    url = f"{RUNS}/{run_id}"
    run = _api(app, "GET", url)
    assert run["status"] == "completed"
    summary = run["summary"]
    assert summary["conservation_passed"] is True
    assert summary["nodes"]["review_gate"]["rows_in"] == len(blind)
    assert (summary["passed_count"], summary["quarantined_count"]) == (8, 4)

    quarantine = _api(app, "GET", url + "/quarantine")
    assert [(item["source_row_index"], item["raw_row"]["clause_id"], item["reason"]) for item in quarantine] == [
        (index, case["clause_id"], case["expected_quarantine_reason"])
        for index, case in enumerate(blind) if case["expected_disposition"] == "quarantined"
    ]
    artifact, = run["artifacts"]
    assert (artifact["name"], artifact["kind"]) == ("legal_review_report", "json")
    status, content, headers = exchange(app, "GET", url + f"/artifacts/{artifact['id']}/download")
    assert status == 200 and headers[b"content-disposition"] == b'attachment; filename="legal_review_report.json"'
    assert hashlib.sha256(content).hexdigest() == artifact["sha256"]
    assert len(content) == artifact["size_bytes"] == int(headers[b"content-length"])
    report = json.loads(content)
    assert (report["total_count"], report["passed_count"], report["quarantined_count"]) == (12, 8, 4)
    for row, case in zip(report["rows"], blind):
        assert row["clause_id"] == case["clause_id"]
        assert row["disposition"] == case["expected_disposition"]
        assert row["quarantine_reason"] == case["expected_quarantine_reason"]
        for field in ("status", "risk_level", "article_ids"):
            assert row["review"][field] == case["expected_output"][field]
    assert len({row["clause_id"] for row in report["rows"]}) == len(report["rows"]) == len(blind)


def test_distill_bundle_import_and_run_blind_offline(split, tmp_path, monkeypatch):
    train, blind = split
    monkeypatch.delenv("LILIES_COPILOT_MODEL", raising=False)
    package = tmp_path / "build" / PACKAGE.name
    shutil.copytree(PACKAGE, package, ignore=shutil.ignore_patterns("tests", "__pycache__"))
    path = package / "manifest.json"
    manifest = _read(path)
    config = next(node["config"] for node in manifest["nodes"] if node["id"] == STEP)
    slot = config["model_slot"]
    # The checked-in M4 package has an unpinned logical slot. Declare the physical slot on the build copy.
    manifest["model_slots"] = [dict(slot=slot, sha256="0" * 64, filename="adapter_model.safetensors")]
    _write(path, manifest)
    oracle = runpy.run_path(str(PACKAGE / "tests" / "reference_oracle.py"))
    contract_hash = oracle["expected_contract_hash"](config)
    source = tmp_path / "source"
    receipt, adapter = _distill(train, package, source, tmp_path, contract_hash)
    digest = receipt["adapter_blob_sha256"]
    built = _cli("foundry.cli", "build", package, "--update-model-slot", slot, digest)
    assert built["llm_contract_hashes"] == {STEP: contract_hash}
    binding = dict(slot_name=slot, blob_sha256=digest, expected_contract_hash=contract_hash,
                   base_model_path=adapter["base_model_name_or_path"], adapter_metadata={"adapter_config": adapter})
    bundle = tmp_path / "bundle"
    inventory = _cli("foundry.cli", "bundle", package, "--data-dir", source, "--bundle-dir", bundle,
                     "--adapter-registrations", _write(tmp_path / "bindings.json", [binding]))
    assert set(inventory["blobs"]) == {digest, receipt["base_blob_sha256"], inventory["package_archive_sha256"]} and inventory["adapter_registrations"] == [binding]
    assert inventory["manifest_sha256"] == built["manifest_sha256"]
    assert not any(name.startswith("tests/") for name in inventory["package_files"])

    rows = [_input(case) for case in blind]
    base = _write(tmp_path / "base.json", dict(model_id="offline-base", provider_kind="local_safetensors",
                  served_model_name=adapter["base_model_name_or_path"], base_blob_sha256=receipt["base_blob_sha256"]))
    data, packages = tmp_path / "appliance" / "data", tmp_path / "appliance" / "packages"
    assert not data.parent.exists()
    assert _cli("foundry.cli", "import-bundle", bundle, "--data-dir", data, "--packages-dir", packages,
                "--base-model-config", base) == inventory
    installed = packages / package.name
    cli = ["--data-dir", data, "--sandbox-mode", SandboxMode.SUBPROCESS_DEV.value]
    assert _cli("lilies.cli", *cli, "blob", "verify", digest)["valid"] is True
    assert (data / "blobs" / "sha256" / digest).read_bytes() == (bundle / "blobs" / "sha256" / digest).read_bytes()
    app = create_app(data, SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV), packages_dir=packages)
    installed_adapter, = _api(app, "GET", "/api/v1/models")["adapters"]
    probe = _api(app, "GET", "/api/v1/models/probe")
    assert probe["slots"][slot]["ready"] and probe["packages"][package.stem]["blocked_slots"] == []
    assert installed_adapter["slot_name"] == slot and installed_adapter["blob_sha256"] == digest
    assert installed_adapter["expected_contract_hash"] == contract_hash
    health = _api(app, "GET", HEALTH)["nodes"][STEP]
    assert (health["status"], health["matched"], health["bound"]) == ("green", True, True)
    assert health["actual_hash"] == health["expected_hash"] == contract_hash
    assert _cli("lilies.cli", *cli, "contract", "check", installed)["nodes"][STEP] == health

    host = LiliesModelHost(ModelRegistry(Database(data / "lilies.db"), BlobStore(data)))
    fields = ("status", "risk_level", "article_ids")
    def score(model_id):
        correct = 0
        for row, case in zip(rows, blind):
            response = host.complete_json(model_id, "", json.dumps({"row": row, "params": PARAMS}), config["output_schema"])
            correct += all(response[k] == case["expected_output"][k] for k in fields)
        return correct

    base_correct, adapted_correct = score("offline-base"), score(slot)
    print(f"Blind joint accuracy: base={base_correct}/12, adapter={adapted_correct}/12")

    status, uploaded = upload(app, "blind.json", json.dumps(rows, ensure_ascii=False).encode("utf-8"))
    assert status == 200 and uploaded["row_count"] == 12
    inputs = {"clauses": {"upload_id": uploaded["upload_id"]}}
    api_run = _api(app, "POST", RUNS, dict(package_id="g4-legal", inputs=inputs))
    reply = _api(app, "POST", CHAT, dict(message="启动 " + json.dumps(dict(inputs=inputs)),
                                        context={"package_id": "g4-legal"}))
    call, = reply["tool_trace"]
    assert call["name"] == "trigger_deployed_workflow" and call["result"]["status"] == "completed"
    cli_run = _cli("lilies.cli", *cli, "run", installed, "--inputs",
                   json.dumps({"clauses": str(_write(tmp_path / "blind.json", rows))}))
    run_ids = [api_run["run_id"], call["result"]["run_id"], cli_run["run_id"]]
    assert len(set(run_ids)) == 3
    explanation = _api(app, "POST", CHAT, dict(message="解释异常", context={"run_id": run_ids[1]}))
    call, = explanation["tool_trace"]
    assert call["name"] == "explain_run_quarantine"
    quarantine_reasons = call["result"]["reasons"]

    installed_manifest = installed / "manifest.json"
    installed_manifest.chmod(0o644)  # Simulate explicit operator tampering with a frozen package.
    manifest = _read(installed_manifest)
    config = next(node["config"] for node in manifest["nodes"] if node["id"] == STEP)
    config["context_policy"]["template_version"] += 1
    _write(installed_manifest, manifest)
    drift = _api(app, "GET", HEALTH)["nodes"][STEP]
    assert drift["status"] == "amber" and drift["matched"] is False and drift["bound"] is True
    assert drift["expected_hash"] == contract_hash
    assert drift["actual_hash"] == oracle["expected_contract_hash"](config) != contract_hash
    config["enforce_contract_hash"] = True
    _write(installed_manifest, manifest)
    assert _api(app, "GET", HEALTH)["nodes"][STEP] == {**drift, "status": "red"}
    entry_scores = {}
    reports = []
    for entry, run_id in zip(("api", "copilot", "cli"), run_ids):
        run = _api(app, "GET", f"{RUNS}/{run_id}")
        assert run["status"] == "completed" and run["summary"]["conservation_passed"]
        artifact, = run["artifacts"]
        status, content, _ = exchange(app, "GET", f"{RUNS}/{run_id}/artifacts/{artifact['id']}/download")
        assert status == 200 and hashlib.sha256(content).hexdigest() == artifact["sha256"]
        report = json.loads(content)["rows"]
        reports.append(report)
        assert [r["clause_id"] for r in report] == [case["clause_id"] for case in blind]
        entry_scores[entry] = sum(all(r["review"][k] == case["expected_output"][k] for k in fields)
                                  for r, case in zip(report, blind))
    print("Blind report scores:", entry_scores)
    assert reports[0] == reports[1] == reports[2]
    assert set(entry_scores.values()) == {adapted_correct}
    assert base_correct <= len(blind) // 2 and adapted_correct == len(blind), (base_correct, adapted_correct)
    assert quarantine_reasons == {"insufficient_statutory_context": 4}
    for run_id in run_ids:
        _assert_blind_run(app, run_id, blind)


def test_valid_reference_responses_and_blank_text():
    assertion = runpy.run_path(str(ASSERTION))["assert_candidate"]
    reference = runpy.run_path(str(PACKAGE / "tests" / "reference_oracle.py"))
    for row in _read(PACKAGE / "tests" / "clauses_slice.json"):
        response = reference["model_response"](row["clause_id"])
        if row["clause_id"] == "CLAUSE-024":
            assert assertion(row, response) == (False, "hallucinated_article_citation")
        else:
            assert assertion(row, response) == (True, "")
    for blank in (None, "", "  "):
        for status in ("no_risk_found", "risk_found"):
            assert assertion({"statutes": [], "clause_text": blank}, _review(status, "test")) == (
                False, "malformed_clause_text")

BLIND_FIXTURES = ROOT / "tests/fixtures/g4_legal_distill"
TRAINING_ASSERTION = BLIND_FIXTURES / "assert_legal_candidate.py"
RESULT_ARCHIVE = Path(os.getenv("LILIES_DISTILL_RESULT", "F:/CodexData/tmp/lilies_colab_distill_result.tar.gz"))
BASE_CONFIG = Path(os.getenv("LILIES_BASE_CONFIG", "G:/CodeField/.hf-models/Qwen2.5-1.5B-Instruct"))


def archive_replay(metrics):
    rows = [json.loads(line) for line in (BLIND_FIXTURES / "clauses_blind_eval.jsonl").read_text("utf8").splitlines()]
    stage = metrics["evaluations"]["dpo_lora_1.5b"]
    answers = {r["id"]: r["output"] for r in stage["rows"]}
    gold = {r["input_row"]["clause_id"]: r["metadata"] for r in rows}
    assert len(gold) == len(rows) == len(answers) == 24
    def reply(payload):
        row = json.loads(payload["messages"][-1]["content"])["row"]
        answer = answers[row["clause_id"]]
        return json.dumps(answer) if isinstance(answer, dict) else answer
    return {"clauses": [r["input_row"] for r in rows]}, gold, reply


def assert_replay_result(app, run, gold):
    assert run["status"] == "completed" and run["summary"]["conservation_passed"]
    assert (run["summary"]["passed_count"], run["summary"]["quarantined_count"]) == (20, 4)
    artifact, = run["artifacts"]
    url = f"{RUNS}/{run['run_id']}"
    status, raw, _ = exchange(app, "GET", url + f"/artifacts/{artifact['id']}/download")
    assert status == 200 and hashlib.sha256(raw).hexdigest() == artifact["sha256"]
    report = json.loads(raw)["rows"]
    assert len(report) == len(gold) == 24
    blocked = {row["raw_row"]["clause_id"] for row in _api(app, "GET", url + "/quarantine")}
    assert len(blocked) == 4
    # An independent, evaluation-only workflow compares completed answers to held-out labels.
    # It receives the gold only after the original run is complete.
    return [dict(row_id=row["clause_id"], actual=row["review"], expected={
        k: gold[row["clause_id"]][k] for k in ("status", "risk_level", "article_ids")},
        blocked=row["clause_id"] in blocked) for row in report]
