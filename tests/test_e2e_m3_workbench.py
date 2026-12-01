from __future__ import annotations

import csv
import hashlib
import io
import json
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from openpyxl import load_workbook

from lilies.api import create_app
from lilies.cas import BlobStore
from lilies.manifest import load_package
from lilies.sandbox import SandboxConfig, SandboxMode
from test_e2e_g3_fiber import ORACLE as FIBER, PACKAGE as FIBER_PACKAGE
from test_e2e_t_smoke import EXAMPLES, load_oracle
from test_workbench_api import exchange, upload


JEWELRY_PACKAGE = EXAMPLES / "g2-jewelry.lilies"
JEWELRY = load_oracle(JEWELRY_PACKAGE)
RUNS = "/api/v1/runs"


@pytest.fixture
def workbench(tmp_path):
    return create_app(tmp_path, SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV), packages_dir=EXAMPLES)


def request(app, method, path, body=None, status=200):
    actual, data, _ = exchange(app, method, path, body)
    assert actual == status, data
    return data


def catalog_package(app, package):
    catalog = request(app, "GET", "/api/v1/packages")
    assert not catalog["errors"]
    info, = [item for item in catalog["packages"] if Path(item["package_dir"]) == package]
    return info


def verified_download(app, result, name):
    artifact, = [a for a in result["artifacts"] if a["name"] == name]
    url = f"{RUNS}/{result['run_id']}/artifacts/{artifact['id']}/download"
    status, data, headers = exchange(app, "GET", url)
    assert status == 200 and isinstance(data, bytes)
    assert artifact["sha256"] == hashlib.sha256(data).hexdigest()
    assert len(data) == artifact["size_bytes"] == int(headers[b"content-length"])
    assert headers[b"content-disposition"] == f'attachment; filename="{name}.{artifact["kind"]}"'.encode()
    return data


def preview(app, upload_id, sheet):
    return request(app, "GET", f"/api/v1/uploads/{upload_id}/preview?sheet={quote(sheet)}")


def assert_workbook(data, expected):
    book = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        assert book.sheetnames == ["Summary", "Customers", "Promotions", "Daily"]
        summary = iter(book["Summary"].values)
        assert next(summary) == ("metric", "value")
        assert dict(summary) == pytest.approx(expected["summary"], rel=1e-12, abs=1e-10)
        for tab, section, key in (("Customers", "segments", "customer_type"),
                                  ("Promotions", "promo_categories", "promo_category"),
                                  ("Daily", "daily", "ship_date")):
            rows = iter(book[tab].values)
            columns = next(rows)
            assert columns[0] == key and len(columns) == len(set(columns))
            actual = [dict(zip(columns, row)) for row in rows]
            assert len(actual) == len(expected[section])
            for found, wanted in zip(actual, expected[section]):
                assert found.pop(key) == wanted[key]
                assert found == pytest.approx({k: v for k, v in wanted.items() if k != key},
                                              rel=1e-12, abs=1e-10)
    finally:
        book.close()


def run_jewelry(app, body, expected, invalid):
    result = request(app, "POST", RUNS, body)
    summary = result["summary"]
    assert result["status"] == "completed" and summary["conservation_passed"] is True
    assert summary["passed_count"] == expected["summary"]["line_count"]
    assert result["quarantine_count"] == summary["quarantined_count"] == len(invalid) == 4
    assert summary["nodes"]["quality_gate"]["rows_in"] == summary["passed_count"] + len(invalid)
    path = f"{RUNS}/{result['run_id']}"
    rows = request(app, "GET", path + "/quarantine")
    assert [row["row_index"] for row in rows] == invalid
    assert [row["reason"] for row in rows] == ["order_no", "retail_price", "ship_date", "gross_profit"]
    assert all(row["status"] == "pending" for row in rows)
    report = json.loads(verified_download(app, result, "promo_metrics"))
    assert report == expected
    assert summary["step_numbers"]["analyze_promo"] == expected["summary"]
    assert_workbook(verified_download(app, result, "promo_kpi_report"), expected)
    return report


