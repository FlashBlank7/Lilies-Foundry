from __future__ import annotations

import base64
import hashlib
import io
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import unquote, urlsplit
from zipfile import ZipFile

import anyio
import pytest
from openpyxl import Workbook, load_workbook
from pydantic import ValidationError

from lilies.api import create_app
from lilies.cas import BlobStore
from lilies.cli import main
from lilies.db import Database
from lilies.manifest import InputSlotSpec
from lilies.sandbox import SandboxConfig, SandboxExecutor, SandboxMode
from test_runner import ASSET, SCRIPT, unbound_node, make_package, save_manifest


def exchange(app, method, url, body=None):
    """Exercise the ASGI wire protocol, including streamed binary responses."""
    path = urlsplit(url)
    scope = dict(type="http", asgi={"version": "3.0", "spec_version": "2.4"}, http_version="1.1",
                 method=method, path=unquote(path.path), raw_path=path.path.encode(), root_path="",
                 query_string=path.query.encode(), scheme="http", headers=[(b"content-type", b"application/json")],
                 server=("localhost", 80), client=("test", 1))
    messages = []

    async def communicate():
        sent = False

        async def receive():
            nonlocal sent
            if sent:
                await anyio.sleep_forever()
            sent = True
            return {"type": "http.request", "body": json.dumps(body).encode() if body is not None else b""}

        async def send(message):
            messages.append(message)

        await app(scope, receive, send)

    anyio.run(communicate)
    headers = dict(messages[0]["headers"])
    content = b"".join(m["body"] for m in messages[1:])
    if b"application/json" in headers.get(b"content-type", b"") and b"content-disposition" not in headers:
        content = json.loads(content)
    return messages[0]["status"], content, headers


@pytest.fixture
def station(tmp_path):
    package, doc = make_package(tmp_path)
    doc["nodes"][-1]["config"]["inputs"][0].update(kind="xlsx", sheet_name="Batch")
    save_manifest(package, doc)
    data = tmp_path / "data"
    BlobStore(data).ingest_bytes(ASSET)
    app = create_app(data, SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV), packages_dir=tmp_path)
    return app, package, Database(data / "lilies.db")


def book_bytes():
    book = Workbook()
    book.active.title = "Cover"
    book.active.append(["info"])
    sheet = book.create_sheet("Batch")
    sheet.append([None, "outside", "n", "_unnamed_col_1", None])
    sheet.append([12, 4, "ok", "keep", 11])
    sheet.append([13, 0, "fix", "keep", 22])
    book.create_sheet("Blank").append(["", None])
    buffer = io.BytesIO()
    book.save(buffer)
    return buffer.getvalue()


def upload(app, name, data):
    return exchange(app, "POST", "/api/v1/uploads",
                    dict(filename=name, content_base64=base64.b64encode(data).decode()))[:2]


def wait_run(app, path):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        code, run, _ = exchange(app, "GET", path)
        assert code == 200
        if run["status"] not in ("pending", "running"):
            assert run["status"] == "completed", run["error_message"]
            return run
        time.sleep(.03)
    pytest.fail("worker did not complete")


def test_static_and_catalog(station):
    app, package, _ = station
    for path, mime in (("/", b"text/html"), ("/static/app.js", b"javascript"), ("/static/styles.css", b"text/css")):
        code, data, headers = exchange(app, "GET", path)
        assert code == 200 and mime in headers[b"content-type"]
        assert all(term not in data.lower() for term in (b"draggable", b"ondrop", b"contenteditable", b"monaco", b"workflow builder"))
        if path == "/":
            for name in ("dag-panel", "intake-panel", "quarantine-panel", "results-panel", "btn-rerun-quarantine",
                         "contract-health-badge", "copilot-panel", "copilot-messages", "copilot-input", "btn-copilot-send",
                         "btn-copilot-guide", "btn-copilot-explain"):
                assert f'id="{name}"'.encode() in data
    for path in ("/static/%2e%2e/api.py", "/static/%2e%2e%5capi.py", "/static/index.html"):
        assert exchange(app, "GET", path)[0] == 404
    code, body, _ = exchange(app, "GET", "/api/v1/packages")
    info, = body["packages"]
    assert code == 200 and not body["errors"] and Path(info["package_dir"]) == package
    assert [n["id"] for n in info["nodes"]] == ["form", "compute", "finish"]
    assert info["nodes"][0]["config"]["inputs"][0]["sheet_name"] == "Batch"


