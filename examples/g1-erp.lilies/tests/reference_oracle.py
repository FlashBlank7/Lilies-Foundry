from __future__ import annotations


def expected_reports(report_date: str) -> list[dict]:
    # Hand-calculated expectations, independent of the fixture and workflow code.
    expected = {
        "2026-08-07": [(4780, False), (8780, True), (12780, True)],
        "2026-08-01": [(0, False), (0, False), (0, False)],
    }
    roster = [("华东一店", 5000), ("华东二店", 8000), ("西南一店", 12780)]
    return [
        dict(date=report_date, store=store, total_amount=total, target_amount=target, reached=reached,
             note="当日无销售数据" if report_date == "2026-08-01" else "")
        for (store, target), (total, reached) in zip(roster, expected[report_date])
    ]
