from __future__ import annotations

import hashlib
import json
import os
import sqlite3
from datetime import datetime
from pathlib import Path

import pytest

from lilies.environment import ConnectorBinding
from lilies.model_host import ModelUnavailableError
from lilies.runner import ConservationAssertionError, ConservationFailureError, RunRequest, WorkflowInputError, WorkflowRunner
from lilies.sandbox import SandboxConfig, SandboxMode


ASSET = b"sample asset"
SCRIPT = """
from pathlib import Path
import json

def main(ctx):
    rows = ctx["inputs"]["table"]
    assert ctx["upstream_outputs"]["form"]["inputs"]["table"] == rows
    assert Path(ctx["blobs"]["lookup"]).read_bytes() == b"sample asset"
    if ctx["input_paths"]:
        assert Path(ctx["input_paths"]["table"]).is_file()
    for row in rows:
        row["flag"] = not isinstance(row["value"], (int, float)) or row["value"] < ctx["params"]["minimum"]
        row["why"] = "review" if row["value"] is not None else ""
    path = Path(ctx["output_dir"]) / "report.json"
    path.write_text(json.dumps(rows), encoding="utf-8")
    return {"records": rows, "report": str(path), "expected_total_rows": len(rows)}
"""


def make_package(root: Path):
    package = root / "sample.lilies"
    steps = package / "steps"
    steps.mkdir(parents=True)
    (steps / "compute.py").write_text(SCRIPT, encoding="utf-8")
    form = dict(inputs=[dict(key="table", kind="csv", column_mapping_key="layout")],
                column_mappings=[dict(table_key="layout", allow_extra_columns=False, columns=[
                    dict(canonical_name="value", aliases=["v"], dtype="float", nullable=False),
                    dict(canonical_name="name", aliases=["n", "alias"], dtype="string"),
                    dict(canonical_name="units", dtype="int", required=False, default=1),
                ])],
                parameters=[dict(name="minimum", param_type="float", default=1, min_value=0, max_value=5)])
    document = dict(package_id="demo", name="Demo", version="1", nodes=[
        dict(id="finish", type="gate_step", depends_on=["compute"], config=dict(
            source_step="compute", quarantine_flag_field="flag", quarantine_reason_field="why",
            editable_columns=["value"], conservation_rules=[dict(kind="row_count"), dict(kind="numeric_sum", field="units")])),
        dict(id="compute", type="python_step", depends_on=["form"], config=dict(
            script="steps/compute.py", required_blobs={"lookup": "asset"}, output_keys=["records", "report"])),
        dict(id="form", type="input_form", config=form),
    ], model_slots=[dict(slot="asset", sha256=hashlib.sha256(ASSET).hexdigest(), filename="sample.bin")],
        output_artifacts=[dict(name="Report", kind="json", path_key="report")])
    save_manifest(package, document)
    return package, document


def save_manifest(package, document):
    (package / "manifest.json").write_text(json.dumps(document), encoding="utf-8")


def unbound_node():
    return dict(id="unbound", type="llm_step", depends_on=["form"],
                config=dict(prompt_template="", output_schema={}, model_slot="asset"))


