from __future__ import annotations


def assert_candidate(input_row: dict, candidate_output: dict) -> tuple[bool, str]:
    """Check evidence and field consistency after the output schema check."""
    statutes = input_row.get("statutes")
    if not isinstance(statutes, list) or any(
        not isinstance(statute, dict) or not isinstance(statute.get("article_id"), str)
        for statute in statutes
    ):
        return False, "invalid_statutes"

    status = candidate_output["status"]
    cited = set(candidate_output["article_ids"])
    retrieved = {statute["article_id"] for statute in statutes}
    if not cited.issubset(retrieved):
        return False, "hallucinated_article_citation"
    if not str(input_row.get("clause_text") or "").strip() and status != "insufficient_context":
        return False, "malformed_clause_text"
    if not statutes and status != "insufficient_context":
        return False, "missing_statutory_context"

    risk = candidate_output["risk_level"]
    revision = candidate_output["revision_suggestion"]
    if status == "risk_found":
        if risk is None or not cited or revision is None:
            return False, "inconsistent_risk_fields"
    elif risk is not None or cited or revision is not None:
        return False, "inconsistent_non_risk_fields"
    return True, ""
