from __future__ import annotations

import hashlib
import json
import math
import re
import runpy
import os
import struct
from fractions import Fraction
from collections import Counter
import shutil
import tarfile
import tempfile
import unicodedata
from itertools import zip_longest
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Callable, Iterable, Literal, Optional, Union
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from .compiler import _regular, check_llm_step_narrowness, compile_or_validate_package
from .gguf_lora import _require_no_bias, convert_peft_to_gguf_lora

from lilies.cas import BlobStore, canonical_contract_hash
from lilies.environment import canonical
from lilies.manifest import LlmStepConfig, NodeType, load_package
from lilies.model_host import (PROJECTION_BASE_NAME, NoRedirectHandler, _json_value, load_adapter_weights,
                               load_projection_base, output_validator, projection_features, projection_logits)


class ForbiddenDistillationSourceError(ValueError):
    """Training is forbidden unless the entire source has allowed provenance."""


def validate_teacher_provenance(provider: str, model: str) -> None:
    families = []
    for value in (provider, model):
        if not isinstance(value, str):
            raise ForbiddenDistillationSourceError("missing teacher provenance")
        name = value.strip().lower()
        if re.search(r"openai|gpt|o[134]|anthropic|claude", name):
            raise ForbiddenDistillationSourceError("forbidden teacher family")
        if name == "human_verified":
            families.append(name)
            continue
        # Also support qualified open-weight model identifiers.
        parts = name.split("/")
        if len(parts) > 2 or not all(re.fullmatch(r"(deepseek|qwen)[a-z0-9_.-]*", p) for p in parts):
            raise ForbiddenDistillationSourceError("unknown teacher family")
        family = "deepseek" if parts[0].startswith("deepseek") else "qwen"
        if not parts[-1].startswith(family):
            raise ForbiddenDistillationSourceError("inconsistent teacher namespace")
        families.append(family)
    if families[0] != families[1]:
        raise ForbiddenDistillationSourceError("inconsistent teacher provenance")


def _check_source(record):
    if not isinstance(record, dict):
        raise ForbiddenDistillationSourceError("record is missing teacher provenance")
    validate_teacher_provenance(record.get("teacher_provider"), record.get("teacher_model"))
    _Candidate.model_validate(record)


def load_training_jsonl(path: Path) -> list[dict]:
    records = []
    with path.open(encoding="utf-8") as stream:
        for line in stream:
            if line.strip():
                record = _json_value(line)
                _check_source(record)
                records.append(record)
    return records


def _select_step(manifest, step_id):
    steps = [node for node in manifest.nodes if node.type == NodeType.llm_step
             and (step_id is None or node.id == step_id)]
    if len(steps) != 1:
        raise ValueError("select exactly one llm_step with --step")
    return steps[0].typed_config()


def select_step(package_dir, step_id=None):
    return _select_step(load_package(package_dir).manifest, step_id)


def synthesize_candidates(package_dir: Path, rows: Iterable[dict], teacher_provider: str, teacher_model: str,
                          endpoint_url: str, *, step_id: Optional[str] = None,
                          api_key: Optional[str] = None) -> list[dict]:
    validate_teacher_provenance(teacher_provider, teacher_model)
    if teacher_provider.strip().lower() == "human_verified":
        raise ForbiddenDistillationSourceError("human_verified requires an offline source")
    origin = urlsplit(endpoint_url)
    if (origin.scheme not in ("http", "https") or not origin.hostname or origin.username is not None
            or origin.path.rstrip("/") not in ("", "/v1", "/v1/chat/completions") or origin.query or origin.fragment):
        raise ValueError("expected a teacher HTTP(S) endpoint")
    url = origin._replace(path="/v1/chat/completions").geturl()
    package = load_package(package_dir)
    config = _select_step(package.manifest, step_id)
    defaults = {param.name: param.default for node in package.manifest.nodes if node.type == NodeType.input_form
                for param in node.typed_config().parameters}
    system = "Return a JSON object."
    if config.prompt_template:
        path = (package_dir / config.prompt_template).resolve(strict=True)
        if not path.is_relative_to(package_dir.resolve() / "prompts"):
            raise ValueError("prompt outside package")
        system = path.read_text(encoding="utf-8")
    system += "\n" + json.dumps(dict(context_policy=config.context_policy, output_schema=config.output_schema),
                                ensure_ascii=False, allow_nan=False)
    opener = build_opener(ProxyHandler({}), NoRedirectHandler())
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    records = []
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("input_row must be an object")
        payload = {"row" if config.source_step is not None else "inputs": row, "params": defaults}
        messages = [dict(role="system", content=system), dict(role="user", content=json.dumps(
            payload, ensure_ascii=False, allow_nan=False))]
        body = dict(model=teacher_model, temperature=0, messages=messages, response_format=dict(type="json_object"))
        with opener.open(Request(url, canonical(body).encode(), headers), timeout=30) as response:
            raw = response.read(8 * 1024 * 1024 + 1)
        if len(raw) > 8 * 1024 * 1024:
            raise ValueError("oversized teacher response")
        envelope = _json_value(raw)
        actual = envelope.get("model") if isinstance(envelope, dict) else None
        validate_teacher_provenance(teacher_provider, actual)
        content = envelope["choices"][0]["message"]["content"]
        if not isinstance(content, str):
            raise ValueError("expected assistant content as text")
        try:
            output = _json_value(content)
        except ValueError:
            output = content  # Preserve malformed text as a rejected candidate.
        records.append(dict(input_row=row, candidate_output=output, teacher_provider=teacher_provider,
                            teacher_model=actual))
    return records


