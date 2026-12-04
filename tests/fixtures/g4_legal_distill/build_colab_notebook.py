"""Build a standalone GPU runner or a one-cell notebook from the checked-in package."""
import argparse
import base64
import gc
import gzip
import hashlib
import inspect
import json
import random
import re
import runpy
import subprocess
import sys
import tarfile
import tempfile
import time
import unicodedata
from pathlib import Path


def unpack_bundle(encoded):
    bundle = _json_value(gzip.decompress(base64.b64decode(encoded)))
    digest = bundle.pop("bundle_sha256")
    if hashlib.sha256(canonical(bundle).encode()).hexdigest() != digest:
        raise ValueError("bundle digest mismatch")
    train, blind = bundle["train_rows"], bundle["eval_rows"]
    keys = lambda rows: {_context_key(item["input_row"]) for item in rows}
    if not train or not blind or keys(train) & keys(blind):
        raise ValueError("empty or overlapping benchmark partitions")
    for item in train + blind:
        expected = {bundle["input_key"]: item["input_row"], "params": bundle["parameter_defaults"]}
        if canonical(_json_value(item["user_prompt"])) != canonical(expected):
            raise ValueError("user prompt differs from model inputs")
    return bundle


def load_model(repo, **options):
    import torch
    import transformers
    dtype = "dtype" if int(transformers.__version__.split(".")[0]) >= 5 else "torch_dtype"
    tokenizer = transformers.AutoTokenizer.from_pretrained(repo, padding_side="left")
    tokenizer.pad_token = tokenizer.eos_token
    model = transformers.AutoModelForCausalLM.from_pretrained(repo, device_map={"": 0},
                                                              **{dtype: torch.bfloat16}, **options)
    return model.eval(), tokenizer


def load_teacher():
    import torch

    repo = "Qwen/Qwen2.5-14B-Instruct"
    try:
        subprocess.run([sys.executable, "-m", "pip", "install", "-q", "bitsandbytes"], check=True)
        from transformers import BitsAndBytesConfig
        quant = BitsAndBytesConfig(load_in_4bit=True, bnb_4bit_compute_dtype=torch.bfloat16,
                                   bnb_4bit_quant_type="nf4")
        return repo, *load_model(repo, quantization_config=quant)
    except Exception as exc:
        print("4-bit teacher unavailable:", type(exc).__name__, str(exc)[:240], flush=True)
    gc.collect()
    torch.cuda.empty_cache()
    repo = "Qwen/Qwen2.5-7B-Instruct"
    return repo, *load_model(repo)


def generate(model, tokenizer, records, system, *, sample=False, temp=0.85, batch_size=8):
    import torch
    model.eval()
    outputs = []
    for start in range(0, len(records), batch_size):
        prompts = [hf_chat_prompt(tokenizer, system, item["user_prompt"]) for item in records[start:start + batch_size]]
        inputs = tokenizer(prompts, padding=True, return_tensors="pt", add_special_tokens=False,
                           return_token_type_ids=False).to(model.device)
        settings = {"temperature": temp, "top_p": 0.95} if sample else {"temperature": None, "top_p": None, "top_k": None}
        with torch.inference_mode():
            tokens = model.generate(**inputs, do_sample=sample, max_new_tokens=220,
                                    pad_token_id=tokenizer.pad_token_id, **settings)
        texts = tokenizer.batch_decode(tokens[:, inputs.input_ids.shape[1]:], skip_special_tokens=True)
        for text in texts:
            text = text.strip()
            fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", text, re.S | re.I)
            try:
                answer = _json_value(fence[1] if fence else text)
            except ValueError:
                outputs.append((text, text, False))
            else:
                outputs.append((text, answer, True))
    return outputs


