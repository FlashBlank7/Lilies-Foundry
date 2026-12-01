from __future__ import annotations

import csv
import hashlib
import json
import logging
import math
import os
import re
import stat
import shutil
import tempfile
import time
import uuid
from collections import Counter
from contextlib import suppress
from dataclasses import dataclass, field
from datetime import date, datetime, time as time_of_day
from decimal import MAX_PREC, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path, PureWindowsPath
from typing import Any, Callable, Iterator, Literal, Optional, Sequence
from xml.etree.ElementTree import ParseError
from zipfile import BadZipFile

from pydantic import BaseModel, ConfigDict, Field, JsonValue, ValidationError

from .cas import BlobStore
from .db import Database, EventStatus
from .environment import ConnectorBinding, EnvironmentStore, reject_secret
from .http_step import AmbiguousHttpOutcomeError, HttpDisconnectError, HttpStepExecutor
from .manifest import (
    ColumnMappingSchema, ColumnSpec, GateStepConfig, HttpStepConfig, InputFormConfig, LoadedPackage,
    NodeType, ParameterSpec, PythonStepConfig, ResumeIntegrityError, WorkflowNode, load_package,
)
from .sandbox import SandboxConfig, SandboxExecutor, SandboxMode, SandboxRequest, normalize_host_mount_path


class WorkflowInputError(ValueError):
    """Input data does not satisfy the package contract."""


class ResumeConflictError(RuntimeError):
    """A run is already active or complete."""


class ConservationAssertionError(ValueError):
    """A gate could not account for its rows or numeric values."""


def _safe_failure(exc: Exception, secrets: tuple[str, ...]) -> Exception:
    for secret in secrets:
        try:
            reject_secret(str(exc), secret)
        except ValueError:
            return WorkflowInputError("connector credential in diagnostic")
    return exc


class RunPayload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False)
    package_dir: Path = Field(strict=False)
    inputs: dict[str, Any]
    column_mappings: dict[str, dict[str, str]] = Field(default_factory=dict)
    params: dict[str, JsonValue] = Field(default_factory=dict)
    output_dir: Optional[Path] = Field(default=None, strict=False)


class RunRequest(RunPayload):
    run_id: Optional[str] = None


class RunResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str
    status: Literal["completed"]
    executor_mode: SandboxMode
    summary: dict[str, Any]
    quarantine_count: int
    artifacts: list[dict[str, Any]]
    events: list[dict[str, Any]]


Record = dict[str, Any]
# Gate addition and multiplication must retain all digits, even beyond the default precision of 28.
_SUM_CONTEXT = Context(prec=MAX_PREC)


def package_summary(directory: Path) -> dict[str, Any]:
    manifest = load_package(directory).manifest
    order = [node.id for node in manifest.topological_order()]
    return dict(package_id=manifest.package_id, version=manifest.version,
                node_count=len(order), topological_order=order)


def _clean(value: Any) -> Any:
    if isinstance(value, str) and value.strip().lower() in ("", "nan"):
        return None
    if isinstance(value, float):
        if math.isnan(value):
            return None
        if not math.isfinite(value):
            return str(value)  # JSON has no representation for signed infinity.
    if isinstance(value, (datetime, date, time_of_day)):
        return value.isoformat()
    if isinstance(value, list):
        return [_clean(item) for item in value]
    if isinstance(value, dict) and all(isinstance(key, str) for key in value):
        return {key: _clean(item) for key, item in value.items()}
    if value is None or type(value) in (bool, int, float, str):
        return value
    raise WorkflowInputError("expected a JSON cell value")


def _table_headers(values: Sequence[Any]) -> list[str]:
    headers = list(values)
    if headers and isinstance(headers[0], str):
        headers[0] = headers[0].lstrip("\ufeff")
    if any(not isinstance(h, str) or not h.strip() for h in headers) or len(headers) != len(set(headers)):
        raise WorkflowInputError("table headers must be unique non-empty strings")
    return headers