def filter_candidates(candidates: Iterable[dict], output_schema: dict, assertion_script: Optional[Path] = None,
                      *, assertion: Optional[Callable] = None) -> dict:
    candidates = list(candidates)
    for record in candidates:
        _check_source(record)
    if assertion_script is not None:
        if assertion is not None:
            raise ValueError("supply one assertion")
        assertion = runpy.run_path(str(assertion_script))["assert_candidate"]
    validator = output_validator(output_schema)
    accepted, rejected = [], []
    for record in candidates:
        if not isinstance(record.get("input_row"), dict) or "candidate_output" not in record:
            raise ValueError("record requires input_row object and candidate_output")
        prompt = canonical(record["input_row"])
        output = record["candidate_output"]
        canonical(output)
        valid, reason = True, ""
        try:
            validator.validate(output)
        except jsonschema.ValidationError as exc:
            valid, reason = False, "schema: " + str(exc.validator)
        if valid and not isinstance(output, dict):
            valid, reason = False, "assistant output must be an object"
        format_failure = not valid
        if valid and assertion is not None:
            result = assertion(_json_value(prompt), _json_value(canonical(output)))
            if (not isinstance(result, tuple) or len(result) != 2
                    or type(result[0]) is not bool or not isinstance(result[1], str)):
                raise ValueError("assert_candidate must return (bool, str)")
            valid, reason = result
        source = dict(teacher_provider=record["teacher_provider"], teacher_model=record["teacher_model"])
        if valid:
            item = dict(prompt=prompt, chosen=output, **source)
            accepted.append(item)
        else:
            item = dict(prompt=prompt, rejected=output, reject_reason=reason, **source)
            if format_failure:
                item["failure_stage"] = "format"
            if "assistant_text" in record:
                item["rejected_text"] = record["assistant_text"]
            rejected.append(item)
    pairs = [dict(prompt=good["prompt"], chosen=good["chosen"], rejected=bad["rejected"],
                  reject_reason=bad["reject_reason"]) for good, bad in _paired_candidates(accepted, rejected)]
    return dict(accepted_sft=accepted, preference_pairs=pairs, rejected_audit=rejected)


def build_sft_records(candidates: Iterable[dict], output_schema: dict, assertion_script: Optional[Path] = None,
                      *, assertion: Optional[Callable] = None) -> list[dict]:
    return filter_candidates(candidates, output_schema, assertion_script, assertion=assertion)["accepted_sft"]


def build_preference_pairs(candidates: Iterable[dict], output_schema: dict, assertion_script: Optional[Path] = None,
                           *, assertion: Optional[Callable] = None) -> list[dict]:
    return filter_candidates(candidates, output_schema, assertion_script, assertion=assertion)["preference_pairs"]


def _paired_candidates(accepted, rejected):
    chosen_by_prompt = {}
    for item in accepted:
        chosen_by_prompt.setdefault(item["prompt"], item)
    for item in rejected:
        if item["prompt"] in chosen_by_prompt:
            yield chosen_by_prompt[item["prompt"]], item


def _output_class(row, output):
    """Represent exact input copies by typed JSON paths, keeping the other literals."""
    paths = {}

    def index(value, path):
        if isinstance(value, dict):
            for key in sorted(value):
                index(value[key], path + [key])
        elif isinstance(value, list):
            for i, child in enumerate(value):
                index(child, path + [i])
        elif value is not None and type(value) is not bool:
            paths.setdefault(canonical(value), path)
    index(row, [])
    copies = []

    def encode(value, path):
        if isinstance(value, dict):
            return {k: encode(v, path + [k]) for k, v in sorted(value.items())}
        if isinstance(value, list):
            return [encode(v, path + [i]) for i, v in enumerate(value)]
        source = paths.get(canonical(value))
        if source is not None and path:
            copies.append([path, source])
            return None
        return value
    template = encode(output, [])
    return canonical(dict(value=template, copies=copies))


