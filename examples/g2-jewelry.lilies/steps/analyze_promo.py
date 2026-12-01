from __future__ import annotations

import json
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from math import isfinite
from pathlib import Path
from statistics import mean, stdev

from openpyxl import Workbook
from openpyxl.styles import Alignment, Font, PatternFill
from openpyxl.utils import get_column_letter


TEXT_FIELDS = ("order_no", "line_no", "sku", "store_code", "material_type")
NUMBER_FIELDS = ("quantity", "retail_price", "discount", "gross_profit")
AMOUNTS = {"sales", "gross_profit", "ordinary_inlier_sales", "ordinary_inlier_gross_profit"}
RATES = {"margin", "promotion_uptake_rate", "return_rate"}


def text(value):
    return value.strip() if isinstance(value, str) else ""


def number(value):
    return Decimal(str(value)) if type(value) in (int, float) and isfinite(value) else None


def promotion_categories(rows):
    categories = {}
    for index, row in enumerate(rows, start=2):
        code = text(row["promo_code"])
        category = text(row["promo_category"])
        if not code and not category:
            continue
        if not code or not category:
            raise ValueError(f"Promotion lookup row {index} requires both code and category")
        if categories.setdefault(code, category) != category:
            raise ValueError(f"Conflicting categories for promotion code {code!r}")
    return categories


def validate(row):
    issues = [field for field in TEXT_FIELDS if not text(row[field])]
    for field in ("vip_flag", "promo_code"):
        if row[field] is not None and not isinstance(row[field], str):
            issues.append(field)
    amounts = {field: number(row[field]) for field in NUMBER_FIELDS}
    issues.extend(field for field, value in amounts.items() if value is None)
    try:
        day = datetime.fromisoformat(row["ship_date"]).date().isoformat()
    except (ValueError, TypeError):
        issues.append("ship_date")
        day = None
    return issues, day, amounts


def ratio(numerator, denominator):
    return float(numerator / denominator) if denominator else 0.0


def metrics(rows):
    # Count distinct orders with a nonnegative line. Returns are negative non-gift
    # lines per such order, as in the original analysis. Money uses signed lines.
    orders = {row["order"] for row in rows if row["amount"] >= 0}
    promo_orders = {row["order"] for row in rows if row["amount"] >= 0 and row["promo"]}
    returns = sum(row["return_line"] for row in rows)
    sales = sum(row["amount"] for row in rows)
    gross_profit = sum(row["profit"] for row in rows)
    return dict(
        line_count=len(rows), valid_order_count=len(orders), promo_order_count=len(promo_orders),
        sales=float(sales), gross_profit=float(gross_profit), margin=ratio(gross_profit, sales),
        promotion_uptake_rate=ratio(len(promo_orders), len(orders)), return_line_count=returns,
        return_rate=ratio(returns, len(orders)),
    )


def ordinary_sigma(rows, multiplier):
    # Keep signed accounting totals intact. Report the source analysis's ordinary
    # customer outlier filter as a separate diagnostic using sample deviation.
    prices = [row["amount"] for row in rows]
    inliers = rows
    if len(prices) > 1:
        center = mean(prices)
        half_width = Decimal(str(multiplier)) * stdev(prices)
        inliers = [row for row in rows if abs(row["amount"] - center) <= half_width]
    return dict(
        sigma_multiplier=multiplier,
        ordinary_sigma_outlier_count=len(rows) - len(inliers),
        ordinary_inlier_sales=float(sum(row["amount"] for row in inliers)),
        ordinary_inlier_gross_profit=float(sum(row["profit"] for row in inliers)),
    )


def append_table(sheet, columns, rows, *, vertical=False):
    sheet.sheet_view.showGridLines = False
    sheet.append(columns)
    widths = [len(column) for column in columns]
    for values in rows:
        sheet.append(values)
        for i, cell in enumerate(sheet[sheet.max_row]):
            if isinstance(cell.value, str):
                cell.data_type = "s"
                widths[i] = max(widths[i], 2 * len(cell.value) if not cell.value.isascii() else len(cell.value))
            elif type(cell.value) in (int, float):
                key = values[0] if vertical else columns[i]
                if key in RATES:
                    cell.number_format = "0.00%"
                elif key in AMOUNTS:
                    cell.number_format = "#,##0.00"
                elif key != "sigma_multiplier":
                    cell.number_format = "#,##0"
                widths[i] = max(widths[i], 14)
    for i, width in enumerate(widths, start=1):
        sheet.column_dimensions[get_column_letter(i)].width = max(13, width + 3)
    for cell in sheet[1]:
        cell.fill = PatternFill("solid", fgColor="234656")
        cell.font = Font(bold=True, color="FFFFFF")
        cell.alignment = Alignment(horizontal="center")
    sheet.freeze_panes = "A2"
    sheet.auto_filter.ref = sheet.dimensions


def write_report(directory, report):
    book = Workbook()
    try:
        summary = book.active
        summary.title = "Summary"
        append_table(summary, ("metric", "value"), report["summary"].items(), vertical=True)
        columns = tuple(metrics([]))
        for title, field, key in (
            ("Customers", "segments", "customer_type"),
            ("Promotions", "promo_categories", "promo_category"),
            ("Daily", "daily", "ship_date"),
        ):
            append_table(book.create_sheet(title), (key, *columns),
                         ([row[k] for k in (key, *columns)] for row in report[field]))
        book.save(directory / "promo_kpi_report.xlsx")
    finally:
        book.close()
    (directory / "promo_metrics.json").write_text(
        json.dumps(report, ensure_ascii=False, allow_nan=False, indent=2) + "\n", encoding="utf-8",
    )


def main(context):
    tables = context["inputs"]
    categories = promotion_categories(tables["promo_lookup"])
    segments = {"VIP": [], "ordinary": []}
    by_day = defaultdict(list)
    by_category = defaultdict(list)
    valid = []
    records = []
    for raw in tables["transactions"]:
        issues, day, amounts = validate(raw)
        row = dict(raw, adjusted_price=None, promo_category=None, quarantined=bool(issues),
                   quarantine_reason=", ".join(issues) or None)
        records.append(row)
        if issues:
            continue
        price = amounts["retail_price"] + amounts["discount"]
        code = text(raw["promo_code"])
        category = categories.get(code, "未分类促销") if code else "无促销"
        line = dict(order=text(raw["order_no"]), amount=price, profit=amounts["gross_profit"],
                    promo=bool(code), return_line=price < 0 and text(raw["material_type"]).casefold() != "gift")
        row.update(adjusted_price=float(price), promo_category=category)
        valid.append(line)
        segments["VIP" if text(raw["vip_flag"]) else "ordinary"].append(line)
        by_day[day].append(line)
        by_category[category].append(line)

    summary = metrics(valid)
    summary["quarantined_count"] = len(records) - len(valid)
    summary.update(ordinary_sigma(segments["ordinary"], context["params"]["sigma_multiplier"]))
    report = dict(
        summary=summary,
        segments=[dict(customer_type=key, **metrics(rows)) for key, rows in segments.items()],
        promo_categories=[dict(promo_category=key, **metrics(rows)) for key, rows in sorted(by_category.items())],
        daily=[dict(ship_date=key, **metrics(rows)) for key, rows in sorted(by_day.items())],
    )
    write_report(Path(context["output_dir"]), report)
    return dict(records=records, summary=summary, expected_total_rows=len(records),
                promo_kpi_report="promo_kpi_report.xlsx", promo_metrics="promo_metrics.json")
