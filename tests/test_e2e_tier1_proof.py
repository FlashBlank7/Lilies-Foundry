"""Tier 1 proof against the read-only external industrial archives."""
import ast
import csv
import hashlib
import io
import json
import os
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from zipfile import ZipFile

import pytest
import zstandard
from openpyxl import load_workbook

from lilies.api import create_app
from lilies.cas import BlobStore
from lilies.db import Database
from lilies.sandbox import SandboxConfig, SandboxMode
from test_workbench_api import exchange, upload


ROOT = Path(__file__).resolve().parents[1]
EXAMPLES = ROOT / "examples"
LEDGER = Path("D:/Flies/工作与学习/实践/工作台/中科院软研所/2025/对账.zip")
ARCHIVE = Path("G:/CodeField/lilies-migration/migration-input/Lilies-migration-20261031.tar.zst")
PRESSURE_ZIP = "倒装焊接工艺优化项目.zip"
SCHEDULE_ZIP = "成都灯塔工厂标段1场景2.zip"


@pytest.fixture(scope="session")
def archives(tmp_path_factory):
    dest = tmp_path_factory.mktemp("archives")
    digests = {PRESSURE_ZIP: "826ad3c5f298cd50effa349c34bfcc961c0ca3c637aaf360ef4e556a9194a3ba",
               SCHEDULE_ZIP: "fb1c4a0530aa0505114cf40394d514b9087a71601f8ad4840a411c7864836039"}
    with ARCHIVE.open("rb") as raw, zstandard.ZstdDecompressor().stream_reader(raw) as decoded:
        with tarfile.open(fileobj=decoded, mode="r|", bufsize=1024 * 1024) as tar:
            for member in tar:
                name = member.name.rsplit("/", 1)[-1]
                if not member.isfile() or name not in digests or "/originals/" not in member.name:
                    continue
                target = dest / name
                with tar.extractfile(member) as source, target.open("xb") as out:
                    shutil.copyfileobj(source, out)
                assert hashlib.sha256(target.read_bytes()).hexdigest() == digests.pop(name)
                if not digests:
                    break
    assert not digests, f"Missing archive members: {list(digests)}"
    return dest


def member_name(info):
    if info.flag_bits & 0x800:
        return info.filename
    return info.filename.encode("cp437").decode("utf8", errors="replace")


def member_bytes(archive, suffix):
    member, = [info for info in archive.infolist() if member_name(info).endswith(suffix)]
    return archive.read(member)


