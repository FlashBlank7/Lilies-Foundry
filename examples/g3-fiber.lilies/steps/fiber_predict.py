import csv
import math
from pathlib import Path

from catboost import CatBoostClassifier, Pool


CAT_FIELDS = ("追溯父小盘过程中有跨盘情况", "追溯父小盘过程中有废料")
PARENT_LIMITS = {
    "父小盘valid1310衰减外实际": 0.331,
    "父小盘valid1550衰减外实际": 0.184,
    "父小盘valid1625衰减外实际": 0.196,
    "父小盘valid1383衰减外实际": 0.271,
}
SCRAP_LENGTH = "追溯父小盘过程中有废料长度"
NUMERIC_FIELDS = (
    "拉丝速度", "valid1310_jia_dis", "valid1550_jia_dis", "valid1625_jia_dis", "valid1383_jia_dis",
    *PARENT_LIMITS, "追溯父小盘过程中有废料数量", SCRAP_LENGTH,
)
FEATURES = (*CAT_FIELDS, *NUMERIC_FIELDS)
REPORT_COLUMNS = (
    "spool_id", *FEATURES, "parent_grade", "inner_missing_flag",
    "probability", "prob_pass", "interval_pass", "inherit_decision", "quarantined", "quarantine_reason",
)


def _number(value):
    if type(value) in (str, int, float):
        try:
            number = float(value)
            if math.isfinite(number):
                return number
        except (ValueError, OverflowError):
            pass
    return None


def _validate(row):
    features = {}
    reasons = []
    for name in CAT_FIELDS:
        value = row.get(name)
        if isinstance(value, str) and value.strip():
            features[name] = value.strip()
        else:
            reasons.append(f"missing_category:{name}")
    for name in NUMERIC_FIELDS:
        value = _number(row.get(name))
        if value is None:
            reasons.append(f"missing_or_invalid_number:{name}")
        else:
            features[name] = value
    if features.get(SCRAP_LENGTH, 0) < 0:
        reasons.append("negative_scrap_length")
    grade = str(row.get("parent_grade") or "").strip().upper()
    if not grade:
        reasons.append("missing_parent_grade")
    elif grade in ("红", "RED"):
        reasons.append("red_parent_grade")
    if _number(row.get("inner_missing_flag")) != 0:
        reasons.append("inner_end_missing")
    return features, reasons


def main(context):
    batch = context["inputs"]["fiber_batch"]
    threshold = context["params"]["prob_threshold"]
    model = CatBoostClassifier().load_model(context["blobs"]["attenuation_model"])
    records = []
    valid_rows = []
    matrix = []
    for raw in batch:
        features, reasons = _validate(raw)
        row = dict(raw, quarantined=bool(reasons), quarantine_reason="; ".join(reasons) or None,
                   probability=None, prob_pass=None, interval_pass=None, inherit_decision=None)
        records.append(row)
        if not reasons:
            valid_rows.append(row)
            matrix.append([features[name] for name in FEATURES])

    if valid_rows:
        pool = Pool(matrix, cat_features=list(CAT_FIELDS), feature_names=list(FEATURES), thread_count=1)
        positive = list(model.classes_).index(1)
        probabilities = model.predict_proba(pool, thread_count=1)[:, positive]
        for row, values, probability in zip(valid_rows, matrix, probabilities):
            features = dict(zip(FEATURES, values))
            interval_pass = all(0 <= features[name] <= limit for name, limit in PARENT_LIMITS.items())
            prob_pass = bool(probability >= threshold)
            row.update(probability=float(probability), prob_pass=prob_pass, interval_pass=interval_pass,
                       inherit_decision=prob_pass and interval_pass)

    report = "prediction_report.csv"
    with (Path(context["output_dir"]) / report).open("w", encoding="utf-8-sig", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=REPORT_COLUMNS, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(records)
    summary = dict(valid_count=len(valid_rows), quarantined_count=len(batch) - len(valid_rows),
                   prob_pass_count=sum(row["prob_pass"] for row in valid_rows),
                   interval_pass_count=sum(row["interval_pass"] for row in valid_rows),
                   inherit_count=sum(row["inherit_decision"] for row in valid_rows))
    return dict(records=records, expected_total_rows=len(batch), summary=summary, prediction_report=report)
