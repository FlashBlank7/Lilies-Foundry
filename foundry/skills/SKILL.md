---
name: deterministic-sandwich
description: Author and evaluate bounded semantic decisions in an offline workflow.
---

# Deterministic Sandwich

1. Use a `pre_compute` Python step for arithmetic, unit conversion, thresholds, regular expressions and candidate extraction. Carry the original row identity. Skip this step when normalized input already supplies bounded candidates.
2. Give one `narrow_semantic` LLM step a strict output schema with at most six root properties and two object levels. Ask for an enum or boolean classification, a selection from the candidates, or a short span grounded in the input. Compute open numeric results in Python.
3. In a `post_verify` Python step, check membership, substring grounding and cross-field invariants. Pass the row and a specific failure reason to a conservation `gate_step` that accounts for accepted and quarantined rows.
4. Return assertion failures with a stage prefix. Use `format:<code>` for representation errors, `rule:<code>` for deterministic business invariants and `semantic:<code>` for independently judged meaning. Legacy reasons stay unclassified. Use independent blind evaluation for delivery targets.

Build and training reports include advisory schema warnings and flag partial schema analysis.