@pytest.mark.parametrize("background", [False, True])
def test_review_and_verified_download(station, background, monkeypatch):
    app, package, db = station
    code, file = upload(app, "../batch.xlsx", book_bytes())
    assert code == 200 and file["filename"] == "batch.xlsx"
    assert [s["row_count"] for s in file["sheets"]] == [0, 2, 0]
    assert file["selected_sheet"] == "Cover" and file["headers"] == ["info"]
    url = "/api/v1/uploads/" + file["upload_id"] + "/preview?sheet="
    assert exchange(app, "GET", url + "unknown")[0] == 400
    _, selected, _ = exchange(app, "GET", url + "Batch")
    assert selected["headers"] == ["_unnamed_col_1_", "outside", "n", "_unnamed_col_1", "_unnamed_col_5"]
    assert selected["preview"][1]["outside"] == 0
    body = dict(package_dir=str(package), inputs={"table": {"upload_id": file["upload_id"]}},
                sheet_selections={"table": "Batch"}, column_mappings={"layout": {"outside": "value"}}, params={"minimum": 2})
    runs = "/api/v1/runs"
    entered, release = threading.Event(), threading.Event()
    original = SandboxExecutor.execute

    def delayed(executor, req):
        entered.set()
        assert release.wait(15)
        return original(executor, req)

    monkeypatch.setattr(SandboxExecutor, "execute", delayed)
    code, accepted, _ = exchange(app, "POST", runs + "/async", body)
    path = runs + "/" + accepted["run_id"]
    try:
        assert code == 202 and entered.wait(5)
        assert exchange(app, "GET", path)[1]["status"] == "running"
        assert exchange(app, "GET", path + "/events")[1][-1]["status"] == "running"
    finally:
        release.set()
    parent = wait_run(app, path)
    assert parent["summary"]["passed_count"] == 1
    row, = exchange(app, "GET", path + "/quarantine")[1]
    review = path + "/quarantine/" + str(row["id"])
    assert exchange(app, "PATCH", review, {"updates": {"value": 5, "name": "changed"}})[0] == 400
    assert exchange(app, "PATCH", review.replace(accepted["run_id"], "other"), {"updates": {"value": 5}})[0] == 404
    assert exchange(app, "PATCH", review, {"updates": {"value": 5}})[1]["status"] == "reviewed"
    assert exchange(app, "PATCH", review, {"updates": {"value": 6}})[1]["edited_values"] == {"value": 6}
    Path(file["stored_path"]).unlink()
    code, child, _ = exchange(app, "POST", path + "/quarantine/rerun", {"async_run": background})
    assert code == (202 if background else 200), child
    child_path = runs + "/" + child["run_id"]
    result = wait_run(app, child_path)
    assert result["parent_run_id"] == parent["run_id"] and result["summary"]["passed_count"] == 2
    parent_form = db.checkpoints(parent["run_id"])["form"]
    form = db.checkpoints(child["run_id"])["form"]
    old, new = (f["output"]["inputs"]["table"] for f in (parent_form, form))
    assert old[1]["value"] == 0 and new == [old[0], dict(old[1], value=6)]
    assert form["output"]["params"] == {"minimum": 2}
    book = load_workbook(form["context"]["files"]["table"], read_only=True)
    try:
        assert book["Batch"]["B3"].value == 6 and book["Cover"]["A1"].value == "info"
    finally:
        book.close()
    assert exchange(app, "GET", path + "/quarantine")[1][0]["status"] == "resubmitted"
    assert exchange(app, "POST", path + "/quarantine/rerun", {})[0] == 400
    artifact, = result["artifacts"]
    for key in (str(artifact["id"]), artifact["name"]):
        code, data, headers = exchange(app, "GET", child_path + "/artifacts/" + key + "/download")
        assert code == 200 and hashlib.sha256(data).hexdigest() == artifact["sha256"]
        assert headers[b"content-disposition"] == b'attachment; filename="report.json"'
    uri = "/artifacts/" + str(artifact["id"]) + "/download"
    assert exchange(app, "GET", path + uri)[0] == 404
    outside = db.db_path.parent / "other-report.json"
    outside.write_bytes(Path(artifact["file_path"]).read_bytes())
    with db.connect() as conn:
        conn.execute("UPDATE artifacts SET file_path=? WHERE id=?", (str(outside), artifact["id"]))
    assert exchange(app, "GET", child_path + uri)[0] == 409
    with db.connect() as conn:
        conn.execute("UPDATE artifacts SET file_path=? WHERE id=?", (artifact["file_path"], artifact["id"]))
    Path(artifact["file_path"]).write_bytes(b"changed")
    assert exchange(app, "GET", child_path + uri)[0] == 409