def train_lora_adapter(candidates: Iterable[dict], llm_config: dict, output_dir: Path, data_dir: Path, *,
                       objective: str = "sft", rank: int = 4, dimension: int = 64, seed: int = 42,
                       steps: int = 32, base_model_name_or_path: str = PROJECTION_BASE_NAME,
                       assertion_script: Optional[Path] = None, analysis=None, verified_blind_eval=None,
                       delivery_target_pass_rate=None) -> dict:
    config = LlmStepConfig.model_validate(llm_config)
    dataset = filter_candidates(candidates, config.output_schema, assertion_script)
    if objective not in ("sft", "dpo", "orpo"):
        raise ValueError("unknown training objective")
    if (type(rank) is not int or type(dimension) is not int or not 1 <= rank <= dimension or dimension < 2
            or type(steps) is not int or steps < 1 or type(seed) is not int
            or not isinstance(base_model_name_or_path, str) or not base_model_name_or_path.strip()):
        raise ValueError("invalid training configuration")
    examples = dataset["accepted_sft" if objective == "sft" else "preference_pairs"]
    if not examples:
        raise ValueError("no eligible examples for " + objective)

    import torch
    from torch.nn import functional as F
    from safetensors.torch import save, save_file

    classes = {}
    for kind, field in (("rejected_audit", "rejected"), ("accepted_sft", "chosen")):
        for item in dataset[kind]:
            key = _output_class(_json_value(item["prompt"]), item[field])
            classes[key] = field == "chosen"
    # A rejection logit keeps the likelihood defined for a single accepted class.
    spec = dict(feature_version=3, activation="gelu",
                classes=[dict(**_json_value(key), eligible=classes[key]) for key in sorted(classes)] +
                        [dict(value=None, copies=[], eligible=False)])
    store = BlobStore(data_dir)
    source = Path(base_model_name_or_path)
    base_seed = 0
    if source.is_file():
        base_blob = store.ingest_file(source)
    else:
        if source.suffix == ".safetensors":
            raise ValueError("base safetensors file does not exist")
        generator = torch.Generator().manual_seed(base_seed)
        # Keep the frozen base zero-centered and scale each matrix by its fan-in.
        base_weights = {name + ".weight": torch.randn(size, dimension, generator=generator) / math.sqrt(dimension)
                        for name, size in (("q_proj", dimension), ("v_proj", dimension), ("head", len(spec["classes"])))}
        base_blob = store.ingest_bytes(save(base_weights, metadata={"projection_v1": canonical(spec)}))
    base, spec = load_projection_base(store.resolve(base_blob.sha256))
    if base["head.weight"].shape[1] != dimension:
        raise ValueError("training dimension differs from the base")
    labels = {canonical(dict(value=c["value"], copies=c["copies"])): i for i, c in enumerate(spec["classes"])
              if i != len(spec["classes"]) - 1}
    if any(key not in labels or spec["classes"][labels[key]]["eligible"] != eligible
           for key, eligible in classes.items()):
        raise ValueError("training labels differ from base output vocabulary")
    rows = [_json_value(e["prompt"]) for e in examples]
    x = torch.tensor([projection_features(row, dimension, spec["feature_version"]) for row in rows])
    batch = torch.arange(len(rows))
    chosen = [labels[_output_class(row, e["chosen"])] for row, e in zip(rows, examples)]
    rejected = ([labels[_output_class(row, e["rejected"])] for row, e in zip(rows, examples)]
                if objective != "sft" else [])
    alpha = 2 * rank
    generator = torch.Generator().manual_seed(seed)
    tensors = {}
    for layer in ("q_proj", "v_proj"):
        prefix = "base_model.model." + layer
        tensors[prefix + ".lora_A.weight"] = (torch.randn(rank, dimension, generator=generator)
                                               / math.sqrt(dimension)).requires_grad_()
        tensors[prefix + ".lora_B.weight"] = torch.zeros(dimension, rank, requires_grad=True)
    activation = spec["activation"]
    reference = F.log_softmax(projection_logits(x, base, {}, 0, activation=activation), dim=-1)

    chosen_labels = torch.tensor(chosen)
    class_counts = torch.bincount(chosen_labels, minlength=len(spec["classes"])).clamp_min(1)
    example_weights = 1.0 / class_counts[chosen]
    # Fit the same output vocabulary used by the decoder. Keep the rejection
    # logit so a single-class SFT dataset still has a learning signal.
    sft_classes = torch.tensor([item["eligible"] for item in spec["classes"]])
    sft_classes[-1] = True

    def loss(*, training=False):
        features = x
        mix = None
        if training and objective == "sft":
            if spec["feature_version"] == 3:
                # Mix training vectors and their targets to smooth boundaries between sparse examples.
                peers = torch.randperm(len(rows), generator=generator)
                mix = 0.5 * torch.rand(len(rows), generator=generator)
                features = (1 - mix[:, None]) * x + mix[:, None] * x[peers]
            # Mask hashed features to reduce reliance on individual training literals.
            features = features * (torch.rand(x.shape, generator=generator) >= 0.35)
        logits = projection_logits(features, base, tensors, alpha / rank, activation=activation)
        if objective == "sft":
            logits = logits.masked_fill(~sft_classes, -torch.inf)
        logp = F.log_softmax(logits, dim=-1)
        win = logp[batch, chosen]
        if objective == "sft":
            if mix is not None:
                win = (1 - mix) * win + mix * logp[batch, chosen_labels[peers]]
            return -(win * example_weights).sum() / example_weights.sum()
        lose = logp[batch, rejected]
        if objective == "dpo":
            advantage = win - lose - (reference[batch, chosen] - reference[batch, rejected])
            return -F.logsigmoid(0.1 * advantage).mean()
        def log_odds(indices):
            others = logits.clone()
            others[batch, indices] = -torch.inf
            return logits[batch, indices] - others.logsumexp(dim=-1)

        odds_ratio = log_odds(chosen) - log_odds(rejected)
        return -(win + 0.1 * F.logsigmoid(odds_ratio)).mean()

    params = list(tensors.values())
    optimizer = torch.optim.AdamW(params, lr=0.02, weight_decay=0.1)
    initial = loss().item()
    for _ in range(steps):
        optimizer.zero_grad()
        loss(training=True).backward()
        optimizer.step()
    final = loss().item()
    if not math.isfinite(final) or not final < initial or not all(
            tensor.count_nonzero().item() for key, tensor in tensors.items() if ".lora_B." in key):
        raise ValueError("training did not reduce loss and learn both projections")

    adapter_config = dict(peft_type="LORA", r=rank, lora_alpha=alpha, target_modules=["q_proj", "v_proj"],
                          base_model_name_or_path=base_model_name_or_path, base_blob_sha256=base_blob.sha256)
    output_dir = Path(output_dir)
    output_dir.parent.mkdir(parents=True, exist_ok=True)
    if output_dir.exists() and any(output_dir.iterdir()):
        raise ValueError("training output directory must be empty")
    with tempfile.TemporaryDirectory(dir=output_dir.parent) as temp:
        staged = Path(temp) / "adapter"
        staged.mkdir()
        weights = staged / "adapter_model.safetensors"
        save_file(tensors, str(weights))
        blob = BlobStore(data_dir).ingest_file(weights)
        provenance = dataset["accepted_sft"] + dataset["rejected_audit"]
        receipt = dict(diagnosis=diagnose_distill_bottlenecks(dataset, verified_blind_eval, delivery_target_pass_rate),
                       **(analysis or {}), objective=objective, rank=rank, dimension=dimension, seed=seed, steps=steps,
                       base_model_name_or_path=base_model_name_or_path, base_seed=base_seed,
                       initial_loss=initial, final_loss=final, accepted_count=len(dataset["accepted_sft"]),
                       rejected_count=len(dataset["rejected_audit"]), pair_count=len(dataset["preference_pairs"]),
                       teacher_models=sorted({item["teacher_model"] for item in provenance}),
                       base_blob_sha256=base_blob.sha256, adapter_blob_sha256=blob.sha256,
                       expected_contract_hash=canonical_contract_hash(config.context_policy, [], config.output_schema))
        for name, obj in (("adapter_config.json", adapter_config), ("distill_receipt.json", receipt)):
            (staged / name).write_text(canonical(obj), encoding="utf-8")
        if output_dir.is_dir():
            output_dir.rmdir()
        staged.rename(output_dir)
    return receipt