def run_workflow(entry, package_id, tmp_path, inputs):
    package = EXAMPLES / (package_id + ".lilies")
    data = tmp_path / "data"
    if entry == "cli":
        payload = tmp_path / "inputs.json"
        payload.write_text(json.dumps(inputs, default=str), encoding="utf8")
        env = dict(os.environ, PYTHONPATH=str(ROOT / "src"), PYTHONIOENCODING="utf-8")
        proc = subprocess.run([sys.executable, "-m", "lilies.cli", "--data-dir", str(data),
                               "--sandbox-mode", "subprocess_dev", "run", str(package), "--inputs", "@" + str(payload)],
                              cwd=tmp_path, capture_output=True, encoding="utf8", env=env, timeout=330)
        assert proc.returncode == 0, proc.stderr
        result = json.loads(proc.stdout)
    else:
        app = create_app(data, SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV), packages_dir=EXAMPLES)
        uploaded = {}
        request = {}
        for slot, value in inputs.items():
            if isinstance(value, Path):
                if value not in uploaded:
                    code, file = upload(app, value.name, value.read_bytes())
                    assert code == 200, file.get("detail")
                    uploaded[value] = {"upload_id": file["upload_id"]}
                value = uploaded[value]
            request[slot] = value
        code, result, _ = exchange(app, "POST", "/api/v1/runs", dict(package_id=package_id, inputs=request))
        assert code == 200, result.get("detail")
    assert result["status"] == "completed" and result["summary"]["conservation_passed"]
    db = Database(data / "lilies.db")
    rejected = db.get_quarantine_rows(result["run_id"])
    assert result["quarantine_count"] == len(rejected)
    paths = {}
    for artifact in result["artifacts"]:
        path = Path(artifact["file_path"])
        assert path.stat().st_size == artifact["size_bytes"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == artifact["sha256"]
        paths[artifact["name"]] = path
    if entry == "api":
        base = "/api/v1/runs/" + result["run_id"]
        assert exchange(app, "GET", base + "/quarantine")[:2] == (200, rejected)
        for name, path in paths.items():
            assert exchange(app, "GET", base + "/artifacts/" + name + "/download")[:2] == (200, path.read_bytes())
    return paths, rejected


@pytest.mark.parametrize("entry", ["cli", "api"])
def test_supplier_settlements(entry, tmp_path):
    with ZipFile(LEDGER) as archive:
        source = tmp_path / "1.xlsx"
        source.write_bytes(member_bytes(archive, "/1.xlsx"))
    package_id = "d02-supplier-recon"
    input_file = source
    if entry == "api":
        # Full-workbook upload inventory also validates the unrelated, header-invalid Sheet1.
        input_file = tmp_path / "settlement.xlsx"
        runpy.run_path(str(EXAMPLES / (package_id + ".lilies") / "prepare_upload.py"))["prepare_upload"](source, input_file)
    paths, rejected = run_workflow(entry, package_id, tmp_path, dict.fromkeys(("statement", "orders", "refunds"), input_file))
    audit = json.loads(paths["reconciliation_audit"].read_text(encoding="utf8"))
    assert {key: Decimal(value) for key, value in audit["totals"].items()} == {
        "本期销售金额": Decimal("216214.67"), "本期结款金额": Decimal("198898.2478"),
        "订单发货小计": Decimal("211949.67"), "服务费": Decimal("14944.6062")}
    assert audit["supplier_count"] == 41
    assert len(rejected) == 14
    assert {r["reason"] for r in rejected} == {"unmatched_after_sales_supplier"}
    assert sum(Decimal(str(r["raw_row"]["审批金额"])) for r in rejected) == Decimal(audit["unmatched_refund"]) == Decimal("1947.96")

    book = load_workbook(source, read_only=True, data_only=True)
    bundle = load_workbook(paths["supplier_settlements_bundle"], read_only=True, data_only=True)
    try:
        statement = list(book["结款对账单"].values)
        names = [r[1] for r in statement[3:44]]
        orders = list(book["订单核算明细"].values)
        refunds = list(book["线上售后"].values)
        assert [r["source_row_index"] for r in rejected] == [
            i for i, row in enumerate(refunds[1:]) if any(v is not None for v in row) and row[12] not in names]
        counts = list(bundle["供应商目录"].values)[1:]
        assert [r[1] for r in counts] == names and len(bundle.sheetnames) == 1 + 3 * 41
        assert sum(r[2] for r in counts) == 682 and sum(r[2] > 0 for r in counts) == 40
        assert sum(r[3] for r in counts) == 100 and sum(r[3] > 0 for r in counts) == 22
        for i, supplier, _, _ in counts:
            for title, raw_header, expected_rows in (
                ("结款对账单", statement[2], [statement[i+2]]),
                ("订单核算明细", orders[0], [r for r in orders[1:] if r[0] == supplier]),
                ("线上售后", refunds[0], [r for r in refunds[1:] if r[12] == supplier]),
            ):
                rows = iter(bundle[f"{i:02}-{title}"].values)
                header = list(next(rows))
                cols = [c for c in raw_header if c is not None]
                assert set(header) == set(cols)
                positions = [header.index(c) for c in cols]
                def values(row):
                    # Intake represents a whitespace-only note as an empty cell.
                    return tuple(None if isinstance(v, str) and not v.strip() else
                                 v.isoformat() if hasattr(v, "isoformat") else v for v in row)
                actual = [values([r[j] if j < len(r) else None for j in positions]) for r in rows]
                assert actual == [values(r[:len(cols)]) for r in expected_rows]
    finally:
        bundle.close()
        book.close()


CASES = {"ceshi.txt": (1, 3, 1, 0, "0.125"), "01_full_schedule.json": (19, 72, 16, 2, "0.0456"),
         "02_force_priority.json": (6, 24, 4, 0, "0.275")}
SCHEDULE = EXAMPLES / "p04-ingot-cut.lilies"


@pytest.mark.parametrize("script", [
    EXAMPLES / "d02-supplier-recon.lilies/steps/split_settlement.py",
    SCHEDULE / "steps/cut_and_schedule.py",
    EXAMPLES / "p01-flipchip.lilies/steps/optimize_pressure.py",
], ids=lambda path: path.stem)
def test_step_imports_available_in_image(script):
    # Python 3.9 (the archive-oracle host) predates sys.stdlib_module_names.
    stdlib = getattr(sys, "stdlib_module_names", {
        "__future__", "bisect", "collections", "copy", "csv", "dataclasses", "datetime", "decimal",
        "itertools", "json", "logging", "math", "numbers", "pathlib", "pickle", "re", "time",
        "traceback", "typing", "uuid",
    })
    imports = set()
    for node in ast.walk(ast.parse(script.read_text(encoding="utf8"))):
        if isinstance(node, ast.Import):
            imports.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"Unexpected relative import at {script.name}:{node.lineno}"
            imports.add(node.module.split(".")[0])
    assert not imports - stdlib - {"pandas", "numpy", "openpyxl"}


def test_schedule_dto_contract():
    from typing import Dict, List, Optional

    step = runpy.run_path(str(SCHEDULE / "steps/cut_and_schedule.py"))
    class Table(step["BaseModel"]):
        active: bool
        counts: Dict[str, List[Optional[int]]]

    dto = Table(active="off", counts={"a": ["2.0", None, 3.0]}, unrelated="ignore")
    assert dto.active is False and dto.counts == {"a": [2, None, 3]}
    assert type(dto.counts["a"][0]) is type(dto.counts["a"][2]) is int
    for invalid in ({"active": "maybe", "counts": {}}, {"active": 2, "counts": {}},
                    {"active": True, "counts": {"a": [2.1]}}, {"active": True, "counts": {"a": "2"}},
                    {"active": False}, {"active": None, "counts": {}}):
        with pytest.raises(ValueError):
            Table(**invalid)

    order = dict(OrderNo="O", Specification="S", LengthMin="810", LengthMax=820, WholeBarCount="1")
    req = step["SchedulingRequest"](Orders=[order], RawBars=[])
    item, = req.Orders
    assert type(item.LengthMin) is float and type(item.WholeBarCount) is int
    assert req.model_dump(exclude={"RawBars"}) == {"InventoryBars": [], "Orders": [item.model_dump()]}
    assert req.InventoryBars is not step["SchedulingRequest"](Orders=[], RawBars=[]).InventoryBars
    for change in (dict(OrderNo=123), dict(LengthMin=0), dict(WholeBarCount=-1), dict(LengthMax=810)):
        with pytest.raises(ValueError):
            step["ProductionOrder"](**{**order, **change})
    for width in ("nan", "inf", -1):
        with pytest.raises(ValueError):
            step["EquipmentCuttingRule"](JDEquipmentNumber="M", WastageLength=width)


@pytest.fixture(scope="module", params=CASES)
def schedule_case(request, archives, tmp_path_factory):
    folder = tmp_path_factory.mktemp("banger14")
    case = request.param
    with ZipFile(archives / SCHEDULE_ZIP) as archive:
        raw = member_bytes(archive, "/banger14/" + ("" if case == "ceshi.txt" else "test_data/") + case)
        for module in ("api_v2", "config", "cutting_engine", "scheduling_engine", "shared_models", "models", "v5_mes_api"):
            (folder / (module + ".py")).write_bytes(member_bytes(archive, "/banger14/" + module + ".py"))
    request_path = folder / case
    request_path.write_bytes(raw)
    reference = folder / "expected.json"
    subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", str(SCHEDULE / "tests/reference_schedule.py"),
                    str(folder), str(request_path), str(reference)], cwd=folder, check=True, timeout=120,
                   stdout=subprocess.DEVNULL)
    return case, json.loads(raw), json.loads(reference.read_text(encoding="utf8"))