def test_empty_sheet_and_cli_selection(station, tmp_path, capsys):
    app, package, db = station
    path = tmp_path / "input.xlsx"
    path.write_bytes(book_bytes())
    args = ["--data-dir", str(db.db_path.parent), "--sandbox-mode", "subprocess_dev", "run", str(package),
            "--inputs", json.dumps({"table": str(path)}), "--column-mapping", '{"layout":{"outside":"value"}}']
    assert main(args) == 0  # Package default selects Batch.
    assert json.loads(capsys.readouterr().out)["quarantine_count"] == 1
    for name in ("Cover", "Blank", "missing"):
        assert main(args + ["--sheet-selection", json.dumps({"table": name})]) == 1
        assert "input" in capsys.readouterr().err
    doc = json.loads((package / "manifest.json").read_text())
    doc["nodes"][-1]["config"]["inputs"][0]["allow_empty"] = True
    save_manifest(package, doc)
    assert main(args + ["--sheet-selection", '{"table":"Blank"}']) == 0
    assert json.loads(capsys.readouterr().out)["summary"]["passed_count"] == 0
    with pytest.raises(ValidationError):
        InputSlotSpec(key="a", kind="csv", sheet_name="Sheet")


def test_other_uploads_and_invalid_inputs(station, monkeypatch):
    app, package, _ = station
    for name, value in (("a.csv", b"a,b\n1,2\n"), ("a.json", b'[{"a":1,"b":2}]')):
        code, data = upload(app, name, value)
        assert code == 200 and data["headers"] == ["a", "b"] and data["row_count"] == 1
    for name, value in (("x.py", b""), ("broken.xlsx", b"invalid"), ("empty.json", b"{")):
        assert upload(app, name, value)[0] == 400
    assert exchange(app, "POST", "/api/v1/uploads", {"filename": "x.csv", "content_base64": "!"})[0] == 400
    body = dict(package_dir=str(package), inputs={"table": {"upload_id": "../a"}})
    assert exchange(app, "POST", "/api/v1/runs", body)[0] == 400
    monkeypatch.setattr("lilies.api._MAX_UPLOAD", 2)
    assert upload(app, "x.csv", b"123")[0] == 413


def test_one_upload_can_supply_distinct_slots_and_optional_empty_sheet(station):
    app, package, db = station
    doc = json.loads((package / "manifest.json").read_text())
    doc["nodes"] = [doc["nodes"][-1]]
    doc["output_artifacts"] = []
    form = doc["nodes"][0]["config"]
    form["inputs"].append(dict(key="aux", kind="xlsx", sheet_name="Cover"))
    form["column_mappings"].append(dict(table_key="aux", columns=[dict(canonical_name="info", required=False)]))
    save_manifest(package, doc)
    _, file = upload(app, "data.xlsx", book_bytes())
    reference = {"upload_id": file["upload_id"]}
    body = dict(package_dir=str(package), inputs={"table": reference, "aux": reference},
                column_mappings={"layout": {"outside": "value"}, "aux": {"info": "info"}},
                sheet_selections={"aux": "Blank"})
    code, result, _ = exchange(app, "POST", "/api/v1/runs", body)
    assert code == 200, result
    tables = db.checkpoints(result["run_id"])["form"]["output"]["inputs"]
    assert tables["aux"] == [] and [row["value"] for row in tables["table"]] == [4, 0]