def _table(rows: Iterator[Sequence[Any]]) -> tuple[list[Record], set[str]]:
    headers = _table_headers(next(rows, ()))
    records = []
    for index, values in enumerate(rows, start=2):
        if not values:
            continue
        if len(values) > len(headers):
            raise WorkflowInputError(f"row {index} has more cells than headers")
        records.append({key: _clean(value) for key, value in zip(headers, values)})
    return records, set(headers)


def _read_csv(path: Path) -> tuple[list[Record], set[str], dict[int, Record]]:
    records = []
    malformed = {}
    with path.open(encoding="utf-8-sig", newline="") as stream:
        reader = csv.DictReader(stream, restkey="_extra_cells", strict=True)
        headers = _table_headers(reader.fieldnames or [])
        reader.fieldnames = headers
        # A source column can itself be named "_extra_cells".
        while reader.restkey in headers:
            reader.restkey = "_" + reader.restkey
        for index, row in enumerate(reader):
            surplus = row.pop(reader.restkey, None)
            if surplus is not None:
                malformed[index] = dict(_malformed_row=True, _extra_cells=surplus, _raw_cells=row)
                records.append(dict.fromkeys(headers))
            else:
                # Absent trailing cells use mapping defaults. Explicit empty cells stay null.
                records.append({key: _clean(cell) for key, cell in row.items() if cell is not None})
    return records, set(headers), malformed


def _read_records(kind: str, value: Any) -> tuple[list[Record], set[str], dict[int, Record]]:
    if isinstance(value, Path):
        if kind == "csv":
            return _read_csv(value)
        if kind == "xlsx":
            from openpyxl import load_workbook
            from openpyxl.utils.exceptions import InvalidFileException
            try:
                book = load_workbook(value, read_only=True, data_only=True)
                try:
                    records, headers = _table(iter(book.worksheets[0].values))
                    return records, headers, {}
                finally:
                    book.close()
            except (BadZipFile, InvalidFileException, ParseError, IndexError, KeyError) as exc:
                raise WorkflowInputError(f"invalid workbook: {exc}") from exc
        with value.open(encoding="utf-8-sig", newline="") as stream:
            value = json.load(stream)
    if isinstance(value, dict):
        value = value["records"] if set(value) == {"records"} and isinstance(value["records"], list) else [value]
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise WorkflowInputError("expected a list of records")
    if any(not isinstance(key, str) for row in value for key in row):
        raise WorkflowInputError("record keys must be strings")
    records = [{key: _clean(cell) for key, cell in row.items()} for row in value]
    return records, {key for row in records for key in row}, {}


def _cell(column: ColumnSpec, value: Any) -> Any:
    if value is None:
        return None
    try:
        if column.dtype == "any":
            return value
        if column.dtype == "string" and type(value) in (str, int, float, bool):
            return str(value)
        if column.dtype == "float" and not isinstance(value, bool):
            number = float(value)
            if math.isfinite(number):
                return number
        if column.dtype == "int" and not isinstance(value, bool):
            if not isinstance(value, float) or value.is_integer():
                return int(value)
        if column.dtype == "bool":
            return {"true": True, "false": False, "1": True, "0": False}[str(value).strip().lower()]
        if column.dtype == "datetime":
            return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()
    except (TypeError, ValueError, KeyError, OverflowError, AttributeError):
        pass
    return value  # The step needs the original cell for row-level review.


def _map_records(records: list[Record], headers: set[str], schema: ColumnMappingSchema,
                 overrides: dict[str, str], *, headerless_empty: bool = False) -> tuple[list[Record], set[str]]:
    explicit = {target: source for source, target in overrides.items()}
    names = {col.canonical_name for col in schema.columns}
    if len(explicit) != len(overrides) or explicit.keys() - names or (not headerless_empty and overrides.keys() - headers):
        raise WorkflowInputError(f"unknown or ambiguous column override for {schema.table_key!r}")
    if headerless_empty:
        return [], names
    available = headers - overrides.keys()
    sources = {}
    for col in schema.columns:
        name = col.canonical_name
        source = explicit.get(name)
        if source is None:
            source = next((key for key in (name, *col.aliases) if key in available), None)
        if source is None and col.required:
            raise WorkflowInputError(f"{schema.table_key!r} is missing required column {name!r}")
        sources[name] = source
    extras = headers - set(sources.values()) - names if schema.allow_extra_columns else set()
    mapped = []
    for row in records:
        result = {key: row[key] for key in row if key in extras}
        for col in schema.columns:
            source = sources[col.canonical_name]
            value = row.get(source, col.default) if source is not None else col.default
            result[col.canonical_name] = _cell(col, value)
        mapped.append(result)
    return mapped, names | extras