@pytest.fixture
def setup_run(tmp_path):
    runner = WorkflowRunner.from_data_dir(tmp_path / "data", SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
    runner.blob_store.ingest_bytes(ASSET)
    package, document = make_package(tmp_path)
    return runner, package, document


def test_real_run_and_committed_event_stream(setup_run, tmp_path):
    runner, package, _ = setup_run
    table = tmp_path / "table.csv"
    table.write_text("renamed,value,v,n,alias,extra\n2,0,0,one,no,x\nbad,9,9,two,no,x\n,9,9,three,no,x\n",
                     encoding="utf-8-sig")
    observed = []
    snapshots = []

    def observe(event):
        observed.append(event)
        snapshots.append(runner.db.get_step_events(event["run_id"]))

    result = runner.run(RunRequest(package_dir=package, inputs={"table": table}, params={"minimum": 2},
                                   column_mappings={"layout": {"renamed": "value"}}), on_event=observe)
    assert observed == result.events == runner.db.get_step_events(result.run_id)
    assert all(snapshot == observed[:i] for i, snapshot in enumerate(snapshots, start=1))
    order = ["form", "compute", "finish"]
    assert [(e["node_id"], e["status"]) for e in observed] == (
        [(node, "queued") for node in order] + [(node, status) for node in order for status in ("running", "completed")])
    assert all(datetime.fromisoformat(e["timestamp"]).tzinfo for e in observed)
    end = observed[-1]
    assert (end["rows_in"], end["rows_out"], end["rows_quarantined"]) == (3, 1, 2)
    assert all(e["duration_ms"] >= 0 for e in observed if e["status"] == "completed")
    assert result.status == "completed" and result.executor_mode is SandboxMode.SUBPROCESS_DEV
    assert result.summary["passed_count"] == 1 and result.quarantine_count == result.summary["quarantined_count"] == 2
    assert result.summary["conservation_passed"] and result.summary == runner.db.get_run(result.run_id)["summary"]
    assert list(result.summary["nodes"]) == order
    artifact, = result.artifacts
    path = Path(artifact["file_path"])
    assert path.is_relative_to(runner.runs_root / result.run_id)
    content = path.read_bytes()
    assert artifact["sha256"] == hashlib.sha256(content).hexdigest() and artifact["size_bytes"] == len(content)
    rows = json.loads(content)
    assert [(r["value"], r["name"], r["units"]) for r in rows] == [(2.0, "one", 1), ("bad", "two", 1), (None, "three", 1)]
    assert all(set(r) == {"value", "name", "units", "flag", "why"} for r in rows)
    rejected = runner.db.get_quarantine_rows(result.run_id)
    assert [(r["row_index"], r["reason"], r["raw_row"]) for r in rejected] == [(1, "review", rows[1]), (2, "unspecified", rows[2])]
    assert all(r["editable_columns"] == ["value"] for r in rejected)


@pytest.mark.parametrize("kind", ["xlsx", "json", "records"])
def test_formats_defaults_and_extra_columns(setup_run, tmp_path, kind):
    runner, package, doc = setup_run
    form = doc["nodes"][-1]["config"]
    form["inputs"][0] = dict(key="table", kind=kind)
    form["column_mappings"][0].update(table_key="table", allow_extra_columns=True)
    save_manifest(package, doc)
    row = {"value": 4, "v": 0, "n": "demo", "extra": 42, "units": None}
    if kind == "xlsx":
        from openpyxl import Workbook
        book = Workbook()
        book.active.append(list(row))
        book.active.append(list(row.values()))
        value = tmp_path / "source.xlsx"
        book.save(value)
        book.close()
    elif kind == "json":
        value = tmp_path / "source.json"
        value.write_text(json.dumps([row]), encoding="utf-8-sig")
    else:
        value = [{**row, "units": float("nan")}]
    result = runner.run(RunRequest(package_dir=package, inputs={"table": value}))
    assert result.summary["passed_count"] == 1
    output, = json.loads(Path(result.artifacts[0]["file_path"]).read_bytes())
    assert output["value"] == 4 and output["extra"] == 42 and output["units"] is None


@pytest.mark.parametrize(("inputs", "params", "message"), [
    ({}, {}, "required input"), ({"table": [{"name": "a"}]}, {}, "required column"),
    ({"table": [{"value": 2, "name": "a"}]}, {"minimum": 6}, "max_value"),
    ({"table": [{"value": 2, "name": "a"}]}, {"minimum": -1}, "min_value"),
    ({"table": [{"value": 2, "name": "a"}]}, {"minimum": True}, "param_type"),
    ({"table": [{"value": 2, "name": "a"}]}, {"minimum": "1"}, "param_type"),
])
def test_invalid_input_fails_node_and_run(setup_run, inputs, params, message):
    runner, package, _ = setup_run
    with pytest.raises(WorkflowInputError, match=message):
        runner.run(RunRequest(run_id="invalid", package_dir=package, inputs=inputs, params=params))
    assert runner.db.get_run("invalid")["status"] == "failed"
    last = runner.db.get_step_events("invalid")[-1]
    assert (last["node_id"], last["status"]) == ("form", "failed")


@pytest.mark.parametrize("indirection", ["parent", "link"])
def test_input_path_is_checked_before_reading(setup_run, tmp_path, indirection):
    runner, package, _ = setup_run
    directory = tmp_path / "inputs"
    directory.mkdir()
    table = directory / "table.csv"
    table.write_text("v,n\n4,ok\n", encoding="utf-8")
    if indirection == "parent":
        path = directory / ".." / "inputs" / table.name
        message = "parent traversal"
    else:
        link = tmp_path / "linked"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(directory), str(link))
        else:
            link.symlink_to(directory, target_is_directory=True)
        path = link / table.name
        message = "redirected mount path"
    with pytest.raises(ValueError, match=message):
        runner.run(RunRequest(run_id="unsafe", package_dir=package, inputs={"table": path}))
    last = runner.db.get_step_events("unsafe")[-1]
    assert (last["node_id"], last["status"]) == ("form", "failed")


