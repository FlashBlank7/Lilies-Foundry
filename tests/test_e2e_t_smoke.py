from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
from decimal import Decimal, localcontext
from pathlib import Path

import pytest

from lilies.api import create_app
from lilies.cli import main
from lilies.db import Database
from lilies.sandbox import SandboxConfig, SandboxMode
from test_api_cli import asgi


EXAMPLES = Path(__file__).resolve().parents[1] / "examples"
PACKAGE = EXAMPLES / "t-smoke.lilies"


def load_oracle(package):
    path = package / "tests/reference_oracle.py"
    spec = importlib.util.spec_from_file_location(package.stem + "_oracle", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


ORACLE = load_oracle(PACKAGE)


def check_reconciliation(request, result, db):
    rejected = db.get_quarantine_rows(result["run_id"])
    for entry in rejected:
        row = entry["raw_row"]
        if "po_amount" not in row:
            continue
        qty, price, po_qty, po_price = (Decimal(str(row[key])) for key in ("qty", "unit_price", "po_qty", "po_unit_price"))
        deltas = dict(qty_diff=qty - po_qty, price_diff=price - po_price, amount_diff=qty * price - po_qty * po_price)
        for key, expected in deltas.items():
            assert Decimal(str(row[key])) == expected
        # The package's reference report compares these three displayed values at six places.
        entry["raw_row"] = {**row, **{key: float(round(value, 6)) for key, value in deltas.items()}}
    ORACLE.check_result(request, result, rejected, recorded_artifact(db, result, *ORACLE.REPORT))


def test_decimal_tolerance_boundary(tmp_path, capsys):
    order = dict(order_no="A", item="part", qty=1, unit_price=1.1)
    request = {"inputs": {"purchase_orders": [order], "shipments": [
        dict(order, qty=1.1, unit_price=1.0), dict(order, qty=1.1000001), dict(order, qty=0.1, unit_price=0.2),
    ]}, "params": {"tolerance": 0.1}}
    result, db = run_package("cli", PACKAGE, tmp_path, request, capsys)
    check_reconciliation(request, result, db)


def test_exact_json_amounts_reach_gate_and_quarantine(tmp_path, capsys):
    shipment = dict(order_no="A", item="part", qty=345678, unit_price=456789.123456)
    order = dict(shipment, qty=1e-12, unit_price=1e-12)
    request = {"inputs": {"shipments": [shipment], "purchase_orders": [order]}}
    result, db = run_package("cli", PACKAGE, tmp_path, request, capsys)
    entry, = db.get_quarantine_rows(result["run_id"])
    row = entry["raw_row"]
    qty, price, tiny = map(Decimal, ("345678", "456789.123456", "1e-12"))
    with localcontext() as ctx:
        ctx.prec = 50
        exact = dict(shipment_amount=qty * price, po_amount=tiny * tiny, qty_diff=qty - tiny,
                     price_diff=price - tiny, amount_diff=qty * price - tiny * tiny)
    for key, expected in exact.items():
        assert Decimal(str(row[key])) == expected
        assert isinstance(row[key], float if Decimal(str(float(expected))) == expected else str)


def test_malformed_rows_reach_quarantine_and_report(tmp_path, capsys):
    from openpyxl import load_workbook

    order = dict(order_no="A", item="part", qty=2, unit_price=3)
    request = {"inputs": {"purchase_orders": [order, dict(order, order_no="B", qty=None)], "shipments": [
        order, dict(order, qty="bad"), dict(order, unit_price="NaN"), dict(order, order_no="B"),
        dict(order, order_no={"invalid": True}),
    ]}}
    result, db = run_package("cli", PACKAGE, tmp_path, request, capsys)
    assert result["summary"]["passed_count"] == 1
    rejected = db.get_quarantine_rows(result["run_id"])
    assert [entry["row_index"] for entry in rejected] == [1, 2, 3, 4]
    assert rejected[0]["raw_row"]["qty"] == "bad"
    assert rejected[1]["raw_row"]["unit_price"] is None
    assert [entry["raw_row"]["shipment_amount"] for entry in rejected] == [None, None, 6, 6]
    book = load_workbook(recorded_artifact(db, result, *ORACLE.REPORT), read_only=True)
    try:
        assert dict(book["Summary"].values)["total_shipment_amount"] == 18
        assert book["Mismatched"].max_row == 5
    finally:
        book.close()


def run_package(entry_point, package, data_dir, request, capsys):
    db = Database(data_dir / "lilies.db")
    if entry_point == "cli":
        args = ["--data-dir", str(data_dir), "--sandbox-mode", "subprocess_dev", "run", str(package),
                "--inputs", json.dumps(request["inputs"]), "--column-mapping",
                json.dumps(request.get("column_mappings", {})), "--params", json.dumps(request.get("params", {}))]
        code = main(args)
        captured = capsys.readouterr()
        assert code == 0, captured.err
        result = json.loads(captured.out)
    else:
        app = create_app(data_dir, SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
        status, result = asgi(app, "POST", "/api/v1/runs", dict(package_dir=str(package), **request))
        assert status == 200, result
        run_url = f"/api/v1/runs/{result['run_id']}"
        status, stored = asgi(app, "GET", run_url)
        assert status == 200 and stored["artifacts"] == result["artifacts"]
        assert asgi(app, "GET", run_url + "/events") == (200, result["events"])
        assert asgi(app, "GET", run_url + "/quarantine") == (200, db.get_quarantine_rows(result["run_id"]))

    assert result["status"] == "completed"
    assert result["executor_mode"] == "subprocess_dev"
    stored = db.get_run(result["run_id"])
    assert stored["status"] == "completed" and stored["summary"] == result["summary"]
    assert result["summary"]["conservation_passed"] is True
    return result, db


def recorded_artifact(db, result, name, kind):
    artifacts = db.get_artifacts(result["run_id"])
    assert artifacts == result["artifacts"]
    artifact, = artifacts
    assert (artifact["name"], artifact["kind"]) == (name, kind)
    path = Path(artifact["file_path"])
    assert path.name == f"{name}.{kind}"
    content = path.read_bytes()
    assert artifact["size_bytes"] == len(content)
    assert artifact["sha256"] == hashlib.sha256(content).hexdigest()
    return path


@pytest.mark.parametrize("field", ORACLE.SUM_FIELDS)
def test_t_smoke_rejects_tampered_sum_and_matching_self_report(tmp_path, field):
    package = shutil.copytree(PACKAGE, tmp_path / PACKAGE.name)
    step = package / ORACLE.STEP
    with step.open("a", encoding="utf-8") as stream:
        stream.write(f"""
original = main

def main(context):
    output = original(context)
    for row in output["records"]:
        row[{field!r}] = 0
    output["expected_numeric_sums"] = {{{field!r}: 0}}
    return output
""")
    app = create_app(tmp_path / "data", SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV))
    status, error = asgi(app, "POST", "/api/v1/runs", dict(package_dir=str(package), **ORACLE.CASES["sample"]))
    assert status == 400 and f"numeric_sum mismatch for {field!r}" in error["detail"]["error"]
    status, events = asgi(app, "GET", f"/api/v1/runs/{error['detail']['run_id']}/events")
    assert status == 200 and (events[-1]["node_id"], events[-1]["status"]) == (ORACLE.GATE, "failed")


@pytest.mark.parametrize("entry_point", ["cli", "asgi"])
@pytest.mark.parametrize("case", ORACLE.CASES)
def test_t_smoke_reconciliation(case, entry_point, tmp_path, capsys):
    request = ORACLE.CASES[case]
    result, db = run_package(entry_point, PACKAGE, tmp_path / "data", request, capsys)
    events = db.get_step_events(result["run_id"])
    assert events == result["events"]
    assert [(event["node_id"], event["status"]) for event in events] == [
        *((node, "queued") for node in ORACLE.NODES),
        *((node, status) for node in ORACLE.NODES for status in ("running", "completed")),
    ]
    check_reconciliation(request, result, db)