@dataclass(frozen=True)
class _TableTotals:
    row_count: int
    numeric_sums: dict[tuple[str, ...], Decimal]
    unmeasurable: dict[tuple[str, ...], Counter[str]]

    @classmethod
    def from_records(cls, records: list[Record], headers: set[str],
                     baselines: set[tuple[str, ...]]) -> _TableTotals:
        sums = {}
        unmeasurable = {}
        for columns in baselines:
            if not headers.issuperset(columns):
                continue
            total = Decimal(0)
            invalid = Counter()
            try:
                with localcontext(_SUM_CONTEXT):
                    for row in records:
                        if len(columns) == 1 and row[columns[0]] is None:
                            continue  # Nullable sum columns contribute zero.
                        try:
                            total += math.prod(_number(row[key], key) for key in columns)
                        except ConservationAssertionError:
                            invalid[_operand_key(row, columns)] += 1
            except KeyError:
                continue  # This table cannot supply this baseline to a downstream gate.
            sums[columns] = total
            if invalid:
                unmeasurable[columns] = invalid
        return cls(len(records), sums, unmeasurable)


@dataclass
class _Inputs:
    tables: dict[str, list[Record]] = field(default_factory=dict)
    params: Record = field(default_factory=dict)
    files: dict[str, Path] = field(default_factory=dict)
    totals: dict[str, _TableTotals] = field(default_factory=dict)

    def checkpoint(self) -> dict:
        return {"files": {key: str(path.absolute()) for key, path in self.files.items()},
                "totals": {key: {"count": table.row_count, "sums": [
                    [list(cols), str(value), table.unmeasurable.get(cols, {})]
                    for cols, value in table.numeric_sums.items()]} for key, table in self.totals.items()}}

    @classmethod
    def restore(cls, output: Record, context: Record) -> _Inputs:
        totals = {}
        for key, item in context["totals"].items():
            totals[key] = _TableTotals(item["count"], {tuple(c): Decimal(v) for c, v, _ in item["sums"]},
                                       {tuple(c): Counter(u) for c, _, u in item["sums"] if u})
        return cls(output["inputs"], output["params"], {k: Path(v) for k, v in context["files"].items()}, totals)

    def include(self, other: _Inputs) -> None:
        for current, incoming in ((self.tables, other.tables), (self.params, other.params),
                                  (self.files, other.files), (self.totals, other.totals)):
            for key in current.keys() & incoming.keys():
                if current[key] is not incoming[key] and current[key] != incoming[key]:
                    raise WorkflowInputError(f"conflicting input forms at {key!r}")
            current.update(incoming)


def _frozen_input(source: Path, staging: Path) -> Path:
    # Preserve the filename for readers that use its extension. Publish only complete copies.
    name = hashlib.sha256(os.fsencode(str(source.absolute()))).hexdigest()
    directory = _output_directory(staging / name)
    target = _output_directory(directory / source.name)
    if target.is_file():
        return target
    if not source.is_file():
        raise WorkflowInputError("missing input file")
    normalize_host_mount_path(source)
    directory.mkdir(exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=directory, delete=False) as temp:
        pending = Path(temp.name)
    try:
        shutil.copyfile(source, pending)
        os.replace(pending, target)
    finally:
        pending.unlink(missing_ok=True)
    return target