def test_relative_input_path_reaches_step(setup_run, tmp_path, monkeypatch):
    runner, package, _ = setup_run
    monkeypatch.chdir(tmp_path)
    Path("table.csv").write_text("v,n\n4,ok\n", encoding="utf-8")
    result = runner.run(RunRequest(package_dir=package, inputs={"table": "table.csv"}))
    assert result.summary["passed_count"] == 1


@pytest.mark.parametrize("use_default", [False, True], ids=["output-dir", "runs-root"])
@pytest.mark.parametrize("indirection", ["parent", "linked-root", "linked-ancestor"])
def test_output_path_is_checked_before_creation(setup_run, tmp_path, use_default, indirection):
    runner, package, _ = setup_run
    target = tmp_path / "target"
    target.mkdir()
    if indirection == "parent":
        path = target / ".." / "target" / "new"
    else:
        link = tmp_path / "link"
        if os.name == "nt":
            import _winapi
            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
        path = link if indirection == "linked-root" else link / "new"
    if use_default:
        runner.runs_root = path
    with pytest.raises(WorkflowInputError, match="output path"):
        runner.run(RunRequest(package_dir=package, inputs={}, output_dir=None if use_default else path))
    assert list(target.iterdir()) == []


@pytest.mark.parametrize(("params", "message"), [
    ({}, "required parameter"), ({"pick": 1}, "choices"), ({"pick": {"flags": [1]}}, "choices"),
])
def test_required_enum_parameter(setup_run, params, message):
    runner, package, doc = setup_run
    doc["nodes"][-1]["config"]["parameters"].append(
        dict(name="pick", param_type="enum", required=True, choices=[True, {"flags": [True]}]))
    save_manifest(package, doc)
    with pytest.raises(WorkflowInputError, match=message):
        runner.run(RunRequest(package_dir=package, inputs={"table": [{"v": 2, "n": "ok"}]}, params=params))


@pytest.mark.parametrize(("original", "replacement", "message"), [
    ('"records": rows', '"records": rows[:-1]', "row_count"),
    ('"expected_total_rows": len(rows)', '"expected_total_rows": True', "row_count"),
    ('"records": rows', '"records": [dict(row, units="invalid") for row in rows]', "numeric_sum"),
    ('"records": rows, "report": str(path), "expected_total_rows": len(rows)',
     '"records": [], "report": str(path)', "row_count"),
    ('"records": rows', '"records": [dict(row, units=2) for row in rows]', "numeric_sum"),
    ('"records": rows', '"records": rows, "expected_numeric_sums": {"units": 2}', "numeric_sum"),
    ('"records": rows', '"records": rows, "expected_numeric_sums": {"units": True}', "numeric_sum"),
])
def test_gate_rejects_invalid_totals(setup_run, original, replacement, message):
    runner, package, _ = setup_run
    script = package / "steps/compute.py"
    script.write_text(SCRIPT.replace(original, replacement), encoding="utf-8")
    with pytest.raises(ConservationAssertionError, match=message):
        runner.run(RunRequest(run_id="mismatch", package_dir=package, inputs={"table": [{"v": 4, "n": "ok"}]}))
    record = runner.db.get_run("mismatch")
    assert record["status"] == "failed" and message in record["error_message"]
    last = runner.db.get_step_events("mismatch")[-1]
    assert (last["node_id"], last["status"]) == ("finish", "failed")
    assert runner.db.get_quarantine_rows("mismatch") == []


@pytest.mark.parametrize(("change", "message"), [
    ('rows[1]["value"] = "other"', "numeric_sum"),
    ('rows[0]["value"] = 0', "numeric_sum mismatch"),
    ('rows[1]["flag"] = False', "numeric_sum"),
])
def test_malformed_input_must_be_accounted_for_in_quarantine(setup_run, change, message):
    runner, package, doc = setup_run
    doc["nodes"][0]["config"]["conservation_rules"].append(dict(kind="numeric_sum", field="value"))
    save_manifest(package, doc)
    (package / "steps/compute.py").write_text(SCRIPT.replace("    path =", f"    {change}\n    path ="),
                                              encoding="utf-8")
    with pytest.raises(ConservationAssertionError, match=message):
        runner.run(RunRequest(package_dir=package, inputs={"table": [{"v": 4, "n": "ok"}, {"v": "bad", "n": "x"}]}))