def _context_key(row):
    """Compare prompt data independent of annotation, object order and whitespace."""
    if not isinstance(row, dict) or not row:
        raise ValueError("expected a non-empty input row")

    def normalize(value):
        if isinstance(value, str):
            return " ".join(unicodedata.normalize("NFKC", value).split())
        if isinstance(value, dict):
            return {k: normalize(v) for k, v in value.items()}
        if isinstance(value, list):
            return [normalize(v) for v in value]
        return value

    context = {k: v for k, v in row.items() if k != "id" and not k.endswith("_id")}
    return canonical(normalize(context or row))


def _partition(path):
    with Path(path).open(encoding="utf-8") as stream:
        rows = [_json_value(line) for line in stream if line.strip()]
    if not rows:
        raise ValueError("empty benchmark partition")
    for item in rows:
        if not isinstance(item, dict):
            raise ValueError("expected a benchmark record")
        if "input_row" not in item:
            row = item.copy()
            item.clear()
            item["metadata"] = row.pop("metadata", {})
            item["input_row"] = row
        if item.keys() - {"input_row", "metadata"} or not isinstance(item.get("metadata", {}), dict):
            raise ValueError("expected input_row and optional metadata")
        _context_key(item["input_row"])
    return rows


def export_hf_distill_bundle(package_dir, train_rows_path, eval_rows_path, assertion_script_path, output_path, *,
                             step_id=None):
    package = load_package(package_dir)
    config = _select_step(package.manifest, step_id)
    train, evaluation = _partition(train_rows_path), _partition(eval_rows_path)
    if {_context_key(r["input_row"]) for r in train} & {_context_key(r["input_row"]) for r in evaluation}:
        raise ValueError("training and evaluation contexts overlap")
    assertion_path = Path(assertion_script_path)
    if not callable(runpy.run_path(str(assertion_path)).get("assert_candidate")):
        raise ValueError("assertion script requires assert_candidate")
    prompt = ((package.package_dir / config.prompt_template).read_text(encoding="utf-8")
              if config.prompt_template else "Return a JSON object.")
    prompt += "\n" + json.dumps(dict(context_policy=config.context_policy, output_schema=config.output_schema),
                                ensure_ascii=False, allow_nan=False)
    defaults = {p.name: p.default for n in package.manifest.nodes if n.type == NodeType.input_form
                for p in n.typed_config().parameters}
    input_key = "row" if config.source_step else "inputs"
    for item in train + evaluation:
        item["user_prompt"] = json.dumps({input_key: item["input_row"], "params": defaults},
                                         ensure_ascii=False, allow_nan=False)
    bundle = dict(expected_contract_hash=canonical_contract_hash(config.context_policy, [], config.output_schema),
                  system_prompt=prompt, context_policy=config.context_policy, output_schema=config.output_schema,
                  parameter_defaults=defaults, assertion_script_source=assertion_path.read_text(encoding="utf-8"),
                  input_key=input_key, train_rows=train, eval_rows=evaluation)
    bundle["bundle_sha256"] = hashlib.sha256(canonical(bundle).encode()).hexdigest()
    Path(output_path).write_text(canonical(bundle), encoding="utf-8")
    return bundle