def test_branch_review_keeps_independent_intake_and_claims_once(station):
    app, package, db = station
    doc = json.loads((package / "manifest.json").read_text())
    doc["nodes"].append(dict(id="other", type="input_form", config=dict(inputs=[dict(key="table", kind="records")])))
    save_manifest(package, doc)
    runs = "/api/v1/runs"
    original = [{"v": 4, "n": "ok"}, {"v": 0, "n": "review"}]
    code, result, _ = exchange(app, "POST", runs, dict(package_dir=str(package), inputs={"table": original}))
    assert code == 200
    parent = runs + "/" + result["run_id"]
    row, = exchange(app, "GET", parent + "/quarantine")[1]
    assert exchange(app, "PATCH", parent + "/quarantine/" + str(row["id"]), {"updates": {"value": 3}})[0] == 200
    with ThreadPoolExecutor(2) as pool:
        calls = [pool.submit(exchange, app, "POST", parent + "/quarantine/rerun", {}) for _ in range(2)]
        responses = [call.result() for call in calls]
    assert sorted(r[0] for r in responses) == [200, 400]
    child = next(body for status, body, _ in responses if status == 200)
    checkpoints = db.checkpoints(child["run_id"])
    assert child["summary"]["passed_count"] == 2
    assert checkpoints["form"]["output"]["inputs"]["table"][1]["value"] == 3
    assert checkpoints["other"]["output"]["inputs"]["table"] == original


def test_async_rejects_unbound_node_and_wrong_upload_kind(station):
    app, package, _ = station
    _, file = upload(app, "data.csv", b"v,n\n1,ok")
    body = dict(package_dir=str(package), inputs={"table": {"upload_id": file["upload_id"]}})
    assert exchange(app, "POST", "/api/v1/runs/async", body)[0] == 400
    doc = json.loads((package / "manifest.json").read_text())
    doc["nodes"].append(unbound_node())
    save_manifest(package, doc)
    body["inputs"] = {"table": [{"v": 4, "n": "ok"}]}
    assert exchange(app, "POST", "/api/v1/runs/async", body)[0] == 503


def test_headerless_sheet_recent_upload_and_frozen_row_edit(station):
    app, package, db = station
    book = Workbook()
    batch = book.active
    batch.title = "Batch"
    batch["G1"] = ""
    batch["A3"], batch["C3"] = 4, "ok"
    batch["B4"] = "=1+1"  # No cached value in the intake view.
    batch["A5"], batch["C5"] = 0, "fix"
    book.create_sheet("Blank")["G4"] = ""
    stream = io.BytesIO()
    book.save(stream)
    book.close()
    assert exchange(app, "GET", "/api/v1/uploads")[1] == []
    _, older = upload(app, "first.csv", b"a\n1")
    code, source = upload(app, "batch.xlsx", stream.getvalue())
    assert code == 200
    code, recent, _ = exchange(app, "GET", "/api/v1/uploads")
    assert code == 200 and [r["upload_id"] for r in recent] == [source["upload_id"], older["upload_id"]]
    assert recent[0] == {key: source[key] for key in ("upload_id", "filename", "kind", "sheets", "headers", "row_count")}
    headers = ["_unnamed_col_1", "_unnamed_col_2", "_unnamed_col_3"]
    assert source["headers"] == headers and source["row_count"] == 2
    assert source["sheets"][1] == dict(name="Blank", headers=[], row_count=0)
    preview = exchange(app, "GET", f"/api/v1/uploads/{source['upload_id']}/preview?sheet=Batch")[1]
    assert preview["preview"] == [dict(zip(headers, values)) for values in ((4, None, "ok"), (0, None, "fix"))]
    code, run, _ = exchange(app, "POST", "/api/v1/runs", dict(package_id="demo", inputs={"table": {
        "upload_id": source["upload_id"]}}, column_mappings={"layout": {headers[0]: "value", headers[2]: "name"}}))
    assert code == 200 and run["quarantine_count"] == 1
    path = f"/api/v1/runs/{run['run_id']}/quarantine"
    row, = exchange(app, "GET", path)[1]
    assert exchange(app, "PATCH", f"{path}/{row['id']}", {"updates": {"value": 9}})[0] == 200
    code, child, _ = exchange(app, "POST", path + "/rerun", {})
    assert code == 200 and child["quarantine_count"] == 0
    frozen = load_workbook(db.checkpoints(child["run_id"])["form"]["context"]["files"]["table"], read_only=True)
    try:
        assert [frozen["Batch"][cell].value for cell in ("A3", "A4", "A5")] == [4, None, 9]
        assert frozen["Batch"]["B4"].value == "=1+1"
    finally:
        frozen.close()