@pytest.mark.parametrize("matching_key", [False, True], ids=["first-input", "named-input"])
def test_gate_uses_primary_or_matching_input_table(setup_run, matching_key):
    runner, package, doc = setup_run
    gate, compute, form = doc["nodes"]
    slots = form["config"]["inputs"]
    slots.insert(0 if matching_key else 1, {"key": "lookup", "kind": "records"})
    key = "table" if matching_key else "records"
    gate["config"]["records_key"] = key
    compute["config"]["output_keys"] = [key, "report"]
    save_manifest(package, doc)
    script = SCRIPT.replace(', "expected_total_rows": len(rows)', "").replace('"records": rows', f'"{key}": rows')
    (package / "steps/compute.py").write_text(script, encoding="utf-8")
    inputs = {"lookup": [{"units": 90}, {"units": 10}], "table": [{"v": 2, "n": "ok"}]}
    result = runner.run(RunRequest(package_dir=package, inputs=inputs))
    assert result.summary["passed_count"] == 1


def test_row_count_requires_measured_input_even_for_empty_output(setup_run):
    runner, package, doc = setup_run
    gate, compute, form = doc["nodes"]
    form["config"] = {}
    compute["config"] = {"script": "steps/compute.py"}
    gate["config"]["conservation_rules"] = [{"kind": "row_count"}]
    save_manifest(package, doc)
    (package / "steps/compute.py").write_text(
        'def main(ctx): return {"records": [], "expected_total_rows": 0}', encoding="utf-8")
    with pytest.raises(ConservationAssertionError, match="row_count rule requires a measured upstream input baseline"):
        runner.run(RunRequest(package_dir=package, inputs={}))


def test_deleted_run_during_failure_recording_preserves_original_error(setup_run, monkeypatch):
    runner, package, _ = setup_run
    append = runner.db.append_step_event

    def append_event(run_id, node_id, node_type, status, **metrics):
        if status == "failed":
            runner.db.delete_run(run_id)
            raise KeyError(run_id)
        return append(run_id, node_id, node_type, status, **metrics)

    monkeypatch.setattr(runner.db, "append_step_event", append_event)
    with pytest.raises(WorkflowInputError, match="missing required input 'table'") as error:
        runner.run(RunRequest(run_id="deleted", package_dir=package, inputs={}))
    assert error.value.run_id == "deleted"
    assert runner.db.get_run("deleted") is None


def test_self_reported_row_count_cannot_hide_dropped_row(setup_run):
    runner, package, _ = setup_run
    script = SCRIPT.replace('"records": rows', '"records": rows[:1]').replace('"expected_total_rows": len(rows)',
                                                                            '"expected_total_rows": 1')
    (package / "steps/compute.py").write_text(script, encoding="utf-8")
    with pytest.raises(ConservationAssertionError, match="row_count expected 2, received 1"):
        runner.run(RunRequest(package_dir=package, inputs={"table": [{"v": 2, "n": "a"}, {"v": 3, "n": "b"}]}))


@pytest.mark.parametrize("result_rows,rule", [
    ("[dict(rows[0]), dict(rows[0])]", "row_count"),
    ("[dict(rows[0]), dict(rows[0])]", "numeric_sum"),
    ("[dict(name=row['name'], units=5, _source_row_index=0) for row in rows]", "row_count"),
    ("[dict(name=row['name'], units=5, _source_row_index=-1) for row in rows]", "row_count"),
    ("[rows[0], dict(rows[1], _source_row_index=2)]", "numeric_sum"),
    ("[rows[0], dict(rows[1], _source_row_index=False)]", "row_count"),
])
def test_gate_checks_source_identity_even_for_equal_amounts(setup_run, result_rows, rule):
    runner, package, doc = setup_run
    rules = doc["nodes"][0]["config"]["conservation_rules"]
    rules[:] = [r for r in rules if r["kind"] == rule]
    save_manifest(package, doc)
    (package / "steps/compute.py").write_text(
        SCRIPT.replace('"records": rows', f'"records": {result_rows}'), encoding="utf-8")
    inputs = {"table": [{"v": 5, "units": 5, "n": name} for name in ("A", "B")]}
    with pytest.raises(ConservationFailureError):
        runner.run(RunRequest(run_id="lineage", package_dir=package, inputs=inputs))
    last = runner.db.get_step_events("lineage")[-1]
    assert (last["node_id"], last["status"]) == ("finish", "failed")


@pytest.mark.parametrize("inputs,output", [
    ([dict(id="A", x=1, y=10), dict(id="B", x=2, y=20)],
     [dict(id="A", x=1, y=10), dict(id="B", x=1, y=10)]),
    ([dict(x=1, y=10), dict(x=2, y=20)], [dict(x=3, y=10), dict(x=1, y=20)]),
])
def test_gate_allows_rebuilt_rows_with_declared_indices(setup_run, inputs, output):
    runner, package, doc = setup_run
    gate, compute, form = doc["nodes"]
    form["config"] = {"inputs": [{"key": "table", "kind": "records"}]}
    gate["config"] = dict(source_step="compute", conservation_rules=[dict(kind="row_count")])
    compute["config"] = {"script": "steps/compute.py"}
    doc["output_artifacts"] = []
    save_manifest(package, doc)
    rows = [dict(row, _source_row_index=i) for i, row in enumerate(output)]
    (package / "steps/compute.py").write_text(f"def main(ctx):\n    return {{'records': {rows!r}}}\n")
    request = RunRequest(package_dir=package, inputs={"table": inputs})
    assert runner.run(request).status == "completed"


