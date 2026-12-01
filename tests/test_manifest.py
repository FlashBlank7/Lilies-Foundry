from __future__ import annotations

import json
import os

import pytest
from pydantic import ValidationError

from lilies import NodeType, WorkflowManifest, WorkflowNode, load_package
from lilies.manifest import ColumnMappingSchema, ColumnSpec, ConservationRule, InputFormConfig, OutputArtifactSpec, ParameterSpec


@pytest.fixture
def document():
    return {
        "package_id": "sample", "version": "1", "name": "Sample",
        "nodes": [
            {"id": "end", "type": "gate_step", "depends_on": ["compute"], "config": {
                "source_step": "compute", "editable_columns": ["value"],
                "conservation_rules": [{"kind": "row_count"}, {"kind": "numeric_sum", "field": "value"}],
            }},
            {"id": "compute", "type": "python_step", "depends_on": ["start"], "config": {
                "script": "steps/nested/run.py", "required_blobs": {"asset": "weights"},
                "output_keys": ["records"],
            }},
            {"id": "start", "type": "input_form", "config": {
                "inputs": [{"key": "data", "kind": "csv", "column_mapping_key": "rows"}],
                "column_mappings": [{"table_key": "rows", "allow_extra_columns": False, "columns": [{
                    "canonical_name": "value", "label": "Value", "aliases": ["V"], "dtype": "float",
                    "required": False, "default": 0, "nullable": False,
                }]}],
                "parameters": [{"name": "threshold", "param_type": "float", "min_value": 0.5,
                                "max_value": 9, "default": 2.5},
                               {"name": "mode", "param_type": "enum", "choices": ["x", "y"]}],
            }},
        ],
        "model_slots": [{"slot": "weights", "sha256": "0" * 64, "filename": "model.bin"}],
        "output_artifacts": [{"name": "summary", "kind": "metric", "path_key": "total"}],
    }


def test_manifest_roundtrip_and_dependency_order(document):
    manifest = WorkflowManifest.model_validate(document)
    start, compute, end = manifest.topological_order()
    assert [start.id, compute.id, end.id] == ["start", "compute", "end"]
    form = start.typed_config()
    assert isinstance(form, InputFormConfig)
    mapping = form.column_mappings[0]
    assert form.inputs[0].column_mapping_key == mapping.table_key
    assert mapping.allow_extra_columns is False and mapping.columns[0].aliases == ["V"]
    assert mapping.columns[0].nullable is False and mapping.columns[0].dtype == "float"
    assert form.parameters[0].min_value == 0.5 and form.parameters[1].choices == ["x", "y"]
    assert compute.config["timeout_seconds"] == 60
    assert end.config["conservation_rules"][1]["tolerance"] == 1e-6
    assert WorkflowManifest.model_validate_json(manifest.model_dump_json()) == manifest


@pytest.mark.parametrize("kind", ["if_else", "loop", "iteration", "variable_assigner", "formula", "custom"])
def test_reject_unknown_node_types(kind):
    with pytest.raises(ValidationError):
        WorkflowNode(id="node", type=kind, config={})


def test_five_config_types(document):
    document["connector_slots"] = [{"slot": "remote"}]
    document["nodes"].extend([
        {"id": "semantic", "type": "llm_step", "config": {
            "model_slot": "weights", "output_schema": {"type": "object"}, "prompt_template": "prompts/item",
        }},
        {"id": "remote", "type": "http_step", "config": {
            "connector_slot": "remote", "path": "/records", "method": "POST", "idempotency_key_template": "{id}",
        }},
    ])
    assert {node.type for node in WorkflowManifest.model_validate(document).nodes} == set(NodeType)
    for node in document["nodes"][-2:]:
        with pytest.raises(ValidationError):
            WorkflowNode.model_validate(dict(node, config={}))


@pytest.mark.parametrize("with_gate", [False, True])
def test_artifacts_require_producing_step(document, with_gate):
    gate, _, form = document["nodes"]
    document["nodes"] = [form]
    if with_gate:
        gate["depends_on"] = [form["id"]]
        gate["config"]["source_step"] = form["id"]
        document["nodes"].append(gate)
    with pytest.raises(ValidationError, match="output_artifacts"):
        WorkflowManifest.model_validate(document)
    document["output_artifacts"] = []
    WorkflowManifest.model_validate(document)


@pytest.mark.parametrize(("index", "update", "error"), [
    (2, {"depends_on": ["end"]}, "cycle"),
    (1, {"depends_on": ["missing"]}, "invalid dependency"),
    (1, {"depends_on": ["compute"]}, "invalid dependency"),
    (0, {"id": "start"}, "duplicate node ID"),
    (0, {"config": {"source_step": "start"}}, "source_step"),
    (2, {"type": "python_step", "config": {"script": "steps/x.py"}}, "input_form"),
])
def test_reject_invalid_graph(document, index, update, error):
    document["nodes"][index].update(update)
    with pytest.raises(ValidationError, match=error):
        WorkflowManifest.model_validate(document)