def _form(config: InputFormConfig, request: RunRequest, baselines: set[tuple[str, ...]], staging: Path) -> _Inputs:
    data = _Inputs()
    mappings = {mapping.table_key: mapping for mapping in config.column_mappings}
    for slot in config.inputs:
        value = request.inputs.get(slot.key)
        if value is None:
            if slot.required:
                raise WorkflowInputError(f"missing required input {slot.key!r}")
            continue
        if isinstance(value, (str, Path)):
            value = _frozen_input(Path(value), staging)
            data.files[slot.key] = value
        try:
            records, headers, malformed = _read_records(slot.kind, value)
            schema = mappings.get(slot.effective_mapping_key)
            if schema is not None:
                records, headers = _map_records(
                    records, headers, schema, request.column_mappings.get(schema.table_key, {}),
                    headerless_empty=slot.kind in ("records", "json") and not records,
                )
            for index, details in malformed.items():
                records[index].update(details)
        except (OSError, ValueError, csv.Error) as exc:
            raise WorkflowInputError(f"input {slot.key!r}: {exc}") from exc
        data.tables[slot.key] = records
        data.totals[slot.key] = _TableTotals.from_records(records, headers, baselines)
    for param in config.parameters:
        value = request.params.get(param.name, param.default)
        if value is None and param.required:
            raise WorkflowInputError(f"missing required parameter {param.name!r}")
        # Apply exactly the same type, bounds and choices checks as a manifest default.
        try:
            ParameterSpec.model_validate({**param.model_dump(), "default": value})
        except ValidationError as exc:
            raise WorkflowInputError(f"invalid parameter {param.name!r}: {exc.errors()[0]['msg']}") from exc
        data.params[param.name] = value
    return data


def _number(value: Any, key: str) -> Decimal:
    if type(value) in (int, float, Decimal, str):
        try:
            number = Decimal(str(value))
        except InvalidOperation:
            pass
        else:
            if number.is_finite():
                return number
    raise ConservationAssertionError(f"numeric_sum requires a finite number in {key!r}")


def _operand_key(row: Record, columns: tuple[str, ...]) -> str:
    return json.dumps([row[column] for column in columns], sort_keys=True, allow_nan=False)


def _sum_field(rows: list[Record], key: str, columns: tuple[str, ...] = (),
               unmeasurable: Optional[Counter[str]] = None) -> Decimal:
    total = Decimal(0)
    pending = unmeasurable.copy() if unmeasurable else Counter()
    for row in rows:
        if key not in row:
            raise ConservationAssertionError(f"numeric_sum field {key!r} is missing")
        value = row[key]
        if pending and all(column in row for column in columns):
            signature = _operand_key(row, columns)
            if pending[signature]:
                if columns != (key,) and value is not None:
                    raise ConservationAssertionError(f"numeric_sum expected null for unmeasurable {key!r}")
                pending[signature] -= 1
                if not pending[signature]:
                    del pending[signature]
                continue
        if value is None:
            continue
        total += _number(value, key)
    if pending:
        raise ConservationAssertionError(f"numeric_sum unmeasurable inputs for {key!r} missing from quarantine")
    return total