def test_gate_allows_editable_write_key(setup_run, tmp_path):
    field = "batch"
    runner, package, doc = setup_run
    gate, compute, form = doc["nodes"]
    form["config"] = {"inputs": [{"key": "table", "kind": "records"}]}
    gate["config"] = dict(source_step="compute", conservation_rules=[dict(kind="row_count")],
                          editable_columns=[field])
    compute["config"] = {"script": "steps/compute.py"}
    (package / "steps/compute.py").write_text(
        "def main(ctx):\n    rows = ctx['inputs']['table']\n"
        f"    rows[1][{field!r}] = 'changed'\n    return dict(records=rows)\n")
    doc.update(output_artifacts=[], connector_slots=[{"slot": "remote", "required_methods": ["POST"]}])
    doc["nodes"].append(dict(id="send", type="http_step", depends_on=["finish"], config=dict(
        connector_slot="remote", method="POST", path="/write", source_step="finish", records_key="passed_rows",
        operation_key_fields=["series"], idempotency_key_template="item:{row.batch}")))
    save_manifest(package, doc)
    runner.environment.bind_connector(ConnectorBinding(
        slot_name="remote", base_url="http://localhost", allowed_methods=["POST"], allowed_path_prefixes=["/write"],
        transport_mode="mock", mock_state_path=str(tmp_path / "writes.json")))
    request = RunRequest(package_dir=package, inputs={"table": [dict(id=i, batch=i, series=i) for i in (1, 2)]})
    assert runner.run(request).status == "completed"


@pytest.mark.parametrize("output", [
    "[dict(row, _source_row_index=i, value=0, adjusted=True) for i, row in enumerate(rows)]",
    "[dict(units=sum(row['units'] for row in rows))]",
])
def test_numeric_sum_allows_edited_rows_and_aggregation(setup_run, output):
    runner, package, doc = setup_run
    doc["nodes"][0]["config"]["conservation_rules"] = [dict(kind="numeric_sum", field="units")]
    save_manifest(package, doc)
    (package / "steps/compute.py").write_text(SCRIPT.replace('"records": rows', f'"records": {output}'))
    inputs = {"table": [{"v": 1, "units": 5, "n": name} for name in ("A", "B")]}
    assert runner.run(RunRequest(package_dir=package, inputs=inputs)).summary["conservation_passed"]


@pytest.mark.parametrize("via_get", [False, True], ids=["form", "get"])
@pytest.mark.parametrize("states", [("raw", "raw"), ("open", "pending")], ids=["shared-state", "distinct-states"])
@pytest.mark.parametrize("output,expected_indices", [
    pytest.param("dict(records=[dict(a), dict(a)])", None, id="copied-twice"),
    pytest.param("dict(records=[dict(id=r['id'], group=a['group'], amount=r['amount'], state='scored', _source_row_index=i)"
                 " for i, r in ((1, b), (0, a))])", [1, 0], id="rebuilt-with-valid-edits"),
    pytest.param("dict(records=[dict(id=r['id'], amount=r['amount']) for r in (b, a)])", [None, None], id="reordered"),
])
def test_gate_checks_source_indices_before_write(setup_run, tmp_path, via_get, states, output, expected_indices):
    runner, package, doc = setup_run
    gate, compute, form = doc["nodes"]
    rows = [{"id": i + 1, "group": i, "amount": 5, "state": state} for i, state in enumerate(states)]
    state = tmp_path / "remote.json"
    state.write_text(json.dumps({"responses": {"GET /items": {"items": rows}}}))
    runner.environment.bind_connector(ConnectorBinding(
        slot_name="remote", base_url="http://localhost", allowed_methods=["GET", "POST"],
        allowed_path_prefixes=["/items", "/write"], transport_mode="mock", mock_state_path=str(state)))
    doc.update(output_artifacts=[], connector_slots=[{"slot": "remote"}])
    form["config"] = {} if via_get else {"inputs": [{"key": "items", "kind": "records"}]}
    source = 'ctx["inputs"]["items"]'
    if via_get:
        doc["nodes"].append(dict(id="read", type="http_step", depends_on=["form"], config=dict(
            connector_slot="remote", method="GET", path="/items")))
        compute["depends_on"] = ["read"]
        source = 'ctx["upstream_outputs"]["read"]["items"]'
    compute["config"] = {"script": "steps/compute.py"}
    (package / "steps/compute.py").write_text(
        f"def main(ctx):\n    a, b = {source}\n    return {output}\n")
    gate["config"]["conservation_rules"] = [{"kind": "row_count"}, {"kind": "numeric_sum", "field": "amount"}]
    doc["nodes"].append(dict(id="send", type="http_step", depends_on=["finish"], config=dict(
        connector_slot="remote", method="POST", path="/write", source_step="finish", records_key="passed_rows")))
    save_manifest(package, doc)
    request = RunRequest(run_id="coverage", package_dir=package, inputs={} if via_get else {"items": rows})
    if expected_indices is not None:
        assert runner.run(request).status == "completed"
        saved = runner.db.checkpoints("coverage")["finish"]["context"]
        assert saved["source_indices"]["passed_rows"] == expected_indices
        assert json.loads(state.read_bytes())["counts"]["POST /write"] == 2
    else:
        with pytest.raises(ConservationFailureError, match="row_count"):
            runner.run(request)
        last = runner.db.get_step_events("coverage")[-1]
        assert (last["node_id"], last["status"]) == ("finish", "failed")
        assert "POST /write" not in json.loads(state.read_bytes()).get("counts", {})


