from __future__ import annotations

import hashlib
import json
import math
import re
import runpy
import tempfile
from pathlib import Path
from typing import Callable, Iterable, Optional
from urllib.parse import urlsplit
from urllib.request import ProxyHandler, Request, build_opener

import jsonschema

from lilies.cas import BlobStore, canonical_contract_hash
from lilies.environment import canonical
from lilies.manifest import LlmStepConfig, NodeType, load_package
from lilies.model_host import (NoRedirectHandler, _json_value, load_projection_base, output_validator,
                               projection_features, projection_logits)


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
    accepted, rejected, pairs = [], [], []
    chosen_by_prompt = {}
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
            chosen_by_prompt.setdefault(prompt, item)
        else:
            rejected.append(dict(prompt=prompt, rejected=output, reject_reason=reason, **source))
    for item in rejected:
        chosen = chosen_by_prompt.get(item["prompt"])
        if chosen is not None:
            pairs.append(dict(prompt=item["prompt"], chosen=chosen["chosen"], rejected=item["rejected"],
                              reject_reason=item["reject_reason"]))
    return dict(accepted_sft=accepted, preference_pairs=pairs, rejected_audit=rejected)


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
                       steps: int = 32, base_model_name_or_path: str = "lilies-hash-projection",
                       assertion_script: Optional[Path] = None) -> dict:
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
        receipt = dict(objective=objective, rank=rank, dimension=dimension, seed=seed, steps=steps,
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
