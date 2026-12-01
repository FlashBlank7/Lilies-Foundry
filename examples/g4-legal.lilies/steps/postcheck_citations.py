from __future__ import annotations

import json
from collections import Counter
from pathlib import Path


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _review_reason(row, strict):
    if not _nonblank(row.get("clause_text")):
        return "malformed_clause_text"
    if row.get("quarantined"):
        return row["quarantine_reason"]

    review = row["review"]  # The model host has already validated the output schema.
    statutes = row["statutes"]
    sources = []
    if isinstance(statutes, list):
        sources = [item for item in statutes if isinstance(item, dict) and _nonblank(item.get("article_id"))]
    article_ids = set(review["article_ids"])
    retrieved_ids = Counter(item["article_id"] for item in sources)
    # Exact membership is mandatory. Strict mode additionally checks evidence completeness.
    if article_ids - retrieved_ids.keys():
        return "hallucinated_article_citation"
    if review["status"] == "insufficient_context" and review["revision_suggestion"] is not None:
        return "inconsistent_review_fields"
    if review["status"] == "no_risk_found" and review["revision_suggestion"] is not None:
        return "inconsistent_no_risk_fields"
    if review["status"] == "insufficient_context" or not sources:
        return "insufficient_statutory_context"

    risk_level = review["risk_level"]
    if review["status"] == "risk_found":
        if risk_level is None or not article_ids or not _nonblank(review["revision_suggestion"]):
            return "inconsistent_review_fields"
    elif risk_level is not None or article_ids:
        return "inconsistent_review_fields"

    if strict:
        complete_ids = {item["article_id"] for item in sources
                        if _nonblank(item.get("title")) and _nonblank(item.get("content"))}
        if not complete_ids or article_ids - complete_ids or any(retrieved_ids[key] != 1 for key in article_ids):
            return "insufficient_statutory_context"
    return None


def main(context):
    reviewed = context["upstream_outputs"]["llm_review"]["records"]
    strict = context["params"]["strict_citation_check"]
    records = []
    report_rows = []
    for row in reviewed:
        reason = _review_reason(row, strict)
        records.append({**row, "quarantined": reason is not None, "quarantine_reason": reason})
        report_rows.append(dict(clause_id=row["clause_id"], contract_type=row["contract_type"],
                                review=row.get("review"), disposition="quarantined" if reason else "passed",
                                quarantine_reason=reason))

    quarantined = sum(row["quarantined"] for row in records)
    report = dict(total_count=len(records), passed_count=len(records) - quarantined,
                  quarantined_count=quarantined, rows=report_rows)
    filename = "legal_review_report.json"
    (Path(context["output_dir"]) / filename).write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return dict(records=records, report_path=filename)