def test_declared_source_indices_survive_a_later_projection(setup_run):
    runner, package, doc = setup_run
    gate, compute, form = doc["nodes"]
    form["config"] = {"inputs": [{"key": "items", "kind": "records"}]}
    compute["config"] = {"script": "steps/compute.py"}
    (package / "steps/compute.py").write_text(
        "def main(ctx):\n    a, b = ctx['inputs']['items']\n"
        "    return dict(records=[dict(id=row['id'], state='scored', amount=5, _source_row_index=i)\n"
        "                         for i, row in ((1, b), (0, a))])\n")
    (package / "steps/project.py").write_text(
        "def main(ctx):\n    rows = ctx['upstream_outputs']['compute']['records']\n"
        "    return dict(records=[{k: v for k, v in dict(r).items() if k == 'amount'} for r in rows])\n")
    doc["nodes"].append(dict(id="project", type="python_step", depends_on=["compute"],
                             config=dict(script="steps/project.py")))
    doc["output_artifacts"] = []
    gate["depends_on"] = ["project"]
    gate["config"] = dict(source_step="project", conservation_rules=[dict(kind="row_count")])
    save_manifest(package, doc)
    request = RunRequest(run_id="chain", package_dir=package,
                         inputs={"items": [dict(id=k, amount=5, state="raw") for k in ("A", "B")]})
    runner.run(request)
    assert runner.db.checkpoints("chain")["finish"]["context"]["source_indices"]["passed_rows"] == [1, 0]


@pytest.mark.parametrize(("fields", "expected_error"), [
    (["value", "units"], r"numeric_sum mismatch for 'amount': expected 19(?:\.0+)?, received 0"),
    (["value", "absent"], "requires a measured upstream input"),
    (None, "requires a measured upstream input"),
])
def test_derived_total_requires_independent_input_measurement(setup_run, fields, expected_error):
    runner, package, doc = setup_run
    rule = dict(kind="numeric_sum", field="amount", input_product_fields=fields)
    doc["nodes"][0]["config"]["conservation_rules"].append(rule)
    save_manifest(package, doc)
    script = SCRIPT.replace('"records": rows', '"records": [dict(row, amount=0) for row in rows], '
                            '"expected_numeric_sums": {"amount": 0}')
    (package / "steps/compute.py").write_text(script, encoding="utf-8")
    inputs = {"table": [{"v": 2, "units": 2, "n": "a"}, {"v": 5, "units": 3, "n": "b"}]}
    with pytest.raises(ConservationAssertionError, match=expected_error):
        runner.run(RunRequest(package_dir=package, inputs=inputs))


def test_unbound_llm_step(setup_run):
    runner, package, doc = setup_run
    doc["nodes"] = [doc["nodes"][-1], unbound_node()]
    save_manifest(package, doc)
    with pytest.raises(ModelUnavailableError, match="unbound model_slot"):
        runner.run(RunRequest(package_dir=package, run_id="unbound", inputs={"table": [{"v": 1, "n": "ok"}]}))
    assert runner.db.get_run("unbound")["status"] == "failed"
    assert runner.db.get_step_events("unbound")[-1]["node_id"] == "unbound"