def _archive_training_rows(filtered, *, preferences):
    accepted = filtered["accepted_sft"]
    if preferences:
        for good, bad in _paired_candidates(accepted, filtered["rejected_audit"]):
            rejected = bad["rejected"]
            raw = bad.get("rejected_text")
            if raw is None:
                raw = rejected if isinstance(rejected, str) else canonical(rejected)
            yield dict(input_row=_json_value(good["prompt"]), chosen=good["chosen"], rejected_text=raw)
    else:
        for good in accepted:
            yield dict(input_row=_json_value(good["prompt"]), chosen=good["chosen"])


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)


class _Candidate(_Strict):
    input_row: dict[str, JsonValue]
    candidate_output: JsonValue
    teacher_model: str
    teacher_provider: str
    assistant_text: Optional[str] = None


class _SftRow(_Strict):
    input_row: dict[str, JsonValue]
    chosen: dict[str, JsonValue]


class _PreferenceRow(_SftRow):
    rejected_text: str


class _TrainerEvent(_Strict):
    epoch: Optional[float] = None
    step: int
    loss: Optional[float] = None
    grad_norm: Optional[float] = None
    learning_rate: Optional[float] = None
    train_runtime: Optional[float] = None
    train_loss: Optional[float] = None
    train_steps_per_second: Optional[float] = None
    train_samples_per_second: Optional[float] = None
    total_flos: Optional[float] = None


class _PeftConfig(_Strict):
    base_model_name_or_path: str = Field(min_length=1)
    peft_type: Literal["LORA"]
    target_modules: Union[list[str], str] = Field(min_length=1)
    r: int = Field(gt=0)
    lora_alpha: float = Field(gt=0)
    peft_version: Optional[str] = None
    task_type: Optional[str] = None
    bias: Literal["none", "all", "lora_only"] = "none"
    inference_mode: bool = True
    init_lora_weights: Union[bool, str] = True
    lora_dropout: float = Field(default=0, ge=0, le=1)
    ensure_weight_tying: bool = False
    fan_in_fan_out: bool = False
    lora_bias: bool = False
    use_dora: bool = False
    use_qalora: bool = False
    use_rslora: bool = False
    qalora_group_size: int = 16
    megatron_core: Optional[str] = None
    revision: Optional[str] = None
    rank_pattern: Optional[dict[str, int]] = Field(default={}, max_length=0)
    alpha_pattern: Optional[dict[str, float]] = Field(default={}, max_length=0)
    loftq_config: dict[str, float] = {}
    alora_invocation_tokens: Optional[list[int]] = None
    exclude_modules: Union[list[str], str, None] = None
    modules_to_save: Optional[list[str]] = None
    target_parameters: Optional[list[str]] = None
    layers_pattern: Union[list[str], str, None] = None
    layers_to_transform: Union[list[int], int, None] = None
    trainable_token_indices: Optional[list[int]] = None
    layer_replication: Optional[list[list[int]]] = None
    arrow_config: None = None
    astra_config: None = None
    auto_mapping: Optional[dict[str, Any]] = None
    corda_config: None = None
    eva_config: None = None
    kasa_config: None = None
    lora_ga_config: None = None
    megatron_config: None = None
    monteclora_config: None = None
    use_bdlora: None = None
    velora_config: None = None