def inventory_results(rows):
    # Generated work-order IDs and virtual stock timestamps belong to the individual engine run.
    normalized = []
    for row in rows:
        row = {k: v for k, v in row.items() if k != "TaskId"}
        for key in ("CrystalBarNo", "CrystalBarNo1", "CrystalBarNo2"):
            if key in row:
                code, replaced = re.subn(r"(_S\d+_)[0-9a-f]{6}", r"\1RUN", row[key])
                row[key] = code
                if replaced:
                    row.pop(key.replace("CrystalBarNo", "StockInTime"), None)
        normalized.append(row)
    return normalized


def verify_pairing_cut_balance(inputs, expected, report, width):
    inventory = {r["CrystalBarNo"]: Decimal(str(r["Length"])) for r in inputs["inventory_bars"]}
    virtual = {}
    for plan in expected["CuttingPlans"]:
        for seg in plan["Segments"]:
            if seg["SegType"] == "short":
                prefix = f"{plan['RawBarCode']}_S{seg['SegIndex']}_"
                virtual[prefix] = Decimal(str(seg["SegLength"]))

    # Link the two runs' generated short IDs using their already-compared pair positions.
    pieces = defaultdict(list)
    flags = defaultdict(list)
    lengths = {}
    for ref, actual in zip(expected["pairs"], report["pairs"]):
        for side in ("1", "2"):
            ref_id = ref["CrystalBarNo" + side]
            bar = actual["CrystalBarNo" + side]
            if ref_id in inventory:
                assert bar == ref_id
                lengths[bar] = inventory[ref_id]
            else:
                assert ref_id.endswith(expected["TaskId"][:6])
                assert re.fullmatch(re.escape(ref_id[:-6]) + "[0-9a-f]{6}", bar)
                lengths[bar] = virtual[ref_id[:-6]]
            pieces[bar].append(Decimal(str(ref["Length" + side])))
            flags[bar].append(ref["IsOneCutMultipleBar" + side])

    ledger = {row["bar"]: row for row in report["pairing_cut_balance"]}
    assert len(ledger) == len(report["pairing_cut_balance"])
    assert ledger.keys() == pieces.keys()
    for bar, row in ledger.items():
        length, allocated = lengths[bar], sum(pieces[bar])
        count = len(pieces[bar])
        cuts = count if length > allocated + (count - 1) * width else count - 1
        loss = cuts * width
        assert Decimal(row["source_length"]) == length
        assert list(map(Decimal, row["pieces"])) == pieces[bar]
        assert row["cut_flags"] == flags[bar] and all(type(f) is int for f in row["cut_flags"])
        assert type(row["cut_count"]) is int and row["cut_count"] == cuts
        assert Decimal(row["required_kerf_loss"]) == loss
        deficit = Decimal(row["kerf_deficit_mm"])
        waste = Decimal(row["net_waste"])
        assert deficit == max(0, allocated + loss - length)
        assert waste == max(0, length - allocated - loss)
        assert length + deficit == allocated + loss + waste
    return ledger


