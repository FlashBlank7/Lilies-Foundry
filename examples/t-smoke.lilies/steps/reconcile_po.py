import json
from decimal import MAX_PREC, Context, Decimal, localcontext
from pathlib import Path

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE


REPORT_COLUMNS = (
    "order_no", "item", "qty", "unit_price", "po_qty", "po_unit_price",
    "qty_diff", "price_diff", "shipment_amount", "po_amount", "amount_diff",
    "quarantined", "quarantine_reason",
)
SHEETS = {"matched": "Matched", "mismatched": "Mismatched", "unmatched_shipments": "Unmatched"}


def _decimal(row, field):
    cell = row.get(field)
    if type(cell) not in (int, float):
        return None
    value = Decimal(str(cell))
    return value if value.is_finite() else None


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def _six_places(value):
    return float(format(value, ".6f"))


def _json_amount(value):
    number = float(value)
    return number if Decimal(str(number)) == value else str(value)


def _compare(shipment, order, tolerance):
    qty, price = (_decimal(shipment, key) for key in ("qty", "unit_price"))
    amount = qty * price if qty is not None and price is not None else None
    row = dict(shipment, shipment_amount=amount)
    if amount is None or not _text(row.get("order_no")) or not _text(row.get("item")):
        return "mismatched", dict(row, quarantined=True, quarantine_reason="invalid_shipment")
    if order is None:
        return "unmatched_shipments", dict(row, quarantined=True, quarantine_reason="unmatched_order_no")

    po_qty, po_price = (_decimal(order, key) for key in ("qty", "unit_price"))
    row.update(po_qty=order.get("qty"), po_unit_price=order.get("unit_price"))
    if po_qty is None or po_price is None or not _text(order.get("item")):
        return "mismatched", dict(row, quarantined=True, quarantine_reason="invalid_purchase_order")

    qty_diff, price_diff = qty - po_qty, price - po_price
    matched = abs(qty_diff) <= tolerance and abs(price_diff) <= tolerance
    po_amount = po_qty * po_price
    row.update(qty_diff=qty_diff, price_diff=price_diff, po_amount=po_amount, amount_diff=amount - po_amount)
    reason = (
        f"qty_diff={row['qty_diff']:+.6f}, price_diff={row['price_diff']:+.6f}, amount_diff={row['amount_diff']:+.6f}"
        if not matched else None
    )
    row.update(quarantined=not matched, quarantine_reason=reason)
    return "matched" if matched else "mismatched", row


def _report_value(value):
    if isinstance(value, Decimal):
        return _six_places(value)
    if isinstance(value, (dict, list)) or isinstance(value, str) and ILLEGAL_CHARACTERS_RE.search(value):
        return json.dumps(value, ensure_ascii=False)
    return value


def _write_report(path, groups, summary):
    workbook = Workbook()
    overview = workbook.active
    overview.title = "Summary"
    overview.append(("metric", "value"))
    for metric, value in summary.items():
        overview.append((metric, value))
    for category, title in SHEETS.items():
        sheet = workbook.create_sheet(title)
        sheet.append(REPORT_COLUMNS)
        for row in groups[category]:
            sheet.append([_report_value(row.get(column)) for column in REPORT_COLUMNS])
            # Preserve text from the input tables as literal spreadsheet values.
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = "s"
    workbook.save(path)


def main(context):
    shipments = context["inputs"]["shipments"]
    orders = {row["order_no"]: row for row in context["inputs"]["purchase_orders"] if _text(row.get("order_no"))}
    tolerance = Decimal(str(context["params"]["tolerance"]))
    records = []
    groups = {category: [] for category in SHEETS}
    with localcontext(Context(prec=MAX_PREC)):
        for shipment in shipments:
            key = shipment.get("order_no")
            category, row = _compare(shipment, orders.get(key) if _text(key) else None, tolerance)
            groups[category].append(row)
            records.append(row)

    summary = {f"{category}_count": len(rows) for category, rows in groups.items()}
    summary["total_rows"] = len(shipments)
    amounts = (row["shipment_amount"] for row in records if row["shipment_amount"] is not None)
    summary["total_shipment_amount"] = _six_places(sum(amounts))
    report = "reconciliation_report.xlsx"
    _write_report(Path(context["output_dir"]) / report, groups, summary)
    for row in records:
        for key in ("shipment_amount", "po_amount", "qty_diff", "price_diff", "amount_diff"):
            if row.get(key) is not None:
                row[key] = _json_amount(row[key])
    return dict(records=records, **groups, summary=summary,
                expected_total_rows=len(shipments), reconciliation_report=report)
