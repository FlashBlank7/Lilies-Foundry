---
name: package-authoring
description: Compile customer requirements and representative dirty samples into an offline .lilies package for delivery from the internal Foundry checkout.
---

1. Capture the input tables, stable row identity, required output artifacts and independently measurable acceptance conditions. Retain unseen inputs for acceptance.
2. Describe dependencies in `manifest.json` using the five supported node types as needed. For each `input_form`, match slots to `column_mappings` and declare cross-vendor aliases, required columns, null handling, data types and threshold parameters. Exercise renamed headers and missing values.
3. Put deterministic transformations in `steps/` for air-gapped `python_step` execution. Declare required read-only assets by model slot and SHA-256. Isolate each semantic decision in a narrow `llm_step` with its own prompt, versioned context policy, output schema and model slot.
4. For each external write, declare the `http_step` connector and stable operation identity. Keep credentials in the environment. Include an `outcome_query` and a stateful fixture in `mocks/` that disconnects after a committed write. Verify that resume yields one receipt.
5. Define row-level reasons and editable fields for `gate_step` quarantine. Anchor conservation to original inputs and account for accepted and quarantined rows. Implement `tests/reference_oracle.py` independently of the package steps, then compare actual results on unseen and malformed rows.
6. From the internal checkout run `python -m foundry.cli build PATH.lilies --sample SAMPLE.csv`. Check the reported headers and contract pins. Export with `bundle` and run `import-bundle` into clean data and package directories before exercising the installed workflow.

Follow the [Deterministic Sandwich](../SKILL.md) for new or modified semantic nodes.