def _gate(config: GateStepConfig, source: Record, input_totals: dict[str, _TableTotals]) -> tuple[Record, list[Record]]:
    records = source.get(config.records_key)
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        raise ConservationAssertionError(f"expected a list of records at {config.records_key!r}")
    passed_indices = []
    quarantine = []
    for index, row in enumerate(records):
        if row.get(config.quarantine_flag_field):
            reason = str(row.get(config.quarantine_reason_field) or "").strip() or "unspecified"
            quarantine.append(dict(row_index=index, reason=reason, raw_row=row, editable_columns=config.editable_columns))
        else:
            passed_indices.append(index)
    indices = passed_indices + [entry["row_index"] for entry in quarantine]
    if len(indices) != len(records) or set(indices) != set(range(len(records))):
        raise ConservationAssertionError("gate did not account for every row exactly once")
    passed = [records[i] for i in passed_indices]
    rejected = [entry["raw_row"] for entry in quarantine]
    # Prefer the named table, otherwise use the first declared, supplied input.
    primary = input_totals.get(config.records_key, next(iter(input_totals.values()), None))
    for rule in config.conservation_rules:
        if rule.kind == "row_count":
            if primary is None:
                raise ConservationAssertionError("row_count rule requires a measured upstream input baseline")
            actual = len(passed) + len(rejected)
            if actual != primary.row_count:
                raise ConservationAssertionError(f"row_count expected {primary.row_count}, received {actual}")
            declared_count = source.get("expected_total_rows", actual)
            if type(declared_count) is not int or declared_count != actual:
                raise ConservationAssertionError(f"row_count expected {declared_count!r}, received {actual}")
        else:
            key = rule.field
            columns = tuple(rule.input_product_fields or [key])
            if primary is None or columns not in primary.numeric_sums:
                raise ConservationAssertionError(
                    "numeric_sum rule requires a measured upstream input column or input_product_fields baseline"
                    f" for {key!r} from {columns!r}"
                )
            totals = [primary.numeric_sums[columns]]
            declared = source.get("expected_numeric_sums", {})
            if not isinstance(declared, dict):
                raise ConservationAssertionError("expected_numeric_sums must be an object")
            if key in declared:
                totals.append(_number(declared[key], key))
            with localcontext(_SUM_CONTEXT):
                actual = _sum_field(passed, key) + _sum_field(rejected, key, columns, primary.unmeasurable.get(columns))
                tolerance = Decimal(str(rule.tolerance))
                for expected in totals:
                    if abs(actual - expected) > tolerance:
                        raise ConservationAssertionError(f"numeric_sum mismatch for {key!r}: expected {expected}, received {actual}")
    return dict(records=passed, passed_rows=passed, quarantined_rows=rejected), quarantine


def _output_directory(path: Path) -> Path:
    if ".." in path.parts:
        raise WorkflowInputError(f"parent traversal in output path: {path}")
    absolute = path.absolute()
    for component in (*reversed(absolute.parents), absolute):
        try:
            info = component.lstat()
        except FileNotFoundError:
            break
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise WorkflowInputError(f"redirected output path: {component}")
    return absolute


def _artifact_file(directory: Path, value: Any) -> Path:
    if not isinstance(value, str) or not value:
        raise ValueError("artifact output must be a file path")
    if value.startswith("/work/output/"):
        value = value[len("/work/output/"):]
    path = directory / value
    if ".." in path.parts or any(":" in part for part in path.parts[1:]):
        raise ValueError("invalid artifact path")
    if not path.is_relative_to(directory):
        raise ValueError("artifact must be a file inside the node output directory")
    path = path.resolve(strict=True)
    if not path.is_relative_to(directory) or not path.is_file():
        raise ValueError("artifact must be a file inside the node output directory")
    return path