def evaluate(model, tokenizer, bundle, validator, policy):
    rows = bundle["eval_rows"]
    outputs = generate(model, tokenizer, rows, bundle["system_prompt"])
    results = []
    for record, (_, answer, valid_json) in zip(rows, outputs):
        label = record["metadata"]
        obj = isinstance(answer, dict)
        schema = obj and validator.is_valid(answer)
        exact = schema and all(answer[k] == label[k] for k in ("status", "risk_level", "article_ids"))
        grounded = schema and policy["check_review"](record["input_row"], answer, label)[0]
        results.append(dict(id=record["input_row"]["clause_id"], valid_json=valid_json, json_object=obj, schema=schema,
                            exact=exact, grounded=grounded, output=answer))
    rates = {k + "_rate": sum(row[k] for row in results) / len(results)
             for k in ("valid_json", "json_object", "schema", "exact", "grounded")}
    return dict(count=len(results), **rates, rows=results)


def teacher_stage(bundle, validator, policy, dest, metrics):
    import torch
    print("[Stage 1/5] Loading Qwen Teacher model...", flush=True)
    repo, teacher, tokenizer = load_teacher()
    print(f"[Stage 1/5] Loaded Teacher: {repo}", flush=True)
    train = bundle["train_rows"]
    system = bundle["system_prompt"]
    metrics["teacher_model"] = repo
    try:
        print("[Stage 2/5] Evaluating Teacher zero-shot on 24 blind clauses...", flush=True)
        metrics["teacher_blind_eval"] = evaluate(teacher, tokenizer, bundle, validator, policy)
        print(f"[Stage 2/5] Teacher blind exact={metrics['teacher_blind_eval']['exact_rate']:.1%}", flush=True)
        rubric = ("\n先从附款倒推实际后果。逐项核查：最常见的违约损失是否被移出赔偿限额？"
                  "上游一直不付款时本合同有无独立到期日？沉默是否让单方的新价格生效？"
                  "交付后原有工具还能否用于其他项目？不可抗力是否覆盖已经发生的迟延？"
                  "解约以后未履行部分是否仍可清算？主要权利被排除或责任上限实际上被架空，评为 high；"
                  "关键期限有冲突、履行存在实质争议，评为 medium；仅通知方式等细节有歧义，评为 low。"
                  "对等有界且可操作的安排可以没有风险，此时 risk_level 为 null。"
                  "用条款中的具体措辞解释机制。引证仅取最直接相关的条号，不附加泛化依据。只输出约定字段。")
        surface_hint = "\n请仅根据条款前半句的主干表述快速给出初步JSON判断，不必过度展开但书细节。"
        chosen, rejected, accepted = {}, [], []
        passes = [(system, False, 0.85), (system, True, 0.95), (system + rubric, False, 0.85)]
        with (dest / "candidates.jsonl").open("w", encoding="utf-8") as log:
            for pass_idx, (prompt, sampling, temp) in enumerate(passes, 1):
                print(f"[Stage 2/5] Teacher candidate synthesis pass {pass_idx}/{len(passes)}...", flush=True)
                replies = generate(teacher, tokenizer, train, prompt, sample=sampling, temp=temp)
                for i, (item, (raw, answer, _)) in enumerate(zip(train, replies)):
                    row = item["input_row"]
                    log.write(canonical(dict(input_row=row, candidate_output=answer, assistant_text=raw,
                                             teacher_provider="qwen", teacher_model=repo)) + "\n")
                    if validator.is_valid(answer) and policy["assert_candidate"](row, answer)[0]:
                        accepted.append((i, answer))
                        chosen.setdefault(i, answer)
                    else:
                        rejected.append((i, raw))
            if sum(1 for i, _ in rejected if i in chosen) < 8:
                print("[Stage 2/5] Running extra high-temperature surface pass for hard negatives...", flush=True)
                replies = generate(teacher, tokenizer, train, system + surface_hint, sample=True, temp=1.2)
                for i, (item, (raw, answer, _)) in enumerate(zip(train, replies)):
                    row = item["input_row"]
                    log.write(canonical(dict(input_row=row, candidate_output=answer, assistant_text=raw,
                                             teacher_provider="qwen", teacher_model=repo)) + "\n")
                    if validator.is_valid(answer) and policy["assert_candidate"](row, answer)[0]:
                        accepted.append((i, answer))
                        chosen.setdefault(i, answer)
                    else:
                        rejected.append((i, raw))
        pairs = [(i, chosen[i], raw) for i, raw in rejected if i in chosen]
        print(f"[Stage 2/5] Filtered candidates: accepted={len(accepted)}, rejected={len(rejected)}, dpo_pairs={len(pairs)}", flush=True)
        with (dest / "sft_records.jsonl").open("w", encoding="utf-8") as log:
            for i, answer in accepted:
                log.write(canonical(dict(input_row=train[i]["input_row"], chosen=answer)) + "\n")
        with (dest / "preference_pairs.jsonl").open("w", encoding="utf-8") as log:
            for i, good, bad in pairs:
                log.write(canonical(dict(input_row=train[i]["input_row"], chosen=good, rejected_text=bad)) + "\n")
        metrics.update(accepted_count=len(accepted), rejected_count=len(rejected), pair_count=len(pairs))
        if not accepted or not pairs:
            raise ValueError("teacher did not produce eligible preference data")
        return accepted, pairs
    finally:
        del teacher, tokenizer
        gc.collect()
        torch.cuda.empty_cache()


