from __future__ import annotations

import json
from pathlib import Path


def main(ctx: dict) -> dict:
    report_date = ctx["params"]["report_date"]
    upstream = ctx["upstream_outputs"]
    sales = upstream["fetch_sales"]["items"]
    roster = upstream["fetch_targets"]["targets"]
    targets = {row["store"]: row["target_amount"] for row in roster}
    if len(roster) != 3 or len(targets) != 3:
        raise ValueError("expected three distinct stores in the target roster")

    totals = dict.fromkeys(targets, 0)
    for row in sales:
        store = row["store"]
        if store not in targets:
            raise ValueError(f"sales contain a store outside the target roster: {store!r}")
        totals[store] += row["amount"]

    note = "" if sales else "当日无销售数据"
    records = [
        dict(date=report_date, store=store, total_amount=totals[store], target_amount=target,
             reached=bool(sales) and totals[store] >= target, note=note)
        for store, target in targets.items()
    ]
    store_summary = "；".join(
        f"{row['store']}：{row['total_amount']}/{row['target_amount']}（{'达标' if row['reached'] else '未达标'}）"
        for row in records
    )
    summary = f"{report_date} {store_summary}"
    if note:
        summary = f"{note}。{summary}"
    filename = "kpi_summary.json"
    (Path(ctx["output_dir"]) / filename).write_text(
        json.dumps({"date": report_date, "summary": summary, "stores": records}, ensure_ascii=False, indent=2,
                   allow_nan=False) + "\n",
        encoding="utf-8",
    )
    return {"records": records, "kpi_summary": filename}