def _file_digest(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


class WorkflowRunner:
    def __init__(self, blob_store: BlobStore, db: Database, sandbox: SandboxExecutor, runs_root: Path):
        self.blob_store = blob_store
        self.db = db
        self.sandbox = sandbox
        self.runs_root = Path(runs_root)
        self.db.init_schema()
        self.environment = EnvironmentStore(db)
        self.http = HttpStepExecutor(db)

    @classmethod
    def from_data_dir(cls, directory: Path, config: Optional[SandboxConfig] = None) -> WorkflowRunner:
        # Keep the original components for the output check when this root is used.
        runs_root = Path.cwd() / directory / "runs"
        directory = Path(directory).resolve()
        return cls(BlobStore(directory), Database(directory / "lilies.db"),
                   SandboxExecutor(config), runs_root)

    def _python(self, config: PythonStepConfig, package: LoadedPackage, data: _Inputs,
                upstream: Record, directory: Path) -> tuple[Record, list]:
        directory.mkdir()
        docker = self.sandbox.config.mode == SandboxMode.DOCKER
        if docker and os.name == "posix":
            # The private run directory encloses a bind mount writable by the container UID.
            directory.chmod(0o777)
        slots = {model.slot: model.sha256 for model in package.manifest.model_slots}
        blobs = {}
        mounts = {}
        for name, slot in config.required_blobs.items():
            digest = slots[slot]
            target = "/mnt/blobs/" + digest
            mounts[target] = self.blob_store.resolve(digest, verify=True)
            blobs[name] = target
        files = {}
        for i, (key, source) in enumerate(data.files.items()):
            target = f"/mnt/inputs/{i}/{source.name}"
            mounts[target] = source
            files[key] = target if docker else str(source.absolute())
        payload = dict(inputs=data.tables, params=data.params, upstream_outputs=upstream,
                       input_paths=files, blobs=blobs, output_dir="/work/output")
        result = self.sandbox.execute(SandboxRequest(
            script_path=package.package_dir / config.script, output_dir=directory,
            read_only_mounts=mounts, payload=payload, timeout_seconds=config.timeout_seconds,
        ))
        if result.timed_out:
            raise RuntimeError(f"step timed out after {config.timeout_seconds}s")
        if result.exit_code:
            raise RuntimeError(f"step exited with code {result.exit_code}: {result.stderr}")
        missing = set(config.output_keys) - result.output.keys()
        if missing:
            raise ValueError(f"missing declared step outputs: {sorted(missing)}")
        artifacts = []
        for spec in package.manifest.output_artifacts:
            if spec.path_key in result.output:
                path = _artifact_file(directory, result.output[spec.path_key])
                artifacts.append((spec.name, spec.kind, str(path), *_file_digest(path)))
        return result.output, artifacts

    def run(self, request: RunRequest, on_event: Optional[Callable[[Record], None]] = None) -> RunResult:
        package = load_package(request.package_dir)
        manifest = package.manifest
        run_id = uuid.uuid4().hex if request.run_id is None else request.run_id
        if (not re.fullmatch(r"[\w-][\w.-]*", run_id) or run_id.endswith(".")
                or PureWindowsPath(run_id).is_reserved()):
            raise WorkflowInputError("run_id must be a portable directory name")
        bindings = self.environment.bindings(manifest.connector_slots)
        inputs = {key: str(Path(value).absolute()) if isinstance(value, (Path, str)) else _clean(value)
                  for key, value in request.inputs.items()}
        snapshot = dict(inputs=inputs, params=request.params, column_mappings=request.column_mappings,
                        output_dir=str((request.output_dir or self.runs_root).absolute()),
                        scopes=self._scopes(bindings), staging_name="inputs-" + uuid.uuid4().hex)
        for secret in self.environment.secret_values(bindings.values()):
            reject_secret([snapshot, run_id, str(package.package_dir), manifest.model_dump(mode="json")], secret)
        claim_token = uuid.uuid4().hex
        self.db.create_run(run_id, manifest.package_id, manifest.version, self.sandbox.config.mode.value,
                           status="running", manifest_sha256=package.manifest_sha256,
                           package_dir=str(package.package_dir), request_snapshot=snapshot, claim_token=claim_token)
        with self.db.worker_lease(run_id, claim_token):
            return self._attempt(run_id, request, package, bindings, on_event, snapshot["staging_name"], resume=False)

    @staticmethod
    def _scopes(bindings: dict[str, ConnectorBinding]) -> dict:
        return {slot: binding.resume_scope() for slot, binding in bindings.items()}

    def resume(self, run_id: str, on_event: Optional[Callable[[Record], None]] = None) -> RunResult:
        claim_token = uuid.uuid4().hex
        if not self.db.claim_resume(run_id, claim_token):
            if self.db.get_run(run_id) is None:
                raise KeyError(run_id)
            raise ResumeConflictError("run is active or already completed")
        with self.db.worker_lease(run_id, claim_token):
            return self._resume_claimed(run_id, on_event)

    def _resume_claimed(self, run_id: str, on_event: Optional[Callable[[Record], None]]) -> RunResult:
        bindings = {}
        try:
            saved = self.db.get_run(run_id)
            snapshot = saved["request_snapshot"]
            if not snapshot or saved["executor_mode"] != self.sandbox.config.mode.value:
                raise ResumeIntegrityError("missing snapshot or executor mode changed")
            package = load_package(Path(saved["package_dir"]), expected_sha256=saved["manifest_sha256"])
            try:
                bindings = self.environment.bindings(package.manifest.connector_slots)
            except ValueError:
                raise ResumeIntegrityError("connector scope changed") from None
            if self._scopes(bindings) != snapshot["scopes"]:
                raise ResumeIntegrityError("connector scope changed")
            request = RunRequest(package_dir=package.package_dir, run_id=run_id, inputs=snapshot["inputs"],
                                 params=snapshot["params"], column_mappings=snapshot["column_mappings"],
                                 output_dir=snapshot["output_dir"])
        except Exception as exc:
            error = _safe_failure(exc, self.environment.secret_values(bindings.values()))
            setattr(error, "run_id", run_id)
            self.db.update_run(run_id, "failed", error_message=str(error))
            raise error from None
        return self._attempt(run_id, request, package, bindings, on_event, snapshot["staging_name"], resume=True)

    def _attempt(self, run_id, request, package, bindings, on_event, staging_name, *, resume: bool) -> RunResult:
        manifest = package.manifest
        nodes = manifest.topological_order()
        mode = self.sandbox.config.mode

        def bound_secrets() -> tuple[str, ...]:
            return self.environment.secret_values(bindings.values())

        def notify(event_id: int) -> None:
            if on_event is not None:
                with self.db.connect(read_only=True) as conn:
                    event = dict(conn.execute("SELECT * FROM step_events WHERE id=?", (event_id,)).fetchone())
                try:
                    on_event(event)
                except Exception:
                    logging.getLogger(__name__).warning("Step event observer failed for event %s", event_id)

        def emit(node: WorkflowNode, status: EventStatus, **fields: Any) -> None:
            notify(self.db.append_step_event(run_id, node.id, node.type.value, status, **fields))

        outputs: dict[str, Record] = {}
        inputs_by_node: dict[str, _Inputs] = {}
        metrics = {}
        passed_count = quarantine_count = 0
        missing_artifacts = {spec.path_key for spec in manifest.output_artifacts}
        try:
            directory = _output_directory((request.output_dir or self.runs_root) / run_id)
            staging = _output_directory(directory / staging_name)
            if not resume or not directory.exists():
                directory.mkdir(mode=0o700, parents=True, exist_ok=False)
            elif not staging.is_dir() and (not directory.is_dir() or any(directory.iterdir())):
                raise ResumeIntegrityError("output directory does not belong to this run")
            staging.mkdir(mode=0o700, exist_ok=resume)
            checkpoints = self.db.checkpoints(run_id) if resume else {}
            if resume:
                for artifact in self.db.get_artifacts(run_id):
                    path = _output_directory(Path(artifact["file_path"]))
                    if not path.is_file() or _file_digest(path) != (artifact["sha256"], artifact["size_bytes"]):
                        raise ResumeIntegrityError("saved artifact missing or changed")
            else:
                for node in nodes:
                    emit(node, "queued")
            forms = [n.typed_config() for n in nodes if n.type == NodeType.input_form]
            baselines = {tuple(rule["input_product_fields"] or [rule["field"]])
                         for node in nodes if node.type == NodeType.gate_step
                         for rule in node.config["conservation_rules"] if rule["kind"] == "numeric_sum"}
            unknown = ((request.inputs.keys() - {s.key for f in forms for s in f.inputs})
                       | (request.params.keys() - {p.name for f in forms for p in f.parameters})
                       | (request.column_mappings.keys() - {m.table_key for f in forms for m in f.column_mappings}))
            for index, node in enumerate(nodes):
                started = time.monotonic()
                try:
                    parents = {parent: outputs[parent] for parent in node.depends_on}
                    data = _Inputs()
                    for parent in parents:
                        data.include(inputs_by_node[parent])
                    inputs_by_node[node.id] = data
                    config = node.typed_config()
                    if node.id in checkpoints:
                        saved = checkpoints[node.id]
                        outputs[node.id] = saved["output"]
                        metrics[node.id] = saved["metrics"]
                        if isinstance(config, InputFormConfig):
                            data.include(_Inputs.restore(saved["output"], saved["context"]))
                        elif isinstance(config, PythonStepConfig):
                            missing_artifacts.difference_update(saved["output"])
                        elif isinstance(config, GateStepConfig):
                            passed_count = saved["metrics"]["rows_out"]
                            quarantine_count = saved["metrics"]["rows_quarantined"]
                        continue
                    emit(node, "running")
                    artifacts = []
                    quarantined = []
                    context = {}
                    rows_quarantined = 0
                    if isinstance(config, InputFormConfig):
                        if unknown:
                            raise WorkflowInputError(f"undeclared inputs, parameters or mappings: {sorted(unknown)}")
                        form = _form(config, request, baselines, staging)
                        context = form.checkpoint()
                        data.include(form)
                        output = dict(inputs=form.tables, params=form.params)
                        rows_in = rows_out = sum(map(len, form.tables.values()))
                    elif isinstance(config, PythonStepConfig):
                        counts = [metrics[parent]["rows_out"] for parent in parents]
                        rows_in = sum(counts) if None not in counts else None
                        attempt = f"step-{index}-{uuid.uuid4().hex}" if resume else f"step-{index}"
                        output, artifacts = self._python(config, package, data, parents, directory / attempt)
                        missing_artifacts.difference_update(output)
                        records = output.get("records")
                        rows_out = len(records) if isinstance(records, list) else None
                    elif isinstance(config, HttpStepConfig):
                        output = self.http.execute(config, bindings[config.connector_slot], run_id, node.id,
                                                   parents, data.params, bound_secrets=bound_secrets)
                        records = output.get("records", output.get("items"))
                        rows_out = len(records) if isinstance(records, list) else None
                        rows_in = rows_out if config.source_step else None
                    elif isinstance(config, GateStepConfig):
                        source = parents[config.source_step]
                        output, quarantined = _gate(config, source, inputs_by_node[config.source_step].totals)
                        rows_in = len(source[config.records_key])
                        rows_out = len(output["passed_rows"])
                        rows_quarantined = len(quarantined)
                        passed_count = rows_out
                        quarantine_count = rows_quarantined
                    else:
                        raise NotImplementedError(f"Node type '{node.type.value}' is not enabled in Milestone 2")
                    outputs[node.id] = output
                    metrics[node.id] = dict(rows_in=rows_in, rows_out=rows_out, rows_quarantined=rows_quarantined,
                                            duration_ms=int((time.monotonic() - started) * 1000))
                    for secret in bound_secrets():
                        reject_secret([output, context, [list(a) for a in artifacts]], secret)
                    notify(self.db.complete_node(run_id, node.id, node.type.value, output, context,
                                                 metrics[node.id], artifacts, quarantined))
                except Exception as exc:
                    error = _safe_failure(exc, bound_secrets())
                    with suppress(Exception):
                        emit(node, "failed", message=str(error), duration_ms=int((time.monotonic() - started) * 1000))
                    raise error from None
            if missing_artifacts:
                raise ValueError(f"missing declared output artifacts: {sorted(missing_artifacts)}")
            artifacts = self.db.get_artifacts(run_id)
            summary = dict(nodes=metrics, passed_count=passed_count, quarantined_count=quarantine_count,
                           conservation_passed=True, artifacts=artifacts)
            result = RunResult(run_id=run_id, status="completed", executor_mode=mode, summary=summary,
                               quarantine_count=quarantine_count, artifacts=artifacts, events=self.db.get_step_events(run_id))
            self.db.update_run(run_id, "completed", summary=summary)
            return result
        except Exception as exc:
            error = _safe_failure(exc, bound_secrets())
            setattr(error, "run_id", run_id)
            with suppress(Exception):
                status = "interrupted" if isinstance(error, (HttpDisconnectError, AmbiguousHttpOutcomeError)) else "failed"
                self.db.update_run(run_id, status, error_message=str(error))
            raise error from None