def changed_retail_amount():
    book = load_workbook(JEWELRY.STANDARD)
    try:
        sheet = book[JEWELRY.TRANSACTIONS]
        columns = {cell.value: cell.column for cell in sheet[1]}
        for i, row in enumerate(sheet.iter_rows(min_row=2, values_only=True), start=2):
            values = {name: row[index - 1] for name, index in columns.items()}
            retail = values["RTLPC_C"]
            if (values["VIP标记"] and values["促销代码"] and type(retail) in (int, float)
                    and retail + values["折扣金额"] > 0):
                sheet.cell(i, columns["RTLPC_C"]).value = retail + 1000
                day = values["发货日期"]
                output = io.BytesIO()
                book.save(output)
                return output.getvalue(), day.date().isoformat() if hasattr(day, "date") else day
    finally:
        book.close()
    pytest.fail("fixture has no positive VIP promotion line")


def test_jewelry_workbench_header_swap_and_numeric_recomputation(workbench):
    info = catalog_package(workbench, JEWELRY_PACKAGE)
    assert [node["id"] for node in info["nodes"]] == ["intake", "analyze_promo", "quality_gate"]
    assert [slot["sheet_name"] for slot in info["nodes"][0]["config"]["inputs"]] == [
        JEWELRY.TRANSACTIONS, JEWELRY.LOOKUP,
    ]
    expected, invalid = JEWELRY.expected_metrics()
    reports = []
    for file, names, config in (
        (JEWELRY.STANDARD, ["说明页", JEWELRY.TRANSACTIONS, JEWELRY.LOOKUP, "备注空表"], {}),
        (JEWELRY.ERP, ["Cover_Empty", *JEWELRY.ERP_SHEETS.values(), "备注空表"],
         dict(sheet_selections=JEWELRY.ERP_SHEETS, column_mappings=JEWELRY.ERP_MAPPINGS)),
    ):
        status, source = upload(workbench, file.name, file.read_bytes())
        assert status == 200, source
        assert [sheet["name"] for sheet in source["sheets"]] == names
        assert source["selected_sheet"] == names[0] and source["row_count"] == 0
        assert source["sheets"][3]["row_count"] == 0 and source["sheets"][3]["headers"]
        upload_id = source["upload_id"]
        transaction = preview(workbench, upload_id, names[1])
        lookup = preview(workbench, upload_id, names[2])
        assert transaction["row_count"] == expected["summary"]["line_count"] + len(invalid)
        assert 200 <= transaction["row_count"] <= 280
        blanks = [key for key in transaction["headers"] if key.startswith("_unnamed_col_")]
        assert blanks and all(row[key] is None for row in transaction["preview"] for key in blanks)
        assert lookup["row_count"] > 1
        if config:
            columns = JEWELRY.ERP_MAPPINGS["transactions"]
            shuffled = [header for header in transaction["headers"] if header in columns]
            assert set(shuffled) == columns.keys() and shuffled != list(columns)
            assert set(lookup["headers"]) == JEWELRY.ERP_MAPPINGS["promo_lookup"].keys()
        body = dict(package_dir=info["package_dir"],
                    inputs={slot: {"upload_id": upload_id} for slot in ("transactions", "promo_lookup")}, **config)
        if config:
            unmapped = {key: value for key, value in body.items() if key != "column_mappings"}
            failure = request(workbench, "POST", RUNS, unmapped, status=400)["detail"]
            assert "missing required column 'order_no'" in failure["error"]
            events = request(workbench, "GET", f"{RUNS}/{failure['run_id']}/events")
            assert [(event["node_id"], event["status"]) for event in events if event["status"] != "queued"] == [
                ("intake", "running"), ("intake", "failed"),
            ]
        reports.append(run_jewelry(workbench, body, expected, invalid))
    standard, erp = reports
    assert standard == erp
    assert len(standard["daily"]) > 1 and standard["summary"]["return_line_count"] > 0
    assert all(segment["valid_order_count"] > 0 for segment in standard["segments"])
    assert {row["promo_category"] for row in standard["promo_categories"]} >= {"满减促销", "常规折扣", "无促销"}

    data, day = changed_retail_amount()
    status, source = upload(workbench, JEWELRY.STANDARD.name, data)
    assert status == 200, source
    body = dict(package_dir=info["package_dir"],
                inputs={slot: {"upload_id": source["upload_id"]} for slot in ("transactions", "promo_lookup")})
    corrected, invalid = JEWELRY.expected_metrics(io.BytesIO(data))
    revised = run_jewelry(workbench, body, corrected, invalid)
    assert revised["summary"]["sales"] - standard["summary"]["sales"] == pytest.approx(1000)
    assert revised["summary"]["margin"] != standard["summary"]["margin"]
    for section, key in (("segments", "customer_type"), ("promo_categories", "promo_category"), ("daily", "ship_date")):
        changes = {after[key]: after["sales"] - before["sales"]
                   for before, after in zip(standard[section], revised[section]) if after["sales"] != before["sales"]}
        delta, = changes.values()
        assert delta == pytest.approx(1000)
        if section == "daily":
            assert set(changes) == {day}