def test_model_slots_must_exist_and_have_valid_digest(document):
    document["model_slots"][0]["sha256"] = "A" * 64
    with pytest.raises(ValidationError, match="SHA-256"):
        WorkflowManifest.model_validate(document)
    document["model_slots"].clear()
    with pytest.raises(ValidationError, match="unknown model slot"):
        WorkflowManifest.model_validate(document)


def test_reject_invalid_column_and_parameter_schemas(document):
    config = document["nodes"][2]["config"]
    columns = config["column_mappings"][0]["columns"]
    columns.append(dict(columns[0]))
    with pytest.raises(ValidationError, match="canonical_name"):
        WorkflowManifest.model_validate(document)
    columns.pop()
    config["parameters"][0]["max_value"] = "9"
    with pytest.raises(ValidationError, match="max_value"):
        WorkflowManifest.model_validate(document)


@pytest.mark.parametrize(("first_alias", "second_alias"), [("v", " v "), (" second ", "s"), ("f", "first")])
def test_column_names_and_aliases_cannot_identify_two_columns(first_alias, second_alias):
    with pytest.raises(ValidationError, match="alias"):
        ColumnMappingSchema(table_key="rows", columns=[
            {"canonical_name": "first", "aliases": [first_alias]},
            {"canonical_name": "second", "aliases": [second_alias]},
        ])


def test_aliases_are_case_sensitive_and_can_name_their_own_column():
    mapping = ColumnMappingSchema(table_key="rows", columns=[
        {"canonical_name": "first", "aliases": ["first", "V"]},
        {"canonical_name": "second", "aliases": ["v"]},
    ])
    assert len(mapping.columns) == 2


@pytest.mark.parametrize(("kind", "default", "constraints"), [
    ("int", True, {}), ("int", 1.0, {}), ("float", False, {}), ("float", "1", {}),
    ("bool", 1, {}), ("string", 3, {}), ("float", float("nan"), {}), ("int", 1, {"min_value": 2}),
    ("float", 3, {"max_value": 2.5}), ("string", "x", {"min_value": 0}),
    ("string", "x", {"choices": ["y"]}), ("enum", "x", {"choices": []}),
    ("enum", True, {"choices": [1]}), ("float", None, {"min_value": 2, "max_value": 1}),
    ("enum", {"enabled": 1}, {"choices": [{"enabled": True}]}),
    ("enum", [{"flags": [False]}], {"choices": [[{"flags": [0.0]}]]}),
])
def test_invalid_parameter_defaults_and_bounds(kind, default, constraints):
    with pytest.raises(ValidationError):
        ParameterSpec(name="param", param_type=kind, default=default, **constraints)


@pytest.mark.parametrize(("bound", "offset"), [("min_value", -1), ("max_value", 1)])
def test_exact_integer_parameter_bounds(bound, offset):
    limit = 2**53 + 1
    fields = {"name": "count", "param_type": "int", bound: limit, "default": limit}
    param = ParameterSpec.model_validate_json(json.dumps(fields))
    assert type(getattr(param, bound)) is int and getattr(param, bound) == limit
    with pytest.raises(ValidationError, match=bound):
        ParameterSpec.model_validate(dict(fields, default=limit + offset))
    with pytest.raises(ValidationError, match=bound):
        ParameterSpec.model_validate({**fields, bound: True})


@pytest.mark.parametrize(("kind", "choice", "bounds"), [
    ("int", "small", {}), ("int", True, {}), ("float", float("inf"), {}),
    ("string", None, {}), ("bool", 0, {}), ("int", 2**53, {"min_value": 2**53 + 1}),
    ("float", 1.5, {"max_value": 1}),
])
def test_invalid_typed_choice_without_default(kind, choice, bounds):
    with pytest.raises(ValidationError, match="choice"):
        ParameterSpec(name="param", param_type=kind, choices=[choice], **bounds)


def test_optional_nonnullable_column_requires_default():
    fields = dict(canonical_name="value", dtype="int", required=False, nullable=False)
    with pytest.raises(ValidationError, match="Optional non-nullable column must specify a non-null default"):
        ColumnSpec(**fields)
    assert ColumnSpec(**fields, default=0).default == 0


@pytest.mark.parametrize("kind", ["bool", "string", "enum"])
@pytest.mark.parametrize("bound", ["min_value", "max_value"])
def test_nonnumeric_parameter_rejects_bounds_without_default(kind, bound):
    with pytest.raises(ValidationError, match="bounds"):
        ParameterSpec(name="param", param_type=kind, choices=["a"], **{bound: 0})