def schedule_inputs(raw):
    return dict(orders=raw["SchedulingRuleList"], raw_bars=raw["RawBarInventoryList"],
                equipment_rules=raw["EquipmentCuttingRuleList"], inventory_bars=raw["WarehouseInventoryList"])


def assert_archive_schedule(report, expected):
    for key in expected.keys() - {"Timestamp", "TaskId", "pairs", "unmatchedrod"}:
        assert report[key] == expected[key], key
    for key in ("pairs", "unmatchedrod"):
        assert inventory_results(report[key]) == inventory_results(expected[key])


def test_schedule_with_pydantic_blocked(schedule_case, tmp_path):
    _, raw, expected = schedule_case
    wrapper = """
import sys
sys.modules['pydantic'] = None
import json, runpy
result = runpy.run_path(sys.argv[1])['main'](json.load(sys.stdin))
print(json.dumps(result['schedule_report']))
"""
    proc = subprocess.run([sys.executable, "-I", "-B", "-X", "utf8", "-c", wrapper,
                           str(SCHEDULE / "steps/cut_and_schedule.py")], cwd=tmp_path,
                          input=json.dumps(dict(inputs=schedule_inputs(raw), output_dir=str(tmp_path))),
                          capture_output=True, encoding="utf8", timeout=120)
    assert proc.returncode == 0, proc.stderr
    report = json.loads((tmp_path / json.loads(proc.stdout)).read_text(encoding="utf8"))
    assert_archive_schedule(report, expected)