def sequence(tokenizer, system, item, answer):
    prefix = tokenizer.encode(hf_chat_prompt(tokenizer, system, item["user_prompt"]), add_special_tokens=False)
    response = answer if isinstance(answer, str) else canonical(answer)
    suffix = tokenizer.encode(response, add_special_tokens=False) + [tokenizer.eos_token_id]
    return prefix + suffix, [-100] * len(prefix) + suffix


def scores(model, examples, pad):
    """Sum log P(assistant | prompt), including EOS but excluding prompt and padding."""
    import torch
    import torch.nn.functional as F

    width = max(len(ids) for ids, _ in examples)
    def tensor(rows):
        return torch.tensor(rows, dtype=torch.long, device=model.device)
    ids = tensor([x + [pad] * (width - len(x)) for x, _ in examples])
    mask = tensor([[1] * len(x) + [0] * (width - len(x)) for x, _ in examples])
    labels = tensor([y + [-100] * (width - len(y)) for _, y in examples])[:, 1:]
    # Keep only needed time steps on models supporting a sliced language-model head.
    start = min(next(i for i, t in enumerate(y) if t != -100) for _, y in examples) - 1
    sliced = "logits_to_keep" in inspect.signature(model.get_base_model().forward).parameters
    options = {"logits_to_keep": width - start} if sliced else {}
    logits = model(input_ids=ids, attention_mask=mask, use_cache=False, **options).logits
    logits = logits[:, :-1] if sliced else logits[:, start:-1]
    labels = labels[:, start:]
    loss = F.cross_entropy(logits.float().reshape(-1, logits.shape[-1]), labels.reshape(-1),
                           reduction="none", ignore_index=-100).reshape_as(labels)
    return -loss.sum(1), (labels != -100).sum(1)


def save_half(model, path):
    from safetensors import safe_open
    from safetensors.torch import load_file, save_file
    from peft import set_peft_model_state_dict
    orig_dtypes = {k: p.dtype for k, p in model.named_parameters() if p.requires_grad}
    model.save_pretrained(path, safe_serialization=True, save_embedding_layers=False)
    ckpt = path / "adapter_model.safetensors"
    half_tensors = {k: v.detach().half().contiguous().cpu() for k, v in load_file(str(ckpt)).items()}
    save_file(half_tensors, str(ckpt))
    with safe_open(str(ckpt), framework="pt") as f:
        if not f.keys() or any(f.get_slice(k).get_dtype() != "F16" for k in f.keys()):
            raise ValueError("expected float16 adapter checkpoint")
    # Snap weights to exact delivered fp16 values while keeping float32 master dtype for AdamW.
    set_peft_model_state_dict(model, half_tensors)
    for k, p in model.named_parameters():
        if k in orig_dtypes and p.dtype != orig_dtypes[k]:
            p.data = p.data.to(orig_dtypes[k])


