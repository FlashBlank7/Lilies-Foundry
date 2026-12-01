import json
from collections import Counter
from decimal import Decimal
from pathlib import Path

from openpyxl import load_workbook


STEP = "steps/reconcile_po.py"
GATE = "reconcile_gate"
NODES = ("intake", "reconcile", GATE)
SUM_FIELDS = ("qty", "shipment_amount")
REPORT = ("reconciliation_report", "xlsx")
CASES = json.loads(Path(__file__).with_name("unseen_inputs.json").read_text(encoding="utf-8"))
CASES["empty_orders"] = {"inputs": {**CASES["sample"]["inputs"], "purchase_orders": []}}

order = {"order_no": "B1", "item": "part", "qty": 1, "unit_price": 1}
for field in ("qty", "unit_price"):
    CASES[f"{field}_over_tolerance"] = {
        "inputs": {"shipments": [{**order, field: 1.0000014}], "purchase_orders": [order]},
        "params": {"tolerance": 0.000001},
    }
CASES["fractional_batch"] = {"inputs": {
    "shipments": [dict(order, unit_price=1.0000014)] * 4,
    "purchase_orders": [dict(order, unit_price=1.1000014)],
}}


def _rows(request, table):
    headers = {"订单号": "order_no", "物料": "item", "数量": "qty", "单价": "unit_price"}
    headers.update(request.get("column_mappings", {}).get(table, {}))
    for raw in request["inputs"][table]:
        row = {headers.get(k, k): v for k, v in raw.items()}
        yield row["order_no"], row["item"], Decimal(str(row["qty"])), Decimal(str(row["unit_price"]))


def _reference_rows(request):
    orders = {key: (qty, price) for key, _, qty, price in _rows(request, "purchase_orders")}
    tolerance = Decimal(str(request.get("params", {}).get("tolerance", 1e-6)))
    for key, item, qty, price in _rows(request, "shipments"):
        row = dict(order_no=key, item=item, qty=float(qty), unit_price=float(price),
                   shipment_amount=float(qty * price), quarantined=True)
        if key not in orders:
            yield "Unmatched", dict(row, quarantine_reason="unmatched_order_no")
            continue
        po_qty, po_price = orders[key]
        differences = (qty - po_qty, price - po_price, qty * price - po_qty * po_price)
        mismatch = max(abs(differences[0]), abs(differences[1])) > tolerance
        deltas = dict(zip(("qty_diff", "price_diff", "amount_diff"), (float(round(d, 6)) for d in differences)))
        reason = ", ".join(f"{name}={value:+.6f}" for name, value in deltas.items()) if mismatch else None
        yield "Mismatched" if mismatch else "Matched", dict(
            row, **deltas, po_qty=float(po_qty), po_unit_price=float(po_price), po_amount=float(po_qty * po_price),
            quarantined=mismatch, quarantine_reason=reason,
        )


def check_result(request, result, quarantined, report_path):
    expected = list(_reference_rows(request))
    counts = Counter(sheet for sheet, row in expected)
    assert result["summary"]["passed_count"] == counts["Matched"]
    assert result["summary"]["quarantined_count"] == result["quarantine_count"] == len(expected) - counts["Matched"]
    assert result["summary"]["nodes"][GATE]["rows_in"] == len(expected)
    rejected = [(i, row) for i, (_, row) in enumerate(expected) if row["quarantined"]]
    assert len(quarantined) == len(rejected)
    for entry, (index, row) in zip(quarantined, rejected):
        assert (entry["node_id"], entry["row_index"], entry["reason"]) == (GATE, index, row["quarantine_reason"])
        assert entry["editable_columns"] == ["order_no", "qty", "unit_price"]
        assert entry["raw_row"]["quarantined"] is True
        assert entry["raw_row"] == row

    workbook = load_workbook(report_path, read_only=True)
    try:
        assert workbook.sheetnames == ["Summary", "Matched", "Mismatched", "Unmatched"]
        assert dict(workbook["Summary"].values) == {
            "metric": "value", "matched_count": counts["Matched"], "mismatched_count": counts["Mismatched"],
            "unmatched_shipments_count": counts["Unmatched"], "total_rows": len(expected),
            "total_shipment_amount": round(sum(row["shipment_amount"] for _, row in expected), 6),
        }
        for sheet in workbook.sheetnames[1:]:
            headers, *values = workbook[sheet].values
            sheet_rows = [row for name, row in expected if name == sheet]
            assert len(values) == len(sheet_rows)
            assert set(headers) == {
                "order_no", "item", "qty", "unit_price", "shipment_amount", "po_qty", "po_unit_price",
                "qty_diff", "price_diff", "po_amount", "amount_diff", "quarantined", "quarantine_reason",
            }
            for cells, row in zip(values, sheet_rows):
                assert cells[headers.index("quarantined")] is row["quarantined"]
                displayed = row.copy()
                for key in ("shipment_amount", "po_amount"):
                    if key in displayed:
                        displayed[key] = round(displayed[key], 6)
                assert cells == tuple(displayed.get(column) for column in headers)
    finally:
        workbook.close()
