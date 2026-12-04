import json
from decimal import Decimal
from pathlib import Path

from openpyxl import Workbook, load_workbook


def amount(value):
    # Excel caches formula results as binary floats. The ledger uses four decimal places.
    return Decimal(str(value or 0)).quantize(Decimal("0.0001"))


def statement(path):
    book = load_workbook(path, read_only=True, data_only=True)
    try:
        rows = iter(book["结款对账单"].values)
        header = next(row for row in rows if "序号" in row and "公司名称" in row)
        suppliers = {}
        for values in rows:
            row = dict(zip(header, values))
            if type(row["序号"]) is int:
                name = row["公司名称"]
                if not name or name in suppliers:
                    raise ValueError("Missing or repeated supplier in settlement ledger")
                suppliers[name] = row
            elif row.get("本期结款金额") is not None:
                return header, suppliers, row
        raise ValueError("Settlement footer missing")
    finally:
        book.close()


def main(context):
    headers, suppliers, footer = statement(context["input_paths"]["statement"])
    tables = context["inputs"]
    totals = {field: sum(amount(row[field]) for row in suppliers.values())
              for field in ("本期销售金额", "本期结款金额", "服务费")}
    if any(value != amount(footer[field]) for field, value in totals.items()):
        raise ValueError("Settlement totals differ from workbook footer")
    totals["订单发货小计"] = sum(amount(row["发货小计"]) for row in tables["orders"])
    if totals["服务费"] != sum(amount(row["服务费"]) for row in tables["orders"]):
        raise ValueError("Settlement and order fees disagree")

    groups = {name: {"orders": [], "refunds": []} for name in suppliers}
    for row in tables["orders"]:
        groups[row["商品别名"]]["orders"].append(row)
    records = []
    unmatched_refund = Decimal(0)
    for index, row in enumerate(tables["refunds"]):
        name = row["supplier_name"]
        record = dict(row, source_row_index=index)
        if not any(value is not None for value in row.values()):
            record["disposition"] = "empty_worksheet_row"
        elif name in groups:
            groups[name]["refunds"].append(row)
            record["disposition"] = "matched"
        else:
            record.update(quarantined=True, quarantine_reason="unmatched_after_sales_supplier")
            unmatched_refund += amount(row["审批金额"])
        records.append(record)

    directory = Path(context["output_dir"])
    bundle = Workbook(write_only=True)
    index_sheet = bundle.create_sheet("供应商目录")
    index_sheet.append(["分组", "供应商", "订单行数", "售后行数"])
    for i, (name, group) in enumerate(groups.items(), 1):
        index_sheet.append([i, name, len(group["orders"]), len(group["refunds"])])
        for title, columns, rows in (
            ("结款对账单", [h for h in headers if h], [suppliers[name]]),
            ("订单核算明细", list(tables["orders"][0]) if tables["orders"] else [], group["orders"]),
            ("线上售后", list(tables["refunds"][0]) if tables["refunds"] else [], group["refunds"]),
        ):
            sheet = bundle.create_sheet(f"{i:02}-{title}")
            sheet.append(["供应商名称" if col == "supplier_name" else col for col in columns])
            for row in rows:
                sheet.append([row[col] for col in columns])
    bundle.save(directory / "supplier_settlements_bundle.xlsx")
    audit = dict(totals={key: str(value) for key, value in totals.items()},
                 unmatched_refund=str(unmatched_refund), supplier_count=len(groups))
    (directory / "reconciliation_audit.json").write_text(json.dumps(audit, ensure_ascii=False), encoding="utf8")
    return dict(_lilies_source_table="refunds", records=records,
                supplier_settlements_bundle="supplier_settlements_bundle.xlsx",
                reconciliation_audit="reconciliation_audit.json")
