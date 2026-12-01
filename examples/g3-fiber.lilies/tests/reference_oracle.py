from __future__ import annotations

import csv
import math
from pathlib import Path

import pytest
from catboost import CatBoostClassifier, Pool


SLICE = Path(__file__).with_name("sample_slice.csv")
MODEL = (
    Path("D:/Flies/工作与学习/实践/工作台/中科院软研所/7 横向-光纤故障预测/光纤继承")
    / "衰减解决方案/jia_shuaijian_catboost_model.cbm"
)
MODEL_SHA256 = "063ca675e61e470a72bc629bb1a7db8bfbd0dbc8edb4af724a2b697933dc8371"
MODEL_SLOT = ("attenuation_model", MODEL_SHA256, "attenuation_model.cbm")
REQUEST = {"inputs": {"fiber_batch": str(SLICE)}}
REPORT = ("prediction_report", "csv")
LIMITS = {"parent_1310": 0.331, "parent_1550": 0.184, "parent_1625": 0.196, "parent_1383": 0.271}
CAT_HEADERS = ("cross_spool_flag", "has_scrap_flag")
NUMERIC_HEADERS = (
    "draw_speed", "dis_1310", "dis_1550", "dis_1625", "dis_1383",
    *LIMITS, "scrap_count", "scrap_length",
)


def _read_csv(path):
    with path.open(encoding="utf-8-sig", newline="") as stream:
        return list(csv.DictReader(stream))


def _numeric_columns(row):
    numbers = {}
    for key in (*NUMERIC_HEADERS, "inner_missing_flag"):
        try:
            value = float(row[key])
        except ValueError:
            continue
        if math.isfinite(value):
            numbers[key] = value
    return numbers


def expected_batch():
    try:
        MODEL.stat()
    except FileNotFoundError:
        pytest.skip(f"external model is absent: {MODEL}")
    model = CatBoostClassifier().load_model(str(MODEL))
    model_headers = dict(zip((*CAT_HEADERS, *NUMERIC_HEADERS), model.feature_names_))
    assert len(model_headers) == len(model.feature_names_) == 13
    assert model.get_cat_feature_indices() == [0, 1]
    source = _read_csv(SLICE)
    bad_rows, valid_rows, matrix = {}, {}, []
    for row in source:
        spool = row["spool_id"]
        numbers = _numeric_columns(row)
        reasons = {f"missing_category:{model_headers[key]}" for key in CAT_HEADERS
                   if row[key].strip().lower() in ("", "nan")}
        reasons.update(f"missing_or_invalid_number:{model_headers[key]}"
                       for key in NUMERIC_HEADERS if key not in numbers)
        if numbers.get("scrap_length", 0) < 0:
            reasons.add("negative_scrap_length")
        if row["parent_grade"].strip().upper() in ("红", "RED"):
            reasons.add("red_parent_grade")
        if row["parent_grade"].strip().lower() in ("", "nan"):
            reasons.add("missing_parent_grade")
        if numbers.get("inner_missing_flag") != 0:
            reasons.add("inner_end_missing")
        if reasons:
            bad_rows[spool] = reasons
        else:
            valid_rows[spool] = numbers
            matrix.append([*(row[key] for key in CAT_HEADERS), *(numbers[key] for key in NUMERIC_HEADERS)])

    pool = Pool(matrix, cat_features=[0, 1], thread_count=1)
    scores = model.predict_proba(pool, thread_count=1)[:, list(model.classes_).index(1)]
    return source, bad_rows, valid_rows, dict(zip(valid_rows, scores))


def check_result(expected_batch, result, quarantined, report_path):
    source, bad_rows, valid_rows, expected_scores = expected_batch
    threshold = 0.5
    summary = result["summary"]
    assert summary["passed_count"] == len(valid_rows) > 0
    assert summary["quarantined_count"] == result["quarantine_count"] == len(bad_rows) > 0
    assert summary["passed_count"] + summary["quarantined_count"] == len(source)
    assert 120 <= len(source) <= 180
    report = _read_csv(report_path)
    assert [row["spool_id"] for row in report] == [row["spool_id"] for row in source] == [
        f"FIBER-{index:04d}" for index in range(1, len(source) + 1)
    ]
    assert len(quarantined) == len(bad_rows)
    by_spool = {entry["raw_row"]["spool_id"]: entry for entry in quarantined}
    assert by_spool.keys() == bad_rows.keys()
    reasons = set().union(*bad_rows.values())
    assert {"red_parent_grade", "inner_end_missing", "negative_scrap_length",
            "missing_or_invalid_number:父小盘valid1310衰减外实际",
            "missing_or_invalid_number:追溯父小盘过程中有废料长度",
            "missing_or_invalid_number:追溯父小盘过程中有废料数量"} <= reasons
    assert any(row["scrap_count"] == "invalid" and row["spool_id"] in bad_rows for row in source)
    assert any(not row["scrap_length"] and row["spool_id"] in bad_rows for row in source)

    outcomes = set()
    for index, row in enumerate(report):
        spool = row["spool_id"]
        if spool in bad_rows:
            entry = by_spool[spool]
            assert (entry["node_id"], entry["row_index"]) == ("quality_gate", index)
            assert entry["reason"] == entry["raw_row"]["quarantine_reason"] == row["quarantine_reason"]
            assert set(entry["reason"].split("; ")) == bad_rows[spool]
            assert entry["raw_row"]["quarantined"] is True and row["quarantined"] == "True"
            for key in ("probability", "prob_pass", "interval_pass", "inherit_decision"):
                assert entry["raw_row"][key] is None and row[key] == ""
            continue

        probability = float(row["probability"])
        assert 0 <= probability <= 1
        assert probability == pytest.approx(expected_scores[spool], rel=1e-12)
        interval_pass = all(0 <= valid_rows[spool][key] <= limit for key, limit in LIMITS.items())
        prob_pass = bool(expected_scores[spool] >= threshold)
        assert row["interval_pass"] == str(interval_pass)
        assert row["prob_pass"] == str(prob_pass)
        assert row["inherit_decision"] == str(interval_pass and prob_pass)
        assert row["quarantined"] == "False" and row["quarantine_reason"] == ""
        outcomes.add((prob_pass, interval_pass))

    assert outcomes == {(True, True), (True, False), (False, True), (False, False)}
    for boundary in (dict.fromkeys(LIMITS, 0), LIMITS):
        assert any(all(row[key] == bound for key, bound in boundary.items()) for row in valid_rows.values())
    for key in LIMITS:
        assert any({name for name, limit in LIMITS.items() if row[name] > limit} == {key}
                   for row in valid_rows.values())
    assert any(any(row[key] < 0 for key in LIMITS) for row in valid_rows.values())