def test_output_isolation_and_repeat_run_id(setup_run, tmp_path):
    runner, package, _ = setup_run
    request = RunRequest(package_dir=package, inputs={"table": [{"v": 2, "n": "ok"}]},
                         output_dir=tmp_path / "export", run_id="known")
    with pytest.raises(WorkflowInputError, match="run_id"):
        runner.run(request.model_copy(update={"run_id": "../escape"}))
    result = runner.run(request)
    with pytest.raises(sqlite3.IntegrityError):
        runner.run(request)
    assert runner.db.get_run("known")["status"] == "completed"
    assert Path(result.artifacts[0]["file_path"]).is_relative_to(tmp_path / "export/known")
    script = package / "steps/compute.py"
    script.write_text(SCRIPT.replace('"report": str(path)', '"report": str(Path(__file__).resolve())'), encoding="utf-8")
    with pytest.raises(ValueError, match="node output directory"):
        runner.run(request.model_copy(update={"run_id": "other"}))
    assert runner.db.get_artifacts("other") == []


def test_header_only_csv_keeps_schema(setup_run, tmp_path):
    runner, package, _ = setup_run
    table = tmp_path / "empty.csv"
    table.write_text("value,name\n", encoding="utf-8-sig")
    result = runner.run(RunRequest(package_dir=package, inputs={"table": table}))
    assert result.summary["passed_count"] == result.quarantine_count == 0
    assert result.summary["nodes"]["finish"]["rows_in"] == 0
    assert json.loads(Path(result.artifacts[0]["file_path"]).read_bytes()) == []


def test_surplus_csv_cells_only_quarantine_the_affected_row(setup_run, tmp_path):
    runner, package, _ = setup_run
    table = tmp_path / "batch.csv"
    table.write_text('v,n,_extra_cells,units\n2,"a,b",first\n3,b,second,2,x,y\n4,c,third,\n', encoding="utf-8")
    result = runner.run(RunRequest(package_dir=package, inputs={"table": table}))
    assert (result.summary["passed_count"], result.quarantine_count) == (2, 1)
    rows = json.loads(Path(result.artifacts[0]["file_path"]).read_bytes())
    assert [(r["value"], r["name"], r["units"]) for r in rows] == [(2, "a,b", 1), (None, None, None), (4, "c", None)]
    entry, = runner.db.get_quarantine_rows(result.run_id)
    assert entry["row_index"] == 1
    raw = entry["raw_row"]
    assert raw["_malformed_row"] is True and raw["_extra_cells"] == ["x", "y"]
    assert raw["_raw_cells"] == {"v": "3", "n": "b", "_extra_cells": "second", "units": "2"}


def test_missing_declared_artifact_fails_run_even_if_another_was_produced(setup_run):
    runner, package, doc = setup_run
    doc["output_artifacts"].append(dict(name="Report", kind="json", path_key="missing_file"))
    save_manifest(package, doc)
    with pytest.raises(ValueError, match="missing declared output artifacts.*missing_file"):
        runner.run(RunRequest(package_dir=package, run_id="partial", inputs={"table": [{"v": 1, "n": "a"}]}))
    assert runner.db.get_run("partial")["status"] == "failed"


def test_summary_counts_only_last_gate(setup_run):
    runner, package, doc = setup_run
    doc["nodes"].append(dict(id="terminal", type="gate_step", depends_on=["finish"],
                             config=dict(source_step="finish")))
    save_manifest(package, doc)
    result = runner.run(RunRequest(package_dir=package, inputs={"table": [{"v": 2, "n": "a"}, {"v": 0, "n": "b"}]}))
    assert (result.summary["passed_count"], result.summary["quarantined_count"], result.quarantine_count) == (1, 0, 0)
    assert result.summary["nodes"]["finish"]["rows_quarantined"] == 1
    assert result.summary["nodes"]["terminal"]["rows_in"] == 1
    assert len(runner.db.get_quarantine_rows(result.run_id)) == 1


@pytest.mark.parametrize("kind", ["json", "records"])
def test_empty_record_list_uses_declared_columns(setup_run, tmp_path, kind):
    runner, package, doc = setup_run
    doc["nodes"][-1]["config"]["inputs"][0]["kind"] = kind
    save_manifest(package, doc)
    value = []
    if kind == "json":
        value = tmp_path / "empty.json"
        value.write_text("[]", encoding="utf-8")
    result = runner.run(RunRequest(package_dir=package, inputs={"table": value},
                                   column_mappings={"layout": {"custom": "value"}}))
    assert result.summary["nodes"]["finish"]["rows_in"] == result.quarantine_count == 0
    assert json.loads(Path(result.artifacts[0]["file_path"]).read_bytes()) == []
    with pytest.raises(WorkflowInputError, match="missing required column"):
        runner.run(RunRequest(package_dir=package, inputs={"table": [{}]}))


