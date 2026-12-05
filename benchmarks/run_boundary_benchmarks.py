"""Run from a checkout with the project dependencies and optional psutil.

Each measurement uses one deterministic fixture and a fresh local database.
Only the JSON report persists. Supply --archive and --base-config to use a
different local DPO adapter. Conversion also needs the project's ai extra.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import gc
import hashlib
import io
import json
import math
import os
import platform
import shutil
import sqlite3
import struct
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import tracemalloc
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, HTTPServer
from importlib.metadata import version
from importlib.util import find_spec
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
sys.dont_write_bytecode = True
sys.path[:0] = [str(ROOT / "src"), str(ROOT)]

from openpyxl import Workbook

from lilies.api import create_app
from lilies.cas import canonical_contract_hash
from lilies.environment import ConnectorBinding
from lilies.http_step import HttpDisconnectError
from lilies.manifest import load_package
from lilies.model_host import AdapterRegistration, ModelRegistration
from lilies.runner import RunRequest, WorkflowRunner
from lilies.sandbox import SandboxConfig, SandboxMode


MIB = 1024 ** 2
DEFAULT = SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV)
LARGE = SandboxConfig(mode=SandboxMode.SUBPROCESS_DEV, max_output_bytes=64 * MIB)
API = "/api/v1"
COLUMNS = ("id", "source", "quantity", "value", "ratio", "timestamp", "group", "review")
STEP = """def main(context):
    tables = context["inputs"]
    for rows in tables.values():
        for row in rows:
            if row["review"]:
                row.update(quarantined=True, quarantine_reason="check flag")
    if len(tables) == 1:
        return {"records": next(iter(tables.values()))}
    return tables