@pytest.mark.parametrize("constraints", [{}, {"choices": []}])
def test_enum_requires_choices_even_without_default(constraints):
    with pytest.raises(ValidationError, match="choices"):
        ParameterSpec(name="param", param_type="enum", **constraints)


@pytest.mark.parametrize(("collection", "message"), [
    ("inputs", "duplicate input slot key"), ("parameters", "duplicate parameter name"),
    ("column_mappings", "duplicate column mapping table_key"),
])
def test_input_form_rejects_duplicate_identifiers(document, collection, message):
    items = document["nodes"][2]["config"][collection]
    items.append(dict(items[0]))
    with pytest.raises(ValidationError, match=message):
        WorkflowManifest.model_validate(document)


@pytest.mark.parametrize(("kind", "default", "constraints"), [
    ("float", 2, {"min_value": 2, "max_value": 2, "choices": [2.0]}),
    ("int", 0, {"max_value": 0}), ("float", 0.5, {}), ("bool", False, {}),
    ("string", "", {}), ("enum", "x", {"choices": ["x"]}), ("enum", None, {"choices": ["x"]}),
    ("enum", [{"flags": [True, 1]}], {"choices": [[{"flags": [True, 1.0]}]]}),
])
def test_valid_parameter_defaults(kind, default, constraints):
    param = ParameterSpec(name="param", param_type=kind, default=default, **constraints)
    assert param.default == default


@pytest.mark.parametrize("fields", [{}, {"field": None}, {"field": ""}, {"field": " \t "}, {"field": 1}])
def test_numeric_sum_requires_nonempty_field(fields):
    with pytest.raises(ValidationError, match="field"):
        ConservationRule(kind="numeric_sum", **fields)


@pytest.mark.parametrize("fields", [[], ["a"], ["a", "  "], ["a", 2], "ab"])
def test_invalid_input_product_fields(fields):
    with pytest.raises(ValidationError, match="input_product_fields"):
        ConservationRule(kind="numeric_sum", field="result", input_product_fields=fields)


def test_input_product_fields_only_on_numeric_sums():
    fields = [" a ", "b", "c"]
    rule = ConservationRule(kind="numeric_sum", field="result", input_product_fields=fields)
    assert rule.input_product_fields == ["a", "b", "c"]
    with pytest.raises(ValidationError, match="input_product_fields"):
        ConservationRule(kind="row_count", input_product_fields=fields)


def test_trimmed_manifest_fields():
    assert ColumnSpec(canonical_name=" value ").canonical_name == "value"
    assert ConservationRule(kind="numeric_sum", field=" amount ").field == "amount"
    artifact = OutputArtifactSpec(name=" Report ", kind="report", path_key=" file\t")
    assert (artifact.name, artifact.path_key) == ("Report", "file")


@pytest.mark.parametrize("name", ["", " \t ", 2])
def test_column_name_requires_nonempty_string(name):
    with pytest.raises(ValidationError, match="canonical_name"):
        ColumnSpec(canonical_name=name)


@pytest.mark.parametrize(("dtype", "value"), [
    ("int", "1"), ("float", "1"), ("bool", "true"), ("int", True), ("float", False),
    ("bool", 0), ("int", 1.5), ("string", 2), ("datetime", "invalid"), ("float", float("inf")),
])
def test_column_default_must_match_dtype(dtype, value):
    with pytest.raises(ValidationError, match="default"):
        ColumnSpec(canonical_name="value", dtype=dtype, default=value)


@pytest.mark.parametrize(("dtype", "value"), [
    ("float", 2), ("float", 0.5), ("int", 0), ("bool", False), ("string", "ok"),
    ("datetime", "2026-01-01T00:00:00Z"), ("any", {"keys": [1, None]}), ("int", None),
])
def test_column_accepts_valid_default(dtype, value):
    column = ColumnSpec(canonical_name="value", dtype=dtype, default=value)
    assert type(column.default) is type(value) and column.default == value


def test_input_form_requires_each_mapping_to_have_an_input():
    mappings = [{"table_key": key, "columns": []} for key in ("first", "layout")]
    inputs = [{"key": "first", "kind": "csv"}, {"key": "second", "kind": "csv", "column_mapping_key": "layout"}]
    InputFormConfig(inputs=inputs, column_mappings=mappings)
    with pytest.raises(ValidationError, match="unreferenced.*layout"):
        InputFormConfig(inputs=inputs[:1], column_mappings=mappings)
    with pytest.raises(ValidationError, match="unreferenced.*first"):
        InputFormConfig(inputs=[dict(inputs[0], column_mapping_key="layout")], column_mappings=mappings)


@pytest.mark.parametrize("key", ["name", "path_key"])
@pytest.mark.parametrize("blank", ["", " \t "])
def test_artifact_identifiers_cannot_be_blank(key, blank):
    artifact = {"name": "Report", "path_key": "file", "kind": "report"}
    artifact[key] = blank
    with pytest.raises(ValidationError, match=key):
        OutputArtifactSpec.model_validate(artifact)