@pytest.mark.parametrize("entry", ["cli", "api"])
def test_schedule(entry, schedule_case, tmp_path):
    case, raw, expected = schedule_case
    inputs = schedule_inputs(raw)
    paths, rejected = run_workflow(entry, "p04-ingot-cut", tmp_path, inputs)
    report = json.loads(paths["schedule_report"].read_text(encoding="utf8"))
    assert_archive_schedule(report, expected)
    bars, whole, short, pairs, rate = CASES[case]
    assert (report["TotalRawBarsUsed"], report["TotalWholeProduced"], report["TotalShortsProduced"],
            report["TotalPairsFormed"], Decimal(str(report["OverallFulfillmentRate"]))) == (bars, whole, short, pairs, Decimal(rate))
    lengths = {}
    for bar in inputs["raw_bars"]:
        length = Decimal(str(bar["EqualDiameterLength"]))
        usable = Decimal(str(bar.get("DislocationFreeLength") or 0))
        lengths[bar["MCrystalBarNo"]] = min(length, usable) if usable > 0 else length
    with paths["cutting_plans"].open(encoding="utf-8-sig") as stream:
        cuts = list(csv.DictReader(stream))
    kerf_width = Decimal("2.0")  # Archived CuttingConfig default when no rule overrides it.
    for rule in inputs["equipment_rules"]:
        if rule.get("WastageLength") is not None:
            kerf_width = Decimal(str(rule["WastageLength"]))
    assert len(cuts) == len(report["length_balance"]) == len(expected["CuttingPlans"]) == bars
    primary = defaultdict(list)
    for plan, cut, balance in zip(expected["CuttingPlans"], cuts, report["length_balance"]):
        bar = plan["RawBarCode"]
        raw_length = lengths.pop(bar)
        pieces = [Decimal(str(s["SegLength"])) for s in plan["Segments"]]
        between_pieces = len(pieces) - 1
        tail = raw_length - sum(pieces) - between_pieces * kerf_width
        assert tail == Decimal(str(plan["WasteLength"])) >= 0, bar
        expected_cuts = len(pieces) if tail > 0 else between_pieces
        expected_kerf = expected_cuts * kerf_width
        required = sum(pieces) + expected_kerf
        net_waste = max(0, raw_length - required)
        deficit = max(0, required - raw_length)
        assert raw_length + deficit == required + net_waste, bar

        segments = json.loads(cut["segments"], parse_float=Decimal)
        assert segments == pieces == [Decimal(str(s)) for s in balance["segments"]], bar
        assert cut["cut_count"] == str(expected_cuts), bar
        assert type(balance["cut_count"]) is int and balance["cut_count"] == expected_cuts, bar
        for ledger in (cut, balance):
            assert ledger["bar"] == bar
            assert Decimal(str(ledger["raw_bar_length"])) == raw_length, bar
            assert Decimal(ledger["kerf_loss"]) == expected_kerf, bar
            assert Decimal(ledger["waste"]) == net_waste, bar
            assert Decimal(ledger["kerf_deficit_mm"]) == deficit, bar
            assert Decimal(ledger["engine_waste_length"]) == tail, bar
        if deficit:
            detail = dict(bar=bar, source_length=str(balance["raw_bar_length"]), pieces=list(map(str, pieces)),
                          required_kerf_loss=balance["kerf_loss"], kerf_deficit_mm=balance["kerf_deficit_mm"])
            order_nos = set(plan["OrderNosUsed"]) | {s["TargetOrderNo"] for s in plan["Segments"] if s["TargetOrderNo"]}
            for order_no in order_nos:
                primary[order_no].append(detail)
    unmet = {f["OrderNo"] for f in expected["Fulfillments"] if f["WholeBarAllocated"] < f["WholeBarDemand"]
             or f["PairBarAllocated"] < f["PairBarDemand"]}
    assert unmet <= {r["raw_row"]["OrderNo"] for r in rejected}
    assert all(r["raw_row"]["OrderNo"] == inputs["orders"][r["source_row_index"]]["Schedulingnumber"] for r in rejected)
    assert Counter(r["CrystalBarNo"] for q in rejected for r in q["raw_row"]["unmatchedrod"]) == Counter(
        r["CrystalBarNo"] for r in report["unmatchedrod"])
    ledger = verify_pairing_cut_balance(inputs, expected, report, kerf_width)
    deficits = {bar for bar, row in ledger.items() if Decimal(row["kerf_deficit_mm"]) > 0}
    secondary = {}
    if case == "01_full_schedule.json":
        bar = "ZFS2603F0112W0"
        assert deficits == {bar}
        row = ledger[bar]
        assert Decimal(row["source_length"]) == 559 and list(map(Decimal, row["pieces"])) == [283, 276]
        assert Decimal(row["kerf_deficit_mm"]) == Decimal("2")
        order, = [f["OrderNo"] for f in expected["Fulfillments"] if f["PairBarAllocated"]]
        assert order in unmet
        secondary[order] = [{k: row[k] for k in ("bar", "pieces", "source_length", "required_kerf_loss", "kerf_deficit_mm")}]
    else:
        assert not deficits
    assert primary.keys() | secondary.keys() <= {q["raw_row"]["OrderNo"] for q in rejected}
    for q in rejected:
        order = q["raw_row"]["OrderNo"]
        assert q["raw_row"]["kerf_deficit_bars"] == primary.get(order, []) + secondary.get(order, [])
        if order in unmet:
            assert q["reason"] == "unfulfilled_order"
        elif order in primary:
            assert q["reason"] == "primary_cut_kerf_deficit"
        elif order in secondary:
            assert q["reason"] == "secondary_cut_kerf_deficit"
        else:
            assert q["raw_row"]["unmatchedrod"] and q["reason"] == "unmatched_rod"


