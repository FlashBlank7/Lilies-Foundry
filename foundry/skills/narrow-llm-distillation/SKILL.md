---
name: narrow-llm-distillation
description: Filter provenance-bearing candidates for one packaged llm_step, train its CPU projection LoRA, and pin the resulting asset for offline transfer.
---

1. Select one node with `--step`. Freeze its prompt, context policy and output schema. Hold out complete prompts for evaluation before synthesis.
2. Generate candidates with `distill --rows INPUT.jsonl --teacher-provider qwen --teacher-model MODEL --endpoint-url ORIGIN`. Use a verified DeepSeek or Qwen teacher endpoint. The request and every returned model identifier must pass the same family check. Supply credentials through `--api-key-env`.
3. For existing candidates use `--candidates FILE.jsonl`. Each record carries `input_row`, `candidate_output`, `teacher_provider` and `teacher_model`. Keep the original source on rejected outputs too. Reserve `human_verified` for independently sourced human records. OpenAI and Anthropic/Claude outputs are forbidden training data, including negatives and human-reviewed copies.
4. Supply a trusted local `--assertion-script` defining `assert_candidate(input_row, candidate_output) -> tuple[bool, str]`. Check independent domain invariants after JSON Schema validation. Use SFT for accepted outputs and DPO or ORPO for accepted/rejected alternatives on exactly the same input. Inspect unpaired failures in `filter_candidates(...)["rejected_audit"]`.
5. Run `python -m foundry.cli distill PATH.lilies --candidates FILE.jsonl --assertion-script CHECK.py --objective dpo --output-dir OUT --data-dir DATA`. The frozen CPU base uses hashed tokens and two projections. Its tensor shapes, base weights, seed and featurization define adapter compatibility. A production transformer requires training against that transformer's actual base weights and tokenizer.
6. Read the losses and counts from `OUT/distill_receipt.json`; evaluate held-out prompts separately. Pin `adapter_blob_sha256` using `build --update-model-slot SLOT SHA256`. Bind the receipt's exact `expected_contract_hash` from the context policy, empty tool list and output schema. In the bundle registration include the slot, digest, pin and base model path. Include `adapter_metadata.adapter_config` from `OUT/adapter_config.json` when the serving backend requires a PEFT layout. The transferred bytes come from the read-only `blobs/sha256/` store.

Follow the [Deterministic Sandwich](../SKILL.md) for new or modified semantic nodes.