"""


def check(condition, message):
    if not condition:
        raise RuntimeError(message)


def elapsed(start):
    return (time.perf_counter() - start) * 1000


def timed(fn, *args, **kwargs):
    start = time.perf_counter()
    result = fn(*args, **kwargs)
    return result, elapsed(start)


def stats(samples):
    ordered = sorted(samples)
    return {f"p{p}_ms": ordered[math.ceil(len(samples) * p / 100) - 1] for p in (50, 95)}


def row(i, review=False):
    return dict(zip(COLUMNS, (f"R{i:07d}", f"S{i % 83:03d}", 1 + i % 97,
                              (i % 40000) / 100, (i % 100) / 100,
                              f"2026-01-{1 + i % 28:02d}T12:30:00", f"G{i % 11}", review)))


def node(name, kind, config, *parents):
    return dict(id=name, type=kind, config=config, depends_on=list(parents))


def package(root, kind="records", slots=("rows",), *, tail=None, connectors=()):
    directory = root / "sample.lilies"
    (directory / "steps").mkdir(parents=True)
    columns = [dict(canonical_name=name, dtype=dtype) for name, dtype in zip(
        COLUMNS, ("string", "string", "int", "float", "float", "datetime", "string", "bool"))]
    intake = node("form", "input_form", dict(
        inputs=[dict(key=key, kind=kind, column_mapping_key="columns") for key in slots],
        column_mappings=[dict(table_key="columns", columns=columns)]))
    steps = [intake]
    if tail is None or any("compute" in n["depends_on"] for n in tail):
        (directory / "steps" / "batch.py").write_text(STEP, encoding="utf8")
        steps.append(node("compute", "python_step", dict(script="steps/batch.py"), "form"))
    if tail is None:
        for key in slots:
            steps.append(node("gate_" + key, "gate_step", dict(source_step="compute",
                              records_key=key if len(slots) > 1 else "records", editable_columns=["review"],
                              conservation_rules=[dict(kind="row_count"), dict(kind="numeric_sum", field="quantity")]),
                              "compute"))
    else:
        steps.extend(tail)
    manifest = dict(package_id="sample", name="Sample", version="1", nodes=steps, connector_slots=list(connectors))
    (directory / "manifest.json").write_text(json.dumps(manifest), encoding="utf8")
    return directory


@contextmanager
def memory_sample():
    """Measure parent RSS only. Polling can miss short-lived peaks."""
    gc.collect()
    result = {}
    try:
        import psutil
    except ImportError:
        tracemalloc.start()
        try:
            yield result
        finally:
            result["parent_tracemalloc_peak_mib"] = tracemalloc.get_traced_memory()[1] / MIB
            tracemalloc.stop()
        return
    process = psutil.Process()
    baseline = peak = process.memory_info().rss
    stop = threading.Event()

    def sample():
        nonlocal peak
        while not stop.wait(0.02):
            peak = max(peak, process.memory_info().rss)

    worker = threading.Thread(target=sample)
    worker.start()
    try:
        yield result
    finally:
        stop.set()
        worker.join()
        result["parent_rss_peak_delta_mib"] = (max(peak, process.memory_info().rss) - baseline) / MIB


def conserved(summary, passed, rejected):
    check(summary["conservation_passed"] is True and summary["passed_count"] == passed
          and summary["quarantined_count"] == rejected, "unexpected conservation totals")


def tabular(root, n, config):
    directory = package(root, "json")
    path = root / "rows.json"
    with path.open("w", encoding="utf8") as stream:
        stream.write("[")
        for i in range(n):
            if i:
                stream.write(",")
            json.dump(row(i), stream, separators=(",", ":"))
        stream.write("]")
    runner = WorkflowRunner.from_data_dir(root / "data", config)
    request = RunRequest(package_dir=directory, inputs={"rows": path})
    with memory_sample() as memory:
        start = time.perf_counter()
        try:
            result = runner.run(request)
        except RuntimeError as exc:
            ms = elapsed(start)
            if config != DEFAULT or "step JSON exceeds max_output_bytes" not in str(exc):
                raise
            status = "output_limit_exceeded"
        else:
            ms = elapsed(start)
            conserved(result.summary, n, 0)
            status = result.status
    db = runner.db.db_path
    wal = Path(str(db) + "-wal")
    db_bytes, wal_bytes = db.stat().st_size, wal.stat().st_size if wal.exists() else 0
    return dict(rows=n, status=status, max_output_bytes=config.max_output_bytes, ms=ms,
                rows_per_s=1000 * n / ms if status == "completed" else None, **memory,
                db_bytes=db_bytes, wal_bytes=wal_bytes, db_plus_wal_mib=(db_bytes + wal_bytes) / MIB)


async def exchange(app, method, path, body=None):
    url = urlsplit(API + path)
    scope = dict(type="http", asgi={"version": "3.0", "spec_version": "2.4"}, http_version="1.1",
                 method=method, scheme="http", path=unquote(url.path), raw_path=url.path.encode(),
                 root_path="", query_string=url.query.encode(), headers=[(b"content-type", b"application/json")],
                 server=("localhost", 80), client=("benchmark", 1))
    request = dict(type="http.request", body=json.dumps(body, allow_nan=False).encode() if body is not None else b"")
    messages = []
    finished = asyncio.Event()

    async def receive():
        nonlocal request
        if request is None:
            await finished.wait()
            return {"type": "http.disconnect"}
        message, request = request, None
        return message

    async def send(message):
        messages.append(message)
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            finished.set()

    try:
        await app(scope, receive, send)
    except Exception:
        if not finished.is_set():  # The app may re-raise after sending its 500 response.
            raise
    check(finished.is_set(), "incomplete ASGI response")
    return messages[0]["status"], b"".join(message.get("body", b"") for message in messages[1:])


@contextmanager
def station(root):
    app = create_app(root / "data", LARGE, packages_dir=root)
    loop = asyncio.new_event_loop()

    def request(method, path, body=None):
        return asyncio.run_coroutine_threadsafe(exchange(app, method, path, body), loop).result()

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            lifespan = app.router.lifespan_context(app)
            loop.run_until_complete(lifespan.__aenter__())
            worker = pool.submit(loop.run_forever)
            try:
                yield request
            finally:
                loop.call_soon_threadsafe(loop.stop)
                worker.result()
                loop.run_until_complete(lifespan.__aexit__(None, None, None))
    finally:
        loop.close()


def api(request, method, path, body=None, expected=200):
    status, content = request(method, path, body)
    if status != expected:
        raise RuntimeError(f"{method} {path}: {status} {content[:500].decode(errors='replace')}")
    return json.loads(content)


def upload(book):
    buffer = io.BytesIO()
    book.save(buffer)
    book.close()
    data = buffer.getvalue()
    return dict(filename="input.xlsx", content_base64=base64.b64encode(data).decode("ascii")), len(data)


def workbook(root, sheets, per_sheet):
    slots = [f"sheet{i}" for i in range(sheets)]
    package(root, "xlsx", slots)
    book = Workbook(write_only=True)
    for i, name in enumerate(slots):
        sheet = book.create_sheet(name)
        sheet.append(COLUMNS)
        for j in range(per_sheet):
            sheet.append(list(row(i * per_sheet + j).values()))
    payload, size = upload(book)
    with station(root) as client:
        info, upload_ms = timed(api, client, "POST", "/uploads", payload)
        check([(s["name"], s["headers"], s["row_count"]) for s in info["sheets"]]
              == [(s, list(COLUMNS), per_sheet) for s in slots], "incorrect workbook inventory")
        request = dict(package_id="sample", inputs={s: dict(upload_id=info["upload_id"]) for s in slots},
                       sheet_selections={s: s for s in slots})
        result, run_ms = timed(api, client, "POST", "/runs", request)
    metrics = result["summary"]["nodes"]
    check(result["status"] == "completed" and metrics["form"]["rows_in"] == sheets * per_sheet
          and all(metrics["gate_" + s]["rows_out"] == per_sheet for s in slots), "sheet accounting failed")
    return dict(sheets=sheets, rows_per_sheet=per_sheet, processed=sheets * per_sheet, bytes=size,
                upload_inspection_ms=upload_ms, full_run_ms=run_ms)


def edge_cases(root):
    book = Workbook()
    sheet = book.active
    sheet.append(["heading", None, "computed"])
    sheet.merge_cells("A1:B1")
    sheet.append(["subheading", "label", "value"])
    sheet.append(["a", "b", "=1+2"])
    payload, _ = upload(book)
    with station(root) as client:
        info = api(client, "POST", "/uploads", payload)
        refused = {}
        for ext in ("xls", "jsonl"):
            refused[ext] = api(client, "POST", "/uploads", dict(payload, filename="input." + ext), 400)["detail"]
        headers = ["heading", "_unnamed_col_2", "computed"]
        check(info["headers"] == headers and info["preview"] == [
            dict(zip(headers, ["subheading", "label", "value"])), dict(zip(headers, ["a", "b", None]))],
            "unexpected header or formula behavior")
    return dict(http_400=refused, headers=info["headers"], preview=info["preview"])


def review(root):
    n = 10000
    package(root)
    payload = dict(package_id="sample", inputs=dict(rows=[row(i, i % 20 == 0) for i in range(n)]))
    with station(root) as client:
        first, first_ms = timed(api, client, "POST", "/runs", payload)
        conserved(first["summary"], 9500, 500)
        path = "/runs/" + first["run_id"] + "/quarantine"
        rows, list_ms = timed(api, client, "GET", path)
        check(len(rows) == 500 and {r["source_row_index"] for r in rows} == set(range(0, n, 20)), "bad lineage")
        patches = []
        start = time.perf_counter()
        for r in rows:
            saved, ms = timed(api, client, "PATCH", path + "/" + str(r["id"]), dict(updates={"review": False}))
            check(saved["status"] == "reviewed" and saved["edited_values"] == {"review": False}, "edit failed")
            patches.append(ms)
        patch_ms = elapsed(start)
        start = time.perf_counter()
        child, submit_ms = timed(api, client, "POST", path + "/rerun", dict(async_run=True), 202)
        while True:
            state = api(client, "GET", "/runs/" + child["run_id"] + "?compact=true")
            if state["status"] != "running":
                break
            check(elapsed(start) < 180000, "review run timed out")
            time.sleep(0.025)
        rerun_ms = elapsed(start)
        check(state["parent_run_id"] == first["run_id"] and state["status"] == "completed", "child run failed")
        conserved(state["summary"], n, 0)
        check(state["summary"]["nodes"]["form"]["rows_in"] == n, "rerun omitted rows")
    return dict(rows=n, reviewed=len(rows), first_ms=first_ms, list_ms=list_ms, patch_total_ms=patch_ms,
                patch=stats(patches), rerun_submit_ms=submit_ms, rerun_to_completed_ms=rerun_ms,
                final_passed=n, final_quarantined=0)


@contextmanager
def loopback(disconnect_at=None):
    receipts, writes, lookups, model_rows = {}, [], [], []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def reply(self, value):
            data = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            if self.path == "/v1/chat/completions":
                model_rows.append(json.loads(body["messages"][-1]["content"])["row"]["id"])
                self.reply({"choices": [{"message": {"content": '{"ok":true}'}}]})
            elif self.path == "/items":
                key = self.headers["Idempotency-Key"]
                writes.append(key)
                receipts.setdefault(key, body)
                if len(writes) == disconnect_at:
                    return  # Committed, then close the socket without sending a response.
                self.reply(dict(status="created", report=receipts[key]))
            else:
                self.send_error(404)

        def do_GET(self):
            route = urlsplit(self.path)
            if route.path != "/status":
                self.send_error(404)
                return
            key, = parse_qs(route.query)["idempotency_key"]
            lookups.append(key)
            self.reply(dict(status="completed", report=receipts[key]) if key in receipts else dict(status="missing"))

    with HTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
        worker.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}", writes, lookups, receipts, model_rows
        finally:
            server.shutdown()
            worker.join()


def writeback(root, n):
    slot = dict(slot="local", required_methods=["POST", "GET"], required_paths=["/items", "/status"])
    write = node("write", "http_step", dict(connector_slot="local", method="POST", path="/items",
                 source_step="compute", operation_key_fields=["id"], outcome_query=dict(path="/status")), "compute")
    directory = package(root, tail=[write], connectors=[slot])
    runner = WorkflowRunner.from_data_dir(root / "data", DEFAULT)
    rows = [row(i) for i in range(n)]
    request = RunRequest(run_id="batch", package_dir=directory, inputs=dict(rows=rows))
    with loopback(n // 2) as (url, writes, lookups, receipts, _):
        runner.environment.bind_connector(ConnectorBinding(slot_name="local", base_url=url,
                                          allowed_methods=["POST", "GET"], allowed_path_prefixes=["/items", "/status"]))
        start = time.perf_counter()
        try:
            runner.run(request)
        except HttpDisconnectError:
            interrupted_ms = elapsed(start)
        else:
            raise RuntimeError("expected disconnect")
        check(len(writes) == n // 2 and runner.db.get_run("batch", compact=True)["status"] == "interrupted",
              "run did not interrupt at midpoint")
        # Fresh engine, same durable store. resume() obtains the normal atomic claim.
        def resume():
            return WorkflowRunner.from_data_dir(root / "data", DEFAULT).resume("batch")
        result, resume_ms = timed(resume)
        operations = runner.db.get_operations("batch")
        check(result.status == "completed" and lookups == [writes[n // 2 - 1]] and len(writes) == len(receipts) == n
              and [receipts[k]["id"] for k in writes] == [r["id"] for r in rows]
              and len(operations) == n and all(op["status"] == "completed" for op in operations),
              "outcome lookup, remote writes, or local receipts disagree")
    ms = interrupted_ms + resume_ms
    return dict(rows=n, disconnect_after=n // 2, initial_ms=interrupted_ms, resume_ms=resume_ms,
                total_active_ms=ms, rows_per_s=n * 1000 / ms, post_requests=len(writes),
                status_queries=len(lookups), duplicate_posts=len(writes) - len(set(writes)), completed_operations=n)


def inference(root):
    n = 100
    schema = dict(type="object", properties=dict(ok=dict(type="boolean")), required=["ok"], additionalProperties=False)
    llm = node("infer", "llm_step", dict(source_step="form", records_key="rows", prompt_template="",
               model_slot="bound", output_schema=schema, enforce_contract_hash=True), "form")
    directory = package(root, tail=[llm])
    runner = WorkflowRunner.from_data_dir(root / "data", DEFAULT)
    manifest = load_package(directory)
    cfg = manifest.manifest.nodes[-1].typed_config()
    digest = canonical_contract_hash(cfg.context_policy, [], cfg.output_schema)
    with loopback() as (url, _, _, _, calls):
        runner.model_registry.register_model(ModelRegistration(model_id="service", provider_kind="openai_compatible",
                                             endpoint_url=url, served_model_name="local"))
        blob = runner.blob_store.ingest_bytes(b"local benchmark binding")
        runner.model_registry.bind_adapter(AdapterRegistration(adapter_id="adapter", slot_name="bound",
                                           base_model_id="service", blob_sha256=blob.sha256, expected_contract_hash=digest))
        rows = [row(i) for i in range(n)]
        request = RunRequest(package_dir=directory, inputs=dict(rows=rows))
        result, ms = timed(runner.run, request)
        checkpoint = runner.db.checkpoints(result.run_id)["infer"]
        check(checkpoint["context"]["contract_health"]["status"] == "green" and calls == [r["id"] for r in rows]
              and checkpoint["output"]["records"] == [dict(r, ok=True) for r in rows], "invalid inference results")
    return dict(rows=n, calls=len(calls), full_run_ms=ms, rows_per_s=n * 1000 / ms, contract_sha256=digest,
                estimated_seconds_for_100_rows={str(delay): ms / 1000 + n * delay for delay in (1.5, 0.25)})


def concurrent_api(root):
    package(root)
    barrier = threading.Barrier(12)
    payload = dict(package_id="sample", inputs=dict(rows=[row(i) for i in range(100)]))
    with station(root) as client:
        def call(kind):
            barrier.wait(timeout=30)
            start = time.perf_counter()
            status, content = (client("GET", "/models/probe") if kind == "probe"
                               else client("POST", "/runs", payload))
            ms = elapsed(start)
            if status == 200:
                body = json.loads(content)
                if kind == "probe":
                    check(body["packages"]["sample"]["runnable_in_lite"], "catalog probe failed")
                else:
                    check(body["status"] == "completed", "workflow failed")
                    conserved(body["summary"], 100, 0)
            return dict(kind=kind, ms=ms, status=status,
                        error=content[:300].decode(errors="replace") if status != 200 else None)

        with ThreadPoolExecutor(max_workers=12) as pool:
            results = list(pool.map(call, ["probe"] * 8 + ["run"] * 4))
    summary = {}
    for kind in ("probe", "run"):
        subset = [r for r in results if r["kind"] == kind]
        summary[kind] = dict(requests=len(subset), success=sum(r["status"] == 200 for r in subset),
                             **stats([r["ms"] for r in subset]))
    return dict(rows_per_run=100, groups=summary, requests=results)


def compare_tensors(weights, gguf):
    """Independently compare names, shapes, dtypes and raw FP16/FP32 bytes for this adapter."""
    header_size, = struct.unpack_from("<Q", weights)
    source = json.loads(weights[8:8 + header_size])
    source.pop("__metadata__", None)
    stream = io.BytesIO(gguf)

    def unpack(fmt):
        return struct.unpack("<" + fmt, stream.read(struct.calcsize("<" + fmt)))

    def string():
        return stream.read(unpack("Q")[0]).decode()

    magic, v, count, fields = unpack("4sIQQ")
    check((magic, v, count) == (b"GGUF", 3, len(source)), "invalid converted inventory")
    for _ in range(fields):
        string()
        kind, = unpack("I")
        if kind == 8:
            string()
        else:
            unpack({4: "I", 6: "f"}[kind])
    entries = {}
    for _ in range(count):
        name = string()
        entries[name] = unpack("IQQIQ")
    start = (stream.tell() + 31) & ~31
    for key, tensor in source.items():
        _, layer, _, module, side, _ = key.rsplit(".", 5)
        label = {"q_proj": "q", "k_proj": "k", "v_proj": "v", "o_proj": "output"}[module]
        dest = f"blk.{layer}.attn_{label}.weight.{side.lower()}"
        dims, width, height, dtype, offset = entries.pop(dest)
        a, b = tensor["data_offsets"]
        check(dims == 2 and tensor["shape"] == [height, width] and {"F16": 1, "F32": 0}[tensor["dtype"]] == dtype
              and gguf[start+offset:start+offset+b-a] == weights[8+header_size+a:8+header_size+b],
              "converted tensor mismatch: " + key)
    check(not entries, "unexpected GGUF tensors")
    return count


def conversion(root, archive, base_config):
    if archive is None or not archive.is_file():
        return dict(status="skipped", reason="optional adapter archive absent")
    if any(find_spec(name) is None for name in ("torch", "safetensors")):
        return dict(status="skipped", reason="optional ai dependencies absent")
    from foundry.distill import _PeftConfig, _verified_weights
    from foundry.gguf_lora import convert_peft_to_gguf_lora
    from lilies.model_host import _json_value

    with tarfile.open(archive, "r:gz") as source:
        for name, limit in (("adapter_config.json", MIB), ("adapter_model.safetensors", 256 * MIB)):
            member = source.getmember("dpo_adapter/" + name)
            check(member.isfile() and 0 < member.size <= limit, "invalid adapter member")
            with source.extractfile(member) as stream, (root / name).open("xb") as target:
                shutil.copyfileobj(stream, target)
    cfg = _json_value((root / "adapter_config.json").read_bytes())
    if base_config is None:
        base_config = ROOT.parent / ".hf-models" / Path(cfg["base_model_name_or_path"]).name / "config.json"
    if not base_config.is_file():
        return dict(status="skipped", reason="optional base config absent")
    # Expose only config.json, even if the source directory contains full base weights.
    config_dir = root / "base"
    config_dir.mkdir()
    shutil.copyfile(base_config, config_dir / "config.json")
    path = root / "adapter_model.safetensors"
    out = root / "converted.gguf"
    import torch  # Exclude dependency import and archive staging from conversion timing.

    def validate():
        _PeftConfig.model_validate(cfg)
        _verified_weights(path, cfg)

    _, validation_ms = timed(validate)
    digest, convert_ms = timed(convert_peft_to_gguf_lora, root, config_dir, out)
    weights, gguf = path.read_bytes(), out.read_bytes()
    count, compare_ms = timed(compare_tensors, weights, gguf)
    check(hashlib.sha256(gguf).hexdigest() == digest, "GGUF digest mismatch")
    return dict(status="completed", peft_version=cfg["peft_version"], torch_version=str(torch.__version__),
                tensor_count=count, input_bytes=len(weights), gguf_bytes=len(gguf),
                input_sha256=hashlib.sha256(weights).hexdigest(), gguf_sha256=digest,
                validation_ms=validation_ms, conversion_ms=convert_ms, byte_comparison_ms=compare_ms,
                validate_and_convert_ms=validation_ms + convert_ms)


def main():
    temp_root = Path(tempfile.gettempdir())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--base-config", type=Path)
    parser.add_argument("--output", type=Path, default=temp_root / "boundary_benchmark_results.json")
    args = parser.parse_args()
    if args.archive is None:
        archives = list(temp_root.glob("lilies_*_distill_result.tar.gz"))
        check(len(archives) <= 1, "multiple optional archives: select one with --archive")
        args.archive = next(iter(archives), None)
    for key in ("TEMP", "TMP", "TMPDIR"):
        os.environ[key] = str(temp_root)
    tempfile.tempdir = str(temp_root)
    os.environ.pop("LILIES_MODEL_ENDPOINT", None)  # Probe only this fixture's registry.
    os.environ.pop("LILIES_LLAMA_CPP_CONVERTER", None)

    def measure(fn, *args):
        with tempfile.TemporaryDirectory(prefix="boundary-", dir=temp_root) as name:
            print("Measuring", fn.__name__, *[x for x in args if isinstance(x, int)], file=sys.stderr, flush=True)
            return fn(Path(name), *args)

    report = dict(utc=datetime.now(timezone.utc).isoformat(), os=platform.platform(), python=sys.version,
                  cpu=platform.processor(), logical_cpus=os.cpu_count(), sqlite=sqlite3.sqlite_version,
                  packages={p: version(p) for p in ("fastapi", "openpyxl", "pydantic", "jsonschema")},
                  checkout=subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip(),
                  method=dict(trials_per_case=1, executor=DEFAULT.mode.value, default_output_bytes=DEFAULT.max_output_bytes,
                              expanded_output_bytes=LARGE.max_output_bytes, percentiles="nearest rank",
                              memory="parent only, sampled RSS every 20 ms or tracemalloc fallback",
                              storage="main db and WAL immediately after runner returns; excludes input files",
                              workbook="one mapped slot and conservation gate per sheet; all share one upload",
                              api="in-process asyncio ASGI requests; local SQLite WAL",
                              inference="sequential loopback HTTP, zero intentional model delay; estimates add seconds/row"))
    report["tabular"] = [measure(tabular, n, config) for config in (DEFAULT, LARGE)
                         for n in (1000, 10000, 50000, 100000)]
    report["xlsx"] = [measure(workbook, sheets, n) for sheets, n in ((1, 1000), (1, 10000), (50, 200))]
    report["upload_edges"] = measure(edge_cases)
    report["review"] = measure(review)
    report["writeback"] = [measure(writeback, n) for n in (100, 500)]
    report["inference"] = measure(inference)
    report["concurrent_api"] = measure(concurrent_api)
    report["conversion"] = measure(conversion, args.archive, args.base_config)
    encoded = json.dumps(report, indent=2, allow_nan=False) + "\n"
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf8", dir=args.output.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            stream.write(encoded)
            stream.close()
            staged.replace(args.output)
        finally:
            staged.unlink(missing_ok=True)
    print(encoded, end="")


if __name__ == "__main__":
    main()