@pytest.mark.parametrize("partners,width", [([530, 541], 2), ([695, 635, 556], 1.5)])
def test_fulfilled_order_with_secondary_cut(partners, width, tmp_path):
    # The newer partners force V4 to split the generated short to fill all pairs.
    inputs = dict(
        orders=[dict(Schedulingnumber="O", Specification="S", WholeStickNum=1, MatchingRodNum=len(partners),
                     FinishedProductTolerance2=810, FinishedProductTolerance=820)],
        raw_bars=[dict(MCrystalBarNo="R", MSpecification="S", EqualDiameterLength=820 + width + 559,
                       MmaxDiameter=102, MminDiameter=100)],
        equipment_rules=[dict(JDEquipmentNumber="M", WastageLength=width)],
        inventory_bars=[dict(CrystalBarNo=str(i), Specification="S", Length=length, ADiameter=101,
                             BDiameter=101, ContourStatus="合格", StockInTime="2099-01-01 00:00:00")
                        for i, length in enumerate(partners)],
    )
    paths, rejected = run_workflow("api", "p04-ingot-cut", tmp_path, inputs)
    report = json.loads(paths["schedule_report"].read_text(encoding="utf8"))
    fulfillment, = report["Fulfillments"]
    assert fulfillment["OverallFulfillmentRate"] == 1
    q, = rejected
    assert q["reason"] == "secondary_cut_kerf_deficit"
    assert q["raw_row"]["OrderNo"] == "O"
    detail, = q["raw_row"]["kerf_deficit_bars"]
    bar = detail["bar"]
    assert re.fullmatch(r"R_S2_[0-9a-f]{6}", bar)
    ledger = {row["bar"]: row for row in report["pairing_cut_balance"]}
    assert ledger.keys() == {bar} | {str(i) for i in range(len(partners))}
    row = ledger[bar]
    assert detail == {k: row[k] for k in ("bar", "pieces", "source_length", "required_kerf_loss", "kerf_deficit_mm")}
    cuts = len(partners) - 1
    assert row["cut_count"] == cuts and row["cut_flags"] == [1] * len(partners)
    assert sum(map(Decimal, detail["pieces"])) == Decimal(detail["source_length"]) == 559
    assert Decimal(detail["required_kerf_loss"]) == Decimal(detail["kerf_deficit_mm"]) == cuts * Decimal(str(width))
    assert Decimal(row["net_waste"]) == 0


