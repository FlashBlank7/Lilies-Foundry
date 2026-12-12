"""Score one frozen GET batch using only the mounted portable weights."""
import json
import math
from pathlib import Path

VERSION = "1.1.0"
SOURCE = "fetch_daily_forms"
SUMMARY = "daily_triage_summary.json"


def finite_number(value):
    # The HTML editor may send a numeric string. Never accept booleans as measurements.
    if type(value) not in (int, float, str):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def score(row, model):
    terms, invalid, missing = [], [], []
    for feature, weight in zip(model["features"], model["coefficients"]):
        name = feature["name"]
        raw = row.get(name)
        number = finite_number(raw)
        if number is None:
            if raw is not None:
                invalid.append(name)
            elif feature["critical"]:
                missing.append(name)
            number = feature["median"]
        z = (number - feature["mean"]) / feature["scale"]
        if not math.isfinite(z) or abs(z) > 1e6:
            invalid.append(name)
            z = (feature["median"] - feature["mean"]) / feature["scale"]
        terms.append(weight * z)
    logit = model["intercept"] + math.fsum(terms)
    # Avoid overflow at large negative logits.
    exp = math.exp(-abs(logit))
    probability = (1.0 if logit >= 0 else exp) / (1.0 + exp)
    return probability, invalid, missing


def main(context):
    rows = context["upstream_outputs"][SOURCE]["items"]
    model = json.loads(Path(context["blobs"]["risk_model"]).read_text(encoding="utf-8"))
    if model["format"] != "lilies-logreg-v1" or len(model["features"]) != len(model["coefficients"]):
        raise ValueError("unsupported wafer model format")
    threshold = model["decision_threshold"]
    margin = context["params"]["review_margin"]
    date = context["params"]["batch_date"]
    records = []
    for index, row in enumerate(rows):
        if row["batch_date"] != date:
            raise ValueError("daily forms service returned a row for another date")
        probability, invalid, missing = score(row, model)
        reasons = []
        if invalid:
            reasons.append("传感器读数无效或超出模型数值范围：" + "、".join(invalid))
        if missing:
            reasons.append("缺少关键传感器读数：" + "、".join(missing))
        if abs(probability - threshold) <= margin:
            reasons.append("风险分数落在复核区间，请核对原始读数")
        if reasons:
            badge = "🟡 待人工复核"
        elif threshold <= probability < 0.75:
            badge = "🟠 重点巡检"
        elif probability >= threshold:
            badge = "🔴 高危预警"
        else:
            badge = "🟢 正常放行"
        records.append(dict(row, failure_probability=probability, prediction_badge=badge,
                            model_version=VERSION, quarantine=bool(reasons),
                            quarantine_reason="；".join(reasons),
                            _lilies_source_table=SOURCE, _source_row_index=index))

    counts = {}
    for row in records:
        badge = row["prediction_badge"]
        counts[badge] = counts.get(badge, 0) + 1
    summary = dict(batch_date=date, model_version=VERSION, total_rows=len(records),
                   review_margin=margin, decision_threshold=threshold,
                   badge_counts=counts, rows=[
                       {field: row[field] for field in ("form_id", "failure_probability",
                                                        "prediction_badge", "quarantine", "quarantine_reason")}
                       for row in records
                   ])
    (Path(context["output_dir"]) / SUMMARY).write_text(
        json.dumps(summary, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")
    return dict(records=records, expected_total_rows=len(rows),
                _lilies_source_table=SOURCE, daily_triage_summary=SUMMARY)