@pytest.mark.parametrize("config", [
    {"script": "steps/run.py", "timeout_seconds": 0},
    {"script": "steps/run.py", "timeout_seconds": 301},
    {"script": "steps/run.py", "timeout_seconds": True},
    {"script": "steps/run.py", "timeout_second": 60},
])
def test_strict_node_config(config):
    with pytest.raises(ValidationError):
        WorkflowNode(id="compute", type="python_step", config=config)


@pytest.mark.parametrize("script", [
    "../run.py", "steps/../run.py", r"steps\..\run.py", "/steps/a.py",
    r"C:\steps\a.py", r"\\host\steps\a.py", "run.py", "steps", "steps/C:/a.py",
])
def test_script_must_be_inside_steps(script):
    with pytest.raises(ValidationError, match="script"):
        WorkflowNode(id="compute", type="python_step", config={"script": script})


@pytest.mark.parametrize("path", [
    "item", "prompts", "prompts/", "steps/item", "/prompts/item", "../prompts/item",
    "prompts/nested/../item", r"prompts\..\item", r"C:\prompts\item", r"\\host\prompts\item", "prompts/C:item",
])
def test_prompt_template_must_be_inside_prompts(path):
    with pytest.raises(ValidationError, match="prompt_template"):
        WorkflowNode(id="semantic", type="llm_step", config={
            "prompt_template": path, "model_slot": "weights", "output_schema": {},
        })


def test_empty_prompt_template_is_allowed():
    node = WorkflowNode(id="semantic", type="llm_step", config={
        "prompt_template": "", "model_slot": "weights", "output_schema": {},
    })
    assert node.config["prompt_template"] == ""


@pytest.fixture
def package(tmp_path, document):
    root = tmp_path / "sample.lilies"
    root.mkdir()
    (root / "manifest.json").write_text(json.dumps(document), encoding="utf-8")
    return root


def test_load_package_checks_actual_script(package):
    script = package / "steps/nested/run.py"
    script.parent.mkdir(parents=True)
    with pytest.raises(FileNotFoundError):
        load_package(package)
    script.mkdir()
    with pytest.raises(ValueError, match="script file"):
        load_package(package)
    script.rmdir()
    script.write_text("pass\n", encoding="utf-8")
    loaded = load_package(package)
    assert loaded.package_dir == package.resolve() and loaded.manifest.package_id == "sample"
    (package / "manifest.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_package(package)


def link_directory(link, target):
    if os.name == "nt":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("link_steps_directory", [True, False])
def test_load_package_rejects_link_escape(package, tmp_path, link_steps_directory):
    steps = package / "steps"
    if link_steps_directory:
        link = steps
        target = tmp_path / "external"
        script = target / "nested/run.py"
    else:
        steps.mkdir()
        link = steps / "nested"
        target = package / "elsewhere"
        script = target / "run.py"
    script.parent.mkdir(parents=True)
    script.write_text("pass\n", encoding="utf-8")
    link_directory(link, target)
    with pytest.raises(ValueError, match="outside"):
        load_package(package)


@pytest.fixture
def prompt_package(package, document):
    document["nodes"] = [document["nodes"][2], {
        "id": "semantic", "type": "llm_step",
        "config": {"prompt_template": r"prompts\nested\item", "output_schema": {}, "model_slot": "weights"},
    }]
    (package / "manifest.json").write_text(json.dumps(document), encoding="utf-8")
    return package


def test_load_optional_prompt_template(prompt_package):
    path = "prompts/nested/item"
    assert load_package(prompt_package).manifest.nodes[-1].config["prompt_template"] == path
    template = prompt_package / path
    template.parent.mkdir(parents=True)
    template.mkdir()
    with pytest.raises(ValueError, match="template file"):
        load_package(prompt_package)
    template.rmdir()
    template.write_text("template", encoding="utf-8")
    assert load_package(prompt_package).manifest.nodes[-1].config["prompt_template"] == path


@pytest.mark.parametrize("link_root", [True, False])
def test_load_package_rejects_prompt_link_escape(prompt_package, tmp_path, link_root):
    prompts = prompt_package / "prompts"
    if link_root:
        target = tmp_path / "external"
        link = prompts
        template = target / "nested/item"
    else:
        prompts.mkdir()
        target = prompt_package / "elsewhere"
        link = prompts / "nested"
        template = target / "item"
    template.parent.mkdir(parents=True)
    template.write_text("template", encoding="utf-8")
    link_directory(link, target)
    with pytest.raises(ValueError, match="outside"):
        load_package(prompt_package)
    template.unlink()
    with pytest.raises(ValueError, match="outside"):
        load_package(prompt_package)