@pytest.mark.parametrize("raw_length, width, segments, kerf, waste, deficit", [
    (1641.9, None, [819.9, 819.9], "4", "0", "1.9"),  # the 0.1 mm residual requires a full end cut
    (1643, 1.5, [820, 820], "3", "0", "0"),  # the blade consumes the entire tail
    (1641, 0, [820, 820], "0", "1", "0"),  # explicit zero-width cuts still separate pieces
])
def test_schedule_tail_boundaries(raw_length, width, segments, kerf, waste, deficit, tmp_path):
    inputs = dict(orders=[dict(Schedulingnumber="O", Specification="S", WholeStickNum=2,
                               FinishedProductTolerance2=810, FinishedProductTolerance=820)],
                  raw_bars=[dict(MCrystalBarNo="R", MSpecification="S", EqualDiameterLength=raw_length)],
                  equipment_rules=[] if width is None else [dict(JDEquipmentNumber="M", WastageLength=width)],
                  inventory_bars=[])
    paths, rejected = run_workflow("api", "p04-ingot-cut", tmp_path, inputs)
    report = json.loads(paths["schedule_report"].read_text(encoding="utf8"))
    row, = report["length_balance"]
    with paths["cutting_plans"].open(encoding="utf-8-sig") as stream:
        cut, = csv.DictReader(stream)
    assert row["segments"] == json.loads(cut["segments"]) == segments
    assert type(row["cut_count"]) is int and row["cut_count"] == 2 and cut["cut_count"] == "2"
    for ledger in (cut, row):
        assert (ledger["kerf_loss"], ledger["waste"], ledger["kerf_deficit_mm"]) == (kerf, waste, deficit)
    expected_gross = Decimal(str(raw_length)) - sum(Decimal(str(s)) for s in segments)
    width = Decimal("2") if width is None else Decimal(str(width))
    assert Decimal(row["engine_waste_length"]) == expected_gross - (len(segments) - 1) * width
    assert expected_gross + Decimal(deficit) == Decimal(kerf) + Decimal(waste)
    fulfillment, = report["Fulfillments"]
    assert fulfillment["OrderNo"] == "O" and fulfillment["OverallFulfillmentRate"] == 1
    if Decimal(deficit) > 0:
        q, = rejected
        assert q["reason"] == "primary_cut_kerf_deficit" and q["raw_row"]["OrderNo"] == "O"
        assert q["raw_row"]["kerf_deficit_bars"] == [
            dict(bar="R", source_length=str(raw_length), pieces=list(map(str, segments)),
                 required_kerf_loss=kerf, kerf_deficit_mm=deficit)]
    else:
        assert rejected == []