class _EvalRow(_Strict):
    id: str
    output: JsonValue
    exact: bool
    grounded: bool
    json_object: bool
    valid_json: bool
    schema_valid: bool = Field(alias="schema")


class _Evaluation(_Strict):
    count: int
    exact_rate: float
    grounded_rate: float
    json_object_rate: float
    schema_rate: float
    valid_json_rate: float
    rows: list[_EvalRow]


class _Metrics(_Strict):
    expected_contract_hash: str
    teacher_model: str
    teacher_provider: Optional[str] = None
    student_model: Optional[str] = None
    accepted_count: int
    rejected_count: int
    pair_count: int
    elapsed_seconds: Optional[float] = None
    gpu: Optional[str] = None
    evaluations: dict[str, _Evaluation] = {}


class DistillDiagnosis(_Strict):
    seen: int
    passed: int
    failed: int
    format_failed: int
    rule_failed: int
    semantic_failed: int
    unclassified_failed: int
    failure_shares: dict[str, Optional[float]]
    diagnosis_status: Literal["actionable", "insufficient_evidence"]
    recommended_action: Optional[Literal["READY_FOR_DELIVERY", "NARROW_LLM_SCHEMA",
        "SPLIT_DETERMINISTIC_TO_PYTHON_STEP", "AUGMENT_CONTRASTIVE_DPO_OR_UPGRADE_BASE"]]


def diagnose_distill_bottlenecks(filtered, verified_blind_eval=None, delivery_target_pass_rate=None):
    counts = Counter()
    for row in filtered["rejected_audit"]:
        if row.get("failure_stage") == "format":
            counts["format"] += 1
        else:
            prefix, sep, detail = row["reject_reason"].partition(":")
            counts[prefix if sep and detail and prefix in ("format", "rule", "semantic") else "unclassified"] += 1
    fmt, rule, semantic, unknown = (counts[k] for k in ("format", "rule", "semantic", "unclassified"))
    passed = len(filtered["accepted_sft"])
    failed = len(filtered["rejected_audit"])
    seen = passed + failed
    ready = False
    if verified_blind_eval is not None and delivery_target_pass_rate is not None:
        n, good = (verified_blind_eval[k] for k in ("seen", "passed"))
        target = Fraction(str(delivery_target_pass_rate))
        if type(n) is not int or type(good) is not int or not 0 <= good <= n or not 0 <= target <= 1:
            raise ValueError("invalid verified evaluation counts or target")
        ready = n > 0 and good * target.denominator >= n * target.numerator
    action = None
    if ready:
        action = "READY_FOR_DELIVERY"
    elif failed and fmt * 2 >= failed and fmt >= max(rule, semantic):
        action = "NARROW_LLM_SCHEMA"
    elif failed and rule * 4 >= failed:
        action = "SPLIT_DETERMINISTIC_TO_PYTHON_STEP"
    elif failed and max(fmt, rule) * 20 <= seen and semantic * 2 > failed and unknown == 0:
        action = "AUGMENT_CONTRASTIVE_DPO_OR_UPGRADE_BASE"
    return DistillDiagnosis(seen=seen, passed=passed, failed=failed, format_failed=fmt, rule_failed=rule,
                semantic_failed=semantic, unclassified_failed=unknown, recommended_action=action,
                diagnosis_status="actionable" if action else "insufficient_evidence",
                failure_shares={k: counts[k] / failed if failed else None
                                for k in ("format", "rule", "semantic", "unclassified")}).model_dump()


_LEGACY_METRICS = "colab_metrics.json"
_LOGS = {"sft": ("sft_train.jsonl", "sft_records.jsonl"),
         "dpo": ("dpo_train.jsonl", "preference_pairs.jsonl")}


