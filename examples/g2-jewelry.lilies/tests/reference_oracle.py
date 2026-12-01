from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path

from openpyxl import load_workbook


STANDARD = Path(__file__).with_name("jewelry_standard.xlsx")
ERP = Path(__file__).with_name("jewelry_erp_headers.xlsx")
TRANSACTIONS = "销售交易明细表"
LOOKUP = "促销商品关联表"
ERP_SHEETS = {"transactions": "Sales Transaction", "promo_lookup": "Sales Promotion Item"}
ERP_MAPPINGS = {
    "transactions": {
        "VBELN": "order_no", "POSNR": "line_no", "MATNR": "sku", "WERKS": "store_code",
        "SPTAG": "ship_date", "FKIMG": "quantity", "MTBEZ": "material_type", "RTLPC_C": "retail_price",
        "DISCNT": "discount", "ZSPAFGP": "gross_profit", "VIP_FLAG": "vip_flag", "PRO_CODE": "promo_code",
    },
    "promo_lookup": {"PRO_CODE": "promo_code", "PROMO_CATEGORY": "promo_category"},
}
REQUIRED_TEXT = ("销售单据编号", "行项目号", "商品编号", "门店代码", "物料类型描述")


def read_tables(workbook):
    def rows(sheet):
        cells = iter(workbook[sheet].values)
        headers = next(cells)
        return [dict(zip(headers, values)) for values in cells]

    return rows(TRANSACTIONS), rows(LOOKUP)


def _decimal(value):
    result = Decimal(str(value))
    if not result.is_finite():
        raise InvalidOperation
    return result


def _day(value):
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    return datetime.fromisoformat(value).date().isoformat()


def _rate(n, d):
    return float(Decimal(n) / Decimal(d)) if d else 0.0


def _aggregate(lines):
    purchase_rows = [row for row in lines if row[3] >= 0]
    purchases = len({row[0] for row in purchase_rows})
    promo_purchases = len({row[0] for row in purchase_rows if row[5]})
    returns = sum(row[3] < 0 and row[6] != "gift" for row in lines)
    revenue = sum(row[3] for row in lines)
    profit = sum(row[4] for row in lines)
    return {
        "line_count": len(lines), "valid_order_count": purchases, "promo_order_count": promo_purchases,
        "sales": float(revenue), "gross_profit": float(profit), "margin": _rate(profit, revenue),
        "promotion_uptake_rate": _rate(promo_purchases, purchases),
        "return_line_count": returns, "return_rate": _rate(returns, purchases),
    }


def expected_metrics(path_or_stream=STANDARD, sigma_multiplier=3.0):
    workbook = load_workbook(path_or_stream, read_only=True, data_only=True)
    try:
        transactions, lookup = read_tables(workbook)
    finally:
        workbook.close()
    category_by_code = {row["促销代码"]: row["促销类别"] for row in lookup}
    lines = []
    invalid = []
    for index, row in enumerate(transactions):
        if any(row[key] is None or not str(row[key]).strip() for key in REQUIRED_TEXT):
            invalid.append(index)
            continue
        try:
            day = _day(row["发货日期"])
            _decimal(row["销售数量"])
            retail, discount, profit = (_decimal(row[key]) for key in ("RTLPC_C", "折扣金额", "后毛利润"))
        except (InvalidOperation, TypeError, ValueError):
            invalid.append(index)
            continue
        code = row["促销代码"]
        category = category_by_code.get(code, "未分类促销") if code else "无促销"
        vip = row["VIP标记"]
        lines.append((row["销售单据编号"], day, bool(vip.strip() if isinstance(vip, str) else vip), retail + discount, profit,
                      code, row["物料类型描述"].strip().casefold(), category))

    ordinary = [row for row in lines if not row[2]]
    inliers = ordinary
    if len(ordinary) > 1:
        average = sum(row[3] for row in ordinary) / len(ordinary)
        variance = sum((row[3] - average) ** 2 for row in ordinary) / (len(ordinary) - 1)
        radius = variance.sqrt() * Decimal(str(sigma_multiplier))
        inliers = [row for row in ordinary if average - radius <= row[3] <= average + radius]
    summary = dict(_aggregate(lines), quarantined_count=len(invalid), sigma_multiplier=sigma_multiplier,
                   ordinary_sigma_outlier_count=len(ordinary) - len(inliers),
                   ordinary_inlier_sales=float(sum(row[3] for row in inliers)),
                   ordinary_inlier_gross_profit=float(sum(row[4] for row in inliers)))
    return {
        "summary": summary,
        "segments": [dict(customer_type=label, **_aggregate([row for row in lines if row[2] == is_vip]))
                     for label, is_vip in (("VIP", True), ("ordinary", False))],
        "promo_categories": [dict(promo_category=category, **_aggregate([row for row in lines if row[7] == category]))
                             for category in sorted({row[7] for row in lines})],
        "daily": [dict(ship_date=day, **_aggregate([row for row in lines if row[1] == day]))
                  for day in sorted({row[1] for row in lines})],
    }, invalid