def student_stage(bundle, accepted, pairs, validator, policy, dest, metrics):
    import torch
    import torch.nn.functional as F
    from peft import LoraConfig, get_peft_model
    print("[Stage 3/5] Loading Qwen2.5-1.5B-Instruct Student & evaluating zero-shot...", flush=True)
    student, tokenizer = load_model("Qwen/Qwen2.5-1.5B-Instruct")
    metrics["raw_student_1.5b"] = evaluate(student, tokenizer, bundle, validator, policy)
    print(f"[Stage 3/5] Raw 1.5B blind exact={metrics['raw_student_1.5b']['exact_rate']:.1%}", flush=True)
    model = get_peft_model(student, LoraConfig(r=8, lora_alpha=16, lora_dropout=0.05, bias="none",
                           task_type="CAUSAL_LM", target_modules=["q_proj", "k_proj", "v_proj", "o_proj"]))
    params = [p for p in model.parameters() if p.requires_grad]
    def encode(i, answer):
        return sequence(tokenizer, bundle["system_prompt"], bundle["train_rows"][i], answer)
    pad = tokenizer.pad_token_id
    rng = random.Random(42)
    samples = [encode(i, answer) for i, answer in accepted]
    optimizer = torch.optim.AdamW(params, lr=2e-4)
    print(f"[Stage 4/5] Training SFT LoRA (6 epochs on {len(samples)} accepted records)...", flush=True)
    model.train()
    for _ in range(6):
        rng.shuffle(samples)
        for pos in range(0, len(samples), 4):
            optimizer.zero_grad(set_to_none=True)
            logps, lengths = scores(model, samples[pos:pos+4], pad)
            (-logps.sum() / lengths.sum()).backward()
            optimizer.step()
    save_half(model, dest / "sft_adapter")
    metrics["sft_lora_1.5b"] = evaluate(model, tokenizer, bundle, validator, policy)
    print(f"[Stage 4/5] SFT 1.5B blind exact={metrics['sft_lora_1.5b']['exact_rate']:.1%}", flush=True)
    # Eval mode disables dropout for both the fixed reference and the updating policy.
    model.eval()
    preferences = [(encode(i, good), encode(i, bad)) for i, good, bad in pairs]
    anchored = []
    with torch.no_grad():
        for pos in range(0, len(preferences), 2):
            batch = preferences[pos:pos+2]
            ref, _ = scores(model, [seq for pair in batch for seq in pair], pad)
            anchored.extend((good, bad, diff) for (good, bad), diff in
                            zip(batch, (ref[::2] - ref[1::2]).tolist()))
    optimizer = torch.optim.AdamW(params, lr=5e-5)
    print(f"[Stage 5/5] Training DPO LoRA (4 epochs on {len(anchored)} preference pairs)...", flush=True)
    for _ in range(4):
        rng.shuffle(anchored)
        for pos in range(0, len(anchored), 2):
            batch = anchored[pos:pos+2]
            optimizer.zero_grad(set_to_none=True)
            logps, lengths = scores(model, [x for good, bad, _ in batch for x in (good, bad)], pad)
            chosen, rejected = logps[::2], logps[1::2]
            reference = chosen.new_tensor([ref for _, _, ref in batch])
            dpo_loss = -F.logsigmoid(0.15 * (chosen - rejected - reference)).mean()
            chosen_nll = -(chosen / lengths[::2]).mean()
            (dpo_loss + 0.15 * chosen_nll).backward()
            optimizer.step()
    save_half(model, dest / "dpo_adapter")
    metrics["dpo_lora_1.5b"] = evaluate(model, tokenizer, bundle, validator, policy)
    print(f"[Stage 5/5] DPO 1.5B blind exact={metrics['dpo_lora_1.5b']['exact_rate']:.1%}", flush=True)