def test_worksheet_width_includes_data_beyond_header_and_dimensions(station):
    app, _, db = station
    book = Workbook()
    sheet = book.active
    sheet.title = "Batch"
    sheet.append(["ID"])
    sheet.append([1, 9])
    sheet["D2"].number_format = "0"
    original, adjusted = io.BytesIO(), io.BytesIO()
    book.save(original)
    book.close()
    with ZipFile(original) as source, ZipFile(adjusted, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                assert b'<dimension ref="A1:D2"' in data
                data = data.replace(b'<dimension ref="A1:D2"', b'<dimension ref="A1:A2"')
            target.writestr(name, data)
    code, file = upload(app, "wide.xlsx", adjusted.getvalue())
    assert code == 200 and file["headers"] == ["ID", "_unnamed_col_2"]
    token = file["upload_id"]
    preview = exchange(app, "GET", f"/api/v1/uploads/{token}/preview")[1]
    assert preview["preview"] == [{"ID": 1, "_unnamed_col_2": 9}]
    code, run, _ = exchange(app, "POST", "/api/v1/runs", dict(
        package_id="demo", inputs={"table": {"upload_id": token}},
        column_mappings={"layout": {"ID": "name", "_unnamed_col_2": "value"}}))
    assert code == 200, run
    form = db.checkpoints(run["run_id"])["form"]
    assert form["output"]["inputs"]["table"] == [{"name": "1", "value": 9, "units": 1}]


@pytest.mark.parametrize("has_header", [True, False])
def test_sparse_worksheet_with_empty_xml_row(station, has_header):
    app, _, _ = station
    book = Workbook()
    if has_header:
        book.active["A1"] = "value"
    book.active["A4"] = 7
    original, sparse = io.BytesIO(), io.BytesIO()
    book.save(original)
    book.close()
    with ZipFile(original) as source, ZipFile(sparse, "w") as target:
        for name in source.namelist():
            data = source.read(name)
            if name == "xl/worksheets/sheet1.xml":
                assert b'<row r="4">' in data
                data = data.replace(b'<row r="4">', b'<row r="3"/><row r="4">')
            target.writestr(name, data)
    code, file = upload(app, "sparse.xlsx", sparse.getvalue())
    assert code == 200
    key = "value" if has_header else "_unnamed_col_1"
    expected = ([{key: None}] * 2 if has_header else []) + [{key: 7}]
    assert file["headers"] == [key]
    assert file["row_count"] == len(expected) and file["preview"] == expected


REBUILT_ROWS = "[{str(k): v for k, v in row.items()} for row in reversed(rows)]"


@pytest.mark.parametrize("reversed_rows, legacy", [
    ("rows[::-1]", False), ("[dict(row) for row in reversed(rows)]", False),
    pytest.param(REBUILT_ROWS, False, id="rebuilt-dicts"),
    pytest.param(REBUILT_ROWS, True, id="legacy-output-position"),
    ("[dict(zip(rows[0], r.values()), source_row_index=i) for i, r in reversed(list(enumerate(rows)))]", False),
    ("[dict(value=r['value'], name=r['name'], units=r['units'], flag=r['flag'], source_row_index=i) "
     "for i, r in reversed(list(enumerate(rows)))]", False),
])
def test_review_uses_original_row_after_reorder(station, reversed_rows, legacy):
    app, package, db = station
    (package / "steps/compute.py").write_text(SCRIPT.replace('"records": rows', '"records": ' + reversed_rows),
                                              encoding="utf-8")
    body = dict(package_id="demo", inputs={"table": [{"v": 5, "n": "A"}, {"v": 0, "n": "B"}]})
    code, run, _ = exchange(app, "POST", "/api/v1/runs/async", body)
    assert code == 202
    base = "/api/v1/runs/" + run["run_id"]
    assert wait_run(app, base)["summary"]["quarantined_count"] == 1
    row, = exchange(app, "GET", base + "/quarantine")[1]
    assert (row["row_index"], row["source_row_index"], row["raw_row"]["name"]) == (0, 1, "B")
    if legacy:
        with db.connect() as conn:
            conn.execute("UPDATE quarantine_rows SET source_row_index=row_index WHERE id=?", (row["id"],))
    assert exchange(app, "PATCH", f"{base}/quarantine/{row['id']}", {"updates": {"value": 8}})[0] == 200
    code, child, _ = exchange(app, "POST", base + "/quarantine/rerun", {})
    assert code == 200 and child["quarantine_count"] == 0
    records = db.checkpoints(child["run_id"])["form"]["output"]["inputs"]["table"]
    assert [(r["name"], r["value"]) for r in records] == [("A", 5), ("B", 8)]


@pytest.mark.parametrize("names, output_name", [(("B", "B"), "B"), (("A", "B"), "missing")])
def test_review_rerun_rejects_unmapped_rows(station, names, output_name):
    app, package, _ = station
    rebuilt = "[dict(value=r['value'], name=%r, units=r['units'], flag=r['flag']) for r in rows]" % output_name
    (package / "steps/compute.py").write_text(SCRIPT.replace('"records": rows', '"records": ' + rebuilt), encoding="utf-8")
    runs = "/api/v1/runs"
    body = dict(package_id="demo", inputs={"table": [{"v": 0, "n": name} for name in names]})
    code, run, _ = exchange(app, "POST", runs, body)
    assert code == 200, run
    path = f"{runs}/{run['run_id']}/quarantine"
    rows = exchange(app, "GET", path)[1]
    assert [row["source_row_index"] for row in rows] == [-1, -1]
    code, reviewed, _ = exchange(app, "PATCH", f"{path}/{rows[0]['id']}", {"updates": {"value": 8}})
    assert code == 200 and reviewed["source_row_index"] == -1
    assert exchange(app, "POST", path + "/rerun", {})[0] == 409
    assert exchange(app, "GET", path)[1][0]["status"] == "reviewed"
    assert len(exchange(app, "GET", runs)[1]["runs"]) == 1


@pytest.mark.parametrize("endpoint", ["/api/v1/runs", "/api/v1/runs/async"])
def test_catalog_boundary_and_preflight_before_connectors(tmp_path, endpoint):
    root = tmp_path / "deployed"
    package, doc = make_package(root)
    outside, _ = make_package(tmp_path)
    app = create_app(tmp_path / "data", packages_dir=root)
    assert exchange(app, "POST", "/api/v1/packages", dict(package_dir=str(outside)))[0] == 403
    assert exchange(app, "POST", endpoint, dict(package_dir=str(outside), inputs={}))[0] == 403
    assert exchange(app, "POST", endpoint, dict(package_id="missing", inputs={}))[0] == 404
    assert exchange(app, "POST", endpoint, dict(package_id="demo", package_dir=str(package), inputs={}))[0] == 400
    assert exchange(app, "POST", endpoint, dict(package_id="demo", inputs={}, output_dir=str(tmp_path / "export")))[0] == 403
    assert exchange(app, "POST", endpoint, dict(package_id="demo", inputs={"table": str(tmp_path / "data.csv")}))[0] == 403
    doc["connector_slots"] = [dict(slot="unbound")]
    doc["nodes"].append(dict(id="remote", type="http_step", config=dict(
        connector_slot="unbound", method="GET", path="/items")))
    doc["nodes"].append(dict(unbound_node(), depends_on=["remote", "compute"]))
    save_manifest(package, doc)
    code, error, _ = exchange(app, "POST", endpoint, dict(package_id="demo", inputs={}))
    assert code == 503
    if endpoint.endswith("/async"):
        assert exchange(app, "GET", "/api/v1/runs")[1]["runs"] == []
    else:
        base = "/api/v1/runs/" + error["detail"]["run_id"]
        assert exchange(app, "GET", base + "/operations")[1] == []
        event, = exchange(app, "GET", base + "/events")[1]
        assert (event["node_id"], event["status"]) == ("unbound", "failed")