@pytest.mark.parametrize("kind", ["csv", "xlsx"])
def test_header_only_table_validates_required_columns(setup_run, tmp_path, kind):
    runner, package, doc = setup_run
    doc["nodes"][-1]["config"]["inputs"][0]["kind"] = kind
    save_manifest(package, doc)
    path = tmp_path / f"empty.{kind}"
    if kind == "csv":
        path.write_text("name\n", encoding="utf-8")
    else:
        from openpyxl import Workbook
        book = Workbook()
        book.active.append(["name"])
        book.save(path)
        book.close()
    with pytest.raises(WorkflowInputError, match="missing required column"):
        runner.run(RunRequest(package_dir=package, inputs={"table": path}))


@pytest.mark.parametrize("units", [2**53 + 1, 10**32 + 1])
def test_exact_product_and_one_unit_discrepancy(setup_run, units):
    runner, package, doc = setup_run
    rule = dict(kind="numeric_sum", field="amount", input_product_fields=["units", "value"], tolerance=0)
    doc["nodes"][0]["config"]["conservation_rules"].append(rule)
    save_manifest(package, doc)
    step = package / "steps/compute.py"
    request = RunRequest(package_dir=package, inputs={"table": [{"v": 1, "units": units, "n": "ok"}]})
    script = SCRIPT.replace('"records": rows', '"records": [dict(row, amount=row["units"]) for row in rows]')
    step.write_text(script, encoding="utf-8")
    assert runner.run(request).summary["conservation_passed"]
    step.write_text(script.replace('amount=row["units"]', 'amount=row["units"] - 1'), encoding="utf-8")
    with pytest.raises(ConservationAssertionError, match="numeric_sum mismatch"):
        runner.run(request)


@pytest.mark.parametrize(("declared", "tolerance"), [(0.3, 0), (0.4, 0.1)])
def test_sum_and_tolerance_use_decimal_values(setup_run, declared, tolerance):
    runner, package, doc = setup_run
    doc["nodes"][0]["config"]["conservation_rules"] = [
        dict(kind="numeric_sum", field="value", tolerance=tolerance),
    ]
    save_manifest(package, doc)
    script = SCRIPT.replace('"records": rows', f'"records": rows, "expected_numeric_sums": {{"value": {declared}}}')
    (package / "steps/compute.py").write_text(script, encoding="utf-8")
    request = RunRequest(package_dir=package, inputs={"table": [{"v": 0.1, "n": "a"}, {"v": 0.2, "n": "b"}]})
    assert runner.run(request).summary["conservation_passed"]


def test_sparse_optional_values_and_mapping_precedence(setup_run):
    runner, package, _ = setup_run
    rows = [{"v": 2, "name": "exact", "n": "alias", "units": None}, {"v": 3, "name": "sparse"}]
    result = runner.run(RunRequest(package_dir=package, inputs={"table": rows}))
    output = json.loads(Path(result.artifacts[0]["file_path"]).read_bytes())
    assert [(r["name"], r["units"]) for r in output] == [("exact", None), ("sparse", 1)]


def test_branched_dag_propagates_only_ancestor_inputs(setup_run):
    runner, package, doc = setup_run
    doc["nodes"].extend([
        dict(id="other", type="input_form", config={"inputs": [{"key": "other", "kind": "records"}]}),
        dict(id="join", type="python_step", depends_on=["other", "finish"], config={"script": "steps/join.py"}),
    ])
    steps = package / "steps"
    (steps / "compute.py").write_text(SCRIPT.replace('rows = ctx["inputs"]["table"]',
        'assert set(ctx["inputs"]) == {"table"}\n    rows = ctx["inputs"]["table"]'), encoding="utf-8")
    (steps / "join.py").write_text(
        'def main(ctx):\n'
        '    assert set(ctx["upstream_outputs"]) == {"other", "finish"}\n'
        '    assert set(ctx["inputs"]) == {"table", "other"}\n'
        '    passed = ctx["upstream_outputs"]["finish"]["passed_rows"]\n'
        '    return {"records": passed + ctx["inputs"]["other"]}\n', encoding="utf-8")
    save_manifest(package, doc)
    result = runner.run(RunRequest(package_dir=package, inputs={"other": [{"item": 1}],
        "table": [{"v": 2, "n": "ok"}, {"v": None, "n": "review"}]}))
    assert result.summary["nodes"]["join"]["rows_out"] == 2
    assert result.quarantine_count == 1
