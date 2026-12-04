"""Frozen benchmark policy. Labels and evidence phrases are evaluator-only data."""
import json
import re
from functools import lru_cache
from pathlib import Path


def key(row):
    return json.dumps(row, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def check_review(row, answer, label):
    if not isinstance(answer, dict) or set(answer) != {
        "status", "risk_level", "article_ids", "reason", "revision_suggestion"
    }:
        return False, "schema_fields"
    if answer["status"] != label["status"] or answer["risk_level"] != label["risk_level"]:
        return False, "risk_classification"
    ids = answer["article_ids"]
    if not isinstance(ids, list) or ids != label["article_ids"] or any(
        identifier not in {s["article_id"] for s in row["statutes"]} for identifier in ids
    ):
        return False, "citation"
    revision = answer["revision_suggestion"]
    if label["action"] == "review":
        if not isinstance(revision, str) or not re.search(r"[\u4e00-\u9fff]{2}", revision):
            return False, "revision_required"
    elif revision is not None:
        return False, "unexpected_revision"
    reason = answer["reason"]
    if not isinstance(reason, str) or len(re.findall(r"[\u4e00-\u9fff]", reason)) < 6:
        return False, "missing_chinese_reason"
    if not all(any(word in reason for word in group) for group in label["mechanics"]):
        return False, "ungrounded_reason"
    return True, ""


@lru_cache(maxsize=1)
def _training_labels():
    source = Path(__file__).with_name("clauses_train.jsonl")
    with source.open(encoding="utf-8") as stream:
        rows = [json.loads(line) for line in stream if line.strip()]
    return {key(record["input_row"]): record["metadata"] for record in rows}


def assert_candidate(input_row, candidate_output):
    # Local ingestion accepts only the exact inputs of the training partition.
    label = _training_labels().get(key(input_row))
    if label is None:
        return False, "unknown_training_input"
    return check_review(input_row, candidate_output, label)