def _stage_result(source, dest):
    """Stage a small closed inventory. Validate every path, including directories."""
    limits = {"candidates.jsonl": 64, "distill_metrics.json": 16, _LEGACY_METRICS: 16,
              "trainer_log_history.json": 8, **{log: 128 for names in _LOGS.values() for log in names}}
    for stage in ("sft", "dpo", "orpo"):
        for name, size in (("adapter_config.json", 1), ("adapter_model.safetensors", 256),
                           ("trainer_log_history.json", 8)):
            limits[stage + "_adapter/" + name] = size
    seen = set()

    def entry(name, directory):
        parts = PurePosixPath(name).parts
        if (not parts or "/" == parts[0] or ".." in parts or "\\" in name or PureWindowsPath(name).drive
                or name != "/".join(parts) or name in seen):
            raise ValueError("unsafe or duplicate training result path")
        seen.add(name)
        if directory:
            if not any(key.startswith(name + "/") for key in limits):
                raise ValueError("unexpected training directory")
        elif name not in limits:
            raise ValueError("unexpected training file " + name)

    def copy(name, size, stream):
        minimum = 0 if name in _LOGS["dpo"] else 1
        if not minimum <= size <= limits[name] << 20:
            raise ValueError("invalid training file size")
        path = dest / name
        path.parent.mkdir(exist_ok=True)
        with path.open("xb") as output:
            shutil.copyfileobj(stream, output)

    _regular(source)
    if source.is_dir():
        for parent, dirs, files in os.walk(source):
            for child in dirs + files:
                path = Path(parent) / child
                _regular(path)
                name = path.relative_to(source).as_posix()
                entry(name, path.is_dir())
                if path.is_file():
                    if path.stat().st_nlink != 1:
                        raise ValueError("linked training file")
                    with path.open("rb") as stream:
                        copy(name, path.stat().st_size, stream)
    else:
        with tarfile.open(source, "r|*") as archive:
            for member in archive:
                if not (member.isdir() or member.isreg()):
                    raise ValueError("linked or special training result")
                name = member.name.removeprefix("./")
                entry(name, member.isdir())
                if member.isreg():
                    with archive.extractfile(member) as stream:
                        copy(name, member.size, stream)
    names = seen & {"distill_metrics.json", _LEGACY_METRICS}
    if len(names) != 1:
        raise ValueError("expected exactly one metrics file")
    return dest / names.pop()


def _verified_weights(path, config):
    _require_no_bias(config)
    with path.open("rb") as stream:
        length, = struct.unpack("<Q", stream.read(8))
        if not 0 < length <= min(16 << 20, path.stat().st_size - 8):
            raise ValueError("invalid safetensors header size")
        header = _json_value(stream.read(length))
    metadata = header.pop("__metadata__", {})
    if not isinstance(metadata, dict) or metadata.keys() - {"format"}:
        raise ValueError("unexpected safetensors metadata")
    if not header or any(item["dtype"] not in ("F16", "BF16", "F32") for item in header.values()):
        raise ValueError("invalid adapter tensor dtype")
    weights = load_adapter_weights(path, config)
    if any(w.numel() == 0 for w in weights.values()):
        raise ValueError("empty adapter tensor")
    for key, a in weights.items():
        if key.endswith(".lora_A.weight"):
            b = weights[key.removesuffix(".lora_A.weight") + ".lora_B.weight"]
            # Check in blocks to bound temporary memory even for wide layers.
            if any((block.double() @ a.double()).count_nonzero() for block in b.split(32)):
                return
    raise ValueError("all effective adapter updates are zero")

def _verify_logs(stage, filtered):
    for kind, aliases in _LOGS.items():
        logs = [stage / name for name in aliases if (stage / name).exists()]
        needed = (stage / (kind + "_adapter")).exists() or kind == "dpo" and (stage / "orpo_adapter").exists()
        if len(logs) != 1 and (needed or logs):
            raise ValueError("expected exactly one training log for " + kind)
        if not logs:
            continue
        preferences = kind == "dpo"
        schema = _PreferenceRow if preferences else _SftRow
        with logs[0].open(encoding="utf8") as stream:
            records = (_json_value(line) for line in stream if line.strip())
            expected = _archive_training_rows(filtered, preferences=preferences)
            for record, target in zip_longest(records, expected):
                schema.model_validate(record)
                if target is None or canonical(record) != canonical(target):
                    raise ValueError("training log differs from verified candidates")
    for path in stage.rglob("trainer_log_history.json"):
        events = _json_value(path.read_bytes())
        if not isinstance(events, list):
            raise ValueError("expected a trainer history array")
        for event in events:
            _TrainerEvent.model_validate(event)