@pytest.mark.parametrize("entry", ["cli", "api"])
def test_pressure_scan(entry, archives, tmp_path):
    with ZipFile(archives / PRESSURE_ZIP) as archive:
        model = tmp_path / "business_focal_4class_nodate.pkl"
        model.write_bytes(member_bytes(archive, "/pressure_optimize/outputs/models/" + model.name))
        samples = tmp_path / "压连测试数据.csv"
        samples.write_bytes(member_bytes(archive, "/pressure_optimize/data/" + samples.name))
        store = BlobStore(tmp_path / "data")
        digest = "271fbd86b79a6f5546baded1d8bf4138730eefdee3ff66c852a03476e2d05719"
        blob = store.ingest_file(model, expected_sha256=digest)
        assert blob.size_bytes == 4586953 and blob.path == tmp_path / "data/blobs/sha256" / digest
        assert not blob.path.stat().st_mode & 0o222
        paths, rejected = run_workflow(entry, "p01-flipchip", tmp_path, {"chips": samples})
        assert store.resolve(digest, verify=True) == blob.path
        result = json.loads(paths["scan_summary"].read_text(encoding="utf8"))
        assert result["tree_counts"] == [800, 600, 600, 1000]
        assert result["thresholds"] == pytest.approx({"t_2": 0.22, "t_neg1": 0.37, "neg1_override_margin": -0.05})
        with samples.open(encoding="utf-8-sig") as stream:
            inputs = [{key: value or None for key, value in r.items()} for r in csv.DictReader(stream)]
        chips = [r["芯片号"] for r in inputs]
        records = result["records"]
        assert len(records) == 29 and [r["case_id"] for r in records] == chips
        with paths["pressure_recommendations"].open(encoding="utf-8-sig") as stream:
            assert [r["status"] for r in csv.DictReader(stream)] == [r["status"] for r in records]
        review = [i for i, r in enumerate(records) if r["status"] == "no_safe_interval_review_required"]
        assert len(review) == 25 and [r["source_row_index"] for r in rejected] == review
        assert {r["reason"] for r in rejected} == {"no_safe_interval_review_required"}
        step = runpy.run_path(str(EXAMPLES / "p01-flipchip.lilies/steps/optimize_pressure.py"))
        evaluator = step["PressureModel"](blob.path)
        scans = {member_name(info).rsplit("/", 1)[-1]: info for info in archive.infolist()
                 if "/scans/" in info.filename and info.filename.endswith(".csv")}
        verified = 0
        for i, row in enumerate(records):
            low = max(15, row["coarse_center"] - 3)
            high = min(24, row["coarse_center"] + 3)
            assert row["coarse_points"] == 181 and row["fine_points"] == round((high - low) / .005) + 1
            if i in review:
                assert row["interval_start"] is row["interval_end"] is None
            else:
                assert row["status"] == "safe_interval_found" and 15 <= row["interval_start"] <= row["reference_best_pressure"] <= row["interval_end"] <= 24
                assert .05 - 1e-12 <= row["interval_end"] - row["interval_start"] <= .4 + 1e-12
            name = "pressure_scan_risk_results_" + row["case_id"].replace(" ", "_") + ".csv"
            if name not in scans:
                continue
            scan = list(csv.DictReader(io.StringIO(archive.read(scans[name]).decode("utf-8-sig"))))
            assert (float(scan[0]["倒焊压力(kg)"]), float(scan[-1]["倒焊压力(kg)"])) == pytest.approx((low, high))
            base = step["build_features_from_json_dict"](inputs[i], evaluator.columns)
            calculated = evaluator.scan(base, low, high, .005)
            for key in ("倒焊压力(kg)", "P(-1)", "P(0)", "P(1)", "P(2)", "预测类别", "final_score"):
                assert calculated[key].tolist() == pytest.approx([float(r[key]) for r in scan], abs=1e-12, rel=0)
            best, = [r for r in scan if float(r["倒焊压力(kg)"]) == row["reference_best_pressure"]]
            for key in ("P(-1)", "P(0)", "P(1)", "P(2)"):
                assert row[key] == pytest.approx(float(best[key]), abs=1e-13, rel=0)
            verified += 1
        assert verified == 7