def wait_for_run(app, run_id, nodes, passed, quarantined):
    path = f"{RUNS}/{run_id}"
    wanted_history = ([(node, "queued") for node in nodes]
                      + [(node, state) for node in nodes for state in ("running", "completed")])
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        events = request(app, "GET", path + "/events")
        run = request(app, "GET", path + "?compact=true")
        if run["status"] in ("pending", "running"):
            assert [(event["node_id"], event["status"]) for event in events] == wanted_history[:len(events)]
            time.sleep(0.03)
            continue
        assert run["status"] == "completed", run["error_message"]
        events = request(app, "GET", path + "/events")
        assert [(event["node_id"], event["status"]) for event in events] == wanted_history
        assert (events[-1]["rows_in"], events[-1]["rows_out"], events[-1]["rows_quarantined"]) == (
            passed + quarantined, passed, quarantined,
        )
        summary = run["summary"]
        assert (summary["passed_count"], summary["quarantined_count"]) == (passed, quarantined)
        assert summary["conservation_passed"] is True
        return run
    pytest.fail(f"workflow did not finish: {run_id}")


def test_fiber_workbench_reviews_and_reruns_with_real_model(workbench, tmp_path):
    info = catalog_package(workbench, FIBER_PACKAGE)
    nodes = [node["id"] for node in info["nodes"]]
    model, = load_package(FIBER_PACKAGE).manifest.model_slots
    store = BlobStore(tmp_path)
    blob = store.ingest_file(FIBER.MODEL, expected_sha256=model.sha256)
    assert blob.path == store.resolve(model.sha256, verify=True)
    assert blob.path.stat().st_mode & 0o222 == 0
    status, source = upload(workbench, FIBER.SLICE.name, FIBER.SLICE.read_bytes())
    assert status == 200 and source["row_count"] == 171
    body = dict(package_dir=info["package_dir"], inputs={"fiber_batch": {"upload_id": source["upload_id"]}})
    parent = request(workbench, "POST", RUNS + "/async", body, status=202)
    assert parent["status"] == "running"
    wait_for_run(workbench, parent["run_id"], nodes, 34, 137)
    quarantine = f"{RUNS}/{parent['run_id']}/quarantine"
    rows = request(workbench, "GET", quarantine)
    assert len(rows) == 137 and all(row["status"] == "pending" for row in rows)
    by_spool = {row["raw_row"]["spool_id"]: row for row in rows}
    repairs = {"FIBER-0159": {"追溯父小盘过程中有废料数量": 0}, "FIBER-0162": {"inner_missing_flag": 0}}
    first = by_spool[next(iter(repairs))]
    assert "spool_id" not in first["editable_columns"]
    request(workbench, "PATCH", f"{quarantine}/{first['id']}", {"updates": {"spool_id": "invalid"}}, status=400)
    for spool, changes in repairs.items():
        row = by_spool[spool]
        assert changes.keys() <= set(row["editable_columns"])
        reviewed = request(workbench, "PATCH", f"{quarantine}/{row['id']}", {"updates": changes})
        assert reviewed["status"] == "reviewed" and reviewed["edited_values"] == changes
    accepted = request(workbench, "POST", quarantine + "/rerun", {"async_run": True}, status=202)
    child = wait_for_run(workbench, accepted["run_id"], nodes, 36, 135)
    assert child["parent_run_id"] == parent["run_id"]
    rejected = request(workbench, "GET", f"{RUNS}/{child['run_id']}/quarantine")
    assert {row["raw_row"]["spool_id"] for row in rejected} == by_spool.keys() - repairs.keys()
    previous = request(workbench, "GET", quarantine)
    assert {row["raw_row"]["spool_id"] for row in previous if row["status"] == "resubmitted"} == repairs.keys()
    content = verified_download(workbench, child, "prediction_report").decode("utf-8-sig")
    report = {row["spool_id"]: row for row in csv.DictReader(io.StringIO(content))}
    for spool, changes in repairs.items():
        assert report[spool]["quarantined"] == "False"
        assert 0 <= float(report[spool]["probability"]) <= 1
        assert {field: float(report[spool][field]) for field in changes} == changes