def ingest_external_distill_archive(package_dir, result_archive_or_dir, assertion_script_path, data_dir, output_dir, *,
                                    adapter_choice="dpo", step_id=None, update_slot=None, base_model_dir=None,
                                    verified_blind_eval=None, delivery_target_pass_rate=None):
    if adapter_choice not in ("sft", "dpo", "orpo") or assertion_script_path is None:
        raise ValueError("select a training objective and an independent assertion script")
    package = load_package(package_dir)
    cfg = _select_step(package.manifest, step_id)
    if update_slot is not None and update_slot != cfg.model_slot:
        raise ValueError("update_slot must name the selected step's model slot")
    contract = canonical_contract_hash(cfg.context_policy, [], cfg.output_schema)
    output = Path(output_dir)
    if output.exists() and (not output.is_dir() or any(output.iterdir())):
        raise ValueError("output directory must be empty")
    output.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        stage = Path(temp)
        metrics_file = _stage_result(Path(result_archive_or_dir), stage)
        raw = _json_value(metrics_file.read_bytes())
        # Historical runs named evaluation groups at the top level. Their values
        # must pass the same closed evaluation schema as canonical groups.
        if metrics_file.name == _LEGACY_METRICS:
            groups = {k: raw.pop(k) for k in list(raw) if k not in _Metrics.model_fields}
            if groups:
                if "evaluations" in raw:
                    raise ValueError("ambiguous evaluation groups")
                raw["evaluations"] = groups
        metrics = _Metrics.model_validate(raw)
        if metrics.expected_contract_hash != contract:
            raise ValueError("metrics contract hash mismatch")
        records = load_training_jsonl(stage / "candidates.jsonl")
        for record in records:
            if (record["teacher_model"] != metrics.teacher_model or metrics.teacher_provider is not None
                    and record["teacher_provider"] != metrics.teacher_provider):
                raise ValueError("metrics teacher model differs from candidates")
            if record.get("assistant_text") is not None:
                raw_text = record["assistant_text"].strip()
                fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", raw_text, re.S | re.I)
                try:
                    value = _json_value(fence[1] if fence else raw_text)
                except ValueError:
                    value = raw_text
                if canonical(value) != canonical(record["candidate_output"]):
                    raise ValueError("candidate differs from assistant text")
        dataset = filter_candidates(records, cfg.output_schema, assertion_script_path)
        counts = dict(accepted_count=len(dataset["accepted_sft"]), rejected_count=len(dataset["rejected_audit"]),
                      pair_count=len(dataset["preference_pairs"]))
        if not counts["accepted_count"] or (adapter_choice != "sft" and not counts["pair_count"]):
            raise ValueError("no eligible examples")
        if any(getattr(metrics, k) != v for k, v in counts.items()):
            raise ValueError("metrics counts differ from candidates")
        diagnosis = diagnose_distill_bottlenecks(dataset, verified_blind_eval, delivery_target_pass_rate)
        _verify_logs(stage, dataset)
        selected = stage / (adapter_choice + "_adapter")
        config = _json_value((selected / "adapter_config.json").read_bytes())
        if metrics.student_model is not None and metrics.student_model != config.get("base_model_name_or_path"):
            raise ValueError("metrics student differs from adapter base")
        for directory in stage.glob("*_adapter"):
            cfg_data = _json_value((directory / "adapter_config.json").read_bytes())
            _PeftConfig.model_validate(cfg_data)
            if cfg_data["base_model_name_or_path"] != config["base_model_name_or_path"]:
                raise ValueError("inconsistent adapter base references")
            _verified_weights(directory / "adapter_model.safetensors", cfg_data)
        secondary = {}
        if base_model_dir is not None:
            converted = stage / "adapter.gguf"
            digest = convert_peft_to_gguf_lora(selected, Path(base_model_dir), converted)
            secondary["gguf_sha256"] = BlobStore(data_dir).ingest_file(converted, digest).sha256
        primary = BlobStore(data_dir).ingest_file(selected / "adapter_model.safetensors").sha256
        binding = dict(slot_name=cfg.model_slot, blob_sha256=primary, expected_contract_hash=contract,
                       base_model_path=config["base_model_name_or_path"], adapter_metadata={"adapter_config": config, **secondary})
        receipt = dict(objective=adapter_choice, adapter_blob_sha256=primary, expected_contract_hash=contract,
                       **counts, **secondary, distill_metrics=raw, adapter_registration=binding,
                       diagnosis=diagnosis, **check_llm_step_narrowness(package.manifest))
        publish = stage / "output"
        publish.mkdir()
        for name, value in (("distill_receipt.json", receipt), ("adapter_registrations.json", [binding]),
                            ("adapter_config.json", config)):
            (publish / name).write_text(canonical(value), encoding="utf8")
        if output.is_dir():
            output.rmdir()
        publish.rename(output)
        if update_slot is not None:
            try:
                compile_or_validate_package(package_dir, update_model_slot=(update_slot, primary))
            except BaseException:
                output.rename(publish)
                raise
    return receipt


ingest_hf_distill_result = ingest_external_distill_archive


def distill_package(package_dir, candidates, output_dir, data_dir, *, step_id=None, base_model_dir=None,
                    result_archive_or_dir=None, **training):
    if result_archive_or_dir is not None:
        if candidates is not None:
            raise ValueError("select candidates or a trained adapter result")
        return ingest_external_distill_archive(package_dir, result_archive_or_dir, training.pop("assertion_script"),
                data_dir, output_dir, step_id=step_id, adapter_choice=training.pop("objective", "dpo"),
                base_model_dir=base_model_dir, **training)
    if base_model_dir is not None:
        raise ValueError("transformer adapter conversion requires a trained PEFT result")
    package = load_package(package_dir)
    config = _select_step(package.manifest, step_id)
    return train_lora_adapter(candidates, config.model_dump(), output_dir, data_dir,
                              analysis=check_llm_step_narrowness(package.manifest), **training)