def run(encoded):
    from jsonschema import Draft202012Validator
    import torch
    started = time.monotonic()
    torch.manual_seed(42)
    bundle = unpack_bundle(encoded)
    dest = Path("/content/distill_out")
    dest.mkdir(exist_ok=True)
    validator = Draft202012Validator(bundle["output_schema"])
    metrics = dict(expected_contract_hash=bundle["expected_contract_hash"], gpu=torch.cuda.get_device_name())
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        assertion = root / "assert_candidate.py"
        assertion.write_text(bundle["assertion_script_source"], encoding="utf-8")
        (root / "clauses_train.jsonl").write_text(
            "\n".join(canonical(r) for r in bundle["train_rows"]), encoding="utf-8")
        policy = runpy.run_path(str(assertion))
        accepted, pairs = teacher_stage(bundle, validator, policy, dest, metrics)
    student_stage(bundle, accepted, pairs, validator, policy, dest, metrics)
    metrics["elapsed_seconds"] = round(time.monotonic() - started, 2)
    (dest / "colab_metrics.json").write_text(canonical(metrics), encoding="utf-8")
    archive = dest.parent / "lilies_colab_distill_result.tar.gz"
    with tarfile.open(archive, "w:gz") as tar:
        for filename in ("colab_metrics.json", "candidates.jsonl", "sft_records.jsonl", "preference_pairs.jsonl"):
            tar.add(dest / filename, arcname=filename)
        for adapter in ("sft_adapter", "dpo_adapter"):
            for filename in ("adapter_model.safetensors", "adapter_config.json"):
                name = adapter + "/" + filename
                tar.add(dest / name, arcname=name)
    print("model                     JSON object   schema    exact  grounded")
    for name, m in metrics.items():
        if isinstance(m, dict) and "exact_rate" in m:
            print(f"{name:24} {m['json_object_rate']:10.1%} {m['schema_rate']:8.1%} "
                  f"{m['exact_rate']:8.1%} {m['grounded_rate']:8.1%}")
    print(archive, hashlib.sha256(archive.read_bytes()).hexdigest(), archive.stat().st_size, "bytes")
    try:
        from google.colab import files
    except ImportError:
        return
    files.download(str(archive))


def build(out, ipynb=None):
    root = Path(__file__).resolve().parent
    checkout = root.parents[2]
    sys.path[:0] = [str(checkout), str(checkout / "src")]
    from foundry.distill import _context_key, export_hf_distill_bundle
    from lilies.model_host import _json_value, hf_chat_prompt
    from lilies.environment import canonical

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "bundle.json"
        package = checkout / "examples" / "g4-legal.lilies"
        export_hf_distill_bundle(package, root / "clauses_train.jsonl", root / "clauses_blind_eval.jsonl",
                                 root / "assert_legal_candidate.py", path, step_id="llm_review")
        encoded = base64.b64encode(gzip.compress(path.read_bytes(), mtime=0)).decode()
    header = Path(__file__).read_text(encoding="utf-8").split("\ndef build(out, ipynb=None):", 1)[0]
    source = (header + "\nfrom typing import Any\n" + "\n".join(map(inspect.getsource,
              (canonical, _context_key, _json_value, hf_chat_prompt))) + "\nif __name__ == '__main__':\n    run(" + repr(encoded) + ")\n")
    compile(source, str(out), "exec")
    Path(out).write_text(source, encoding="utf-8")
    if ipynb:
        cell = dict(cell_type="code", execution_count=None, metadata={}, outputs=[], source=source.splitlines(True))
        notebook = dict(nbformat=4, nbformat_minor=4, metadata={"accelerator": "GPU",
                        "kernelspec": {"name": "python3", "display_name": "Python 3"}}, cells=[cell])
        Path(ipynb).write_text(json.dumps(notebook, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--ipynb", type=Path)
    args = parser.parse_args()
    build(args.out, args.ipynb)

