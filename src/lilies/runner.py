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
from contextlib import contextmanager, suppress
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
    LlmStepConfig, NodeType, ParameterSpec, PythonStepConfig, ResumeIntegrityError, WorkflowNode,
    compute_package_digest, load_package,
)
from .model_host import (ContractHashMismatchError, LiliesModelHost, ModelOutputError, ModelRegistry,
                         ModelUnavailableError, evaluate_contract_health)
from .sandbox import SandboxConfig, SandboxExecutor, SandboxMode, SandboxRequest, normalize_host_mount_path


class WorkflowInputError(ValueError):
    """Input data does not satisfy the package contract."""


class ResumeConflictError(RuntimeError):
    """A run is already active or complete."""


class ConservationAssertionError(ValueError):
    """A gate could not account for its rows or numeric values."""


class ConservationFailureError(ConservationAssertionError):
    """Tracked output rows do not conserve their source identities."""


def _review_write_key(config, key, wire, indices, rows):
    if config.idempotency_key_template is not None:
        return wire
    if config.operation_key_fields or config.source_step is None:
        return key
    position = int(key)
    if not 0 <= position < len(indices) or indices[position] is None:
        raise ResumeConflictError("write requires a unique frozen row identity")
    return json.dumps([rows[position].get("_lilies_source_table"), indices[position]])


class _ReviewWrites(HttpStepExecutor):
    """Keep the wire key and receipt of each previously dispatched frozen row."""

    def __init__(self, executor, previous, indices, rows):
        super().__init__(executor.db, executor.http)
        self.mock = executor.mock
        self.previous = previous
        self.indices = indices
        self.rows = rows

    def _write(self, config, binding, run_id, node_id, key, operation_id, wire, query, body, *, bound_secrets):
        identity = _review_write_key(config, key, wire, self.indices, self.rows)
        prior = self.previous.get(identity)
        if prior is not None:
            self.db.inherit_operation(run_id, node_id, operation_id, key, prior["operation_id"])
            if config.idempotency_key_template is None:
                wire = prior["wire_idempotency_key"]
        return super()._write(config, binding, run_id, node_id, key, operation_id, wire, query, body,
                              bound_secrets=bound_secrets)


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
    sheet_selections: dict[str, str] = Field(default_factory=dict)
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
_SOURCE_INDEX_FIELDS = ("_lilies_source_row_index", "source_row_index", "_source_row_index")
# The existing SQLite schema only accepts non-negative source indices.
_STORED_UNMAPPED_SOURCE_INDEX = (1 << 63) - 1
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


def _sheet_headers(values: Sequence[Any]) -> list[str]:
    names = list(values)
    taken = {value.lstrip("\ufeff") for value in names if isinstance(value, str) and value.strip()}
    if not taken and all(value is None or isinstance(value, str) for value in names):
        return []
    for i, value in enumerate(names):
        if value is None or isinstance(value, str) and not value.strip():
            name = f"_unnamed_col_{i + 1}"
            while name in taken:
                name += "_"
            names[i] = name
            taken.add(name)
    return _table_headers(names)


@contextmanager
def _workbook(path: Path):
    from openpyxl import load_workbook
    from openpyxl.utils.exceptions import InvalidFileException
    try:
        book = load_workbook(path, read_only=True, data_only=True)
        try:
            yield book
        finally:
            book.close()
    except (BadZipFile, InvalidFileException, ParseError, IndexError, KeyError) as exc:
        raise WorkflowInputError(f"invalid workbook: {exc}") from exc


def _worksheet(book, name: Optional[str]):
    sheets = book.worksheets
    if name is None and sheets:
        return sheets[0]
    for sheet in sheets:
        if sheet.title == name:
            return sheet
    raise WorkflowInputError(f"worksheet not found: {name!r}")


def _populated_width(values: Sequence[Any]) -> int:
    return next((i for i in range(len(values), 0, -1)
                 if values[i - 1] is not None and not (isinstance(values[i - 1], str)
                                                       and not values[i - 1].strip())), 0)


def _sheet_rows(sheet):
    # Workbook dimensions can omit data columns or include formatting-only columns.
    sheet.reset_dimensions()
    width = max((next((i for i in range(len(row), 0, -1) if row[i - 1] is not None), 0)
                 for row in sheet.values), default=0)
    if not width:
        return [], iter(())
    rows = iter(sheet.values)
    first = tuple(next(rows, ())[:width])
    headers = _sheet_headers(first + (None,) * (width - len(first)))
    numbered = enumerate(rows, start=2)
    if not headers:
        headers = [f"_unnamed_col_{i + 1}" for i in range(width)]
        numbered = ((i, row) for i, row in numbered if _populated_width(row))
    return headers, ((i, tuple(row[:width]) + (None,) * max(0, width - len(row)))
                     for i, row in numbered)


def _sheet_data(sheet, limit: Optional[int] = None) -> tuple[list[Record], list[str], int]:
    headers, rows = _sheet_rows(sheet)
    sample = []
    count = 0
    for _, values in rows:
        if len(values) > len(headers):
            raise WorkflowInputError("worksheet row has more cells than headers")
        if limit is None or count < limit:
            sample.append({key: _clean(cell) for key, cell in zip(headers, values)})
        count += 1
    return sample, headers, count


def _read_csv(path: Path) -> tuple[list[Record], list[str], dict[int, Record]]:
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
    return records, headers, malformed


def _read_records(kind: str, value: Any, sheet_name: Optional[str] = None) -> tuple[list[Record], list[str], dict[int, Record]]:
    if isinstance(value, Path):
        if kind == "csv":
            return _read_csv(value)
        if kind == "xlsx":
            with _workbook(value) as book:
                records, headers, _ = _sheet_data(_worksheet(book, sheet_name))
                return records, headers, {}
        with value.open(encoding="utf-8-sig", newline="") as stream:
            value = json.load(stream)
    if isinstance(value, dict):
        value = value["records"] if set(value) == {"records"} and isinstance(value["records"], list) else [value]
    if not isinstance(value, list) or any(not isinstance(row, dict) for row in value):
        raise WorkflowInputError("expected a list of records")
    if any(not isinstance(key, str) for row in value for key in row):
        raise WorkflowInputError("record keys must be strings")
    records = [{key: _clean(cell) for key, cell in row.items()} for row in value]
    return records, list(dict.fromkeys(key for row in records for key in row)), {}


def inspect_input(path: Path, sheet: Optional[str] = None, *, inventory: bool = False) -> Record:
    kind = path.suffix[1:].lower()
    sheets = []
    if kind == "xlsx":
        with _workbook(path) as book:
            selected = _worksheet(book, sheet)
            for item in book.worksheets if inventory else [selected]:
                rows, names, total = _sheet_data(item, 8 if item == selected else 0)
                sheets.append(dict(name=item.title, headers=names, row_count=total))
                if item == selected:
                    sample, headers, count = rows, names, total
            sheet = selected.title
    else:
        if sheet is not None:
            raise WorkflowInputError("sheet selection requires a workbook")
        records, headers, malformed = _read_records(kind, path)
        count = len(records)
        sample = [malformed.get(i, row) for i, row in enumerate(records[:8])]
    return dict(kind=kind, sheets=sheets, selected_sheet=sheet, headers=headers, row_count=count, preview=sample)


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


def _edited_file(source: Path, staging: Path, slot, sheet: Optional[str], schema, overrides: dict,
                 edits: dict[str, Record]) -> Path:
    """Keep the mounted source file consistent with the reviewed canonical table."""
    directory = _output_directory(staging / ("review-" + hashlib.sha256(slot.key.encode()).hexdigest()))
    directory.mkdir(exist_ok=True)
    target = _output_directory(directory / source.name)

    def source_columns(headers):
        columns = {canonical: raw for raw, canonical in overrides.items()}
        for column in schema.columns if schema else ():
            choices = (column.canonical_name, *column.aliases)
            columns.setdefault(column.canonical_name, next((k for k in choices if k in headers and k not in overrides),
                                                          column.canonical_name))
        return columns

    if slot.kind == "xlsx":
        from openpyxl import load_workbook
        # Use the same cached cell values as intake to locate the physical rows,
        # then edit a formula-preserving copy of the workbook.
        with _workbook(source) as frozen:
            headers, rows = _sheet_rows(_worksheet(frozen, sheet))
            positions = {str(index): number for index, (number, _) in enumerate(rows) if str(index) in edits}
        book = load_workbook(source)
        try:
            tab = _worksheet(book, sheet)
            columns = source_columns(headers)
            for index, values in edits.items():
                for key, value in values.items():
                    raw = columns.get(key, key)
                    if raw not in headers:
                        headers.append(raw)
                        tab.cell(1, len(headers)).value = raw
                    cell = tab.cell(positions[index], headers.index(raw) + 1)
                    cell.value = value
                    if isinstance(value, str):
                        cell.data_type = "s"
            book.save(target)
        finally:
            book.close()
    elif slot.kind == "csv":
        with source.open(encoding="utf-8-sig", newline="") as stream:
            reader = csv.reader(stream)
            headers = next(reader)
            rows = [row for row in reader if row]
        columns = source_columns(headers)
        for index, values in edits.items():
            row = rows[int(index)]
            for key, value in values.items():
                raw = columns.get(key, key)
                if raw not in headers:
                    headers.append(raw)
                pos = headers.index(raw)
                row.extend([""] * (pos + 1 - len(row)))
                row[pos] = value
        with target.open("w", encoding="utf-8-sig", newline="") as stream:
            csv.writer(stream).writerows([headers, *rows])
    else:
        content = json.loads(source.read_text(encoding="utf-8-sig"))
        rows = content if isinstance(content, list) else (
            content["records"] if set(content) == {"records"} and isinstance(content["records"], list) else [content])
        columns = source_columns({key for row in rows for key in row})
        for index, values in edits.items():
            rows[int(index)].update({columns.get(k, k): v for k, v in values.items()})
        target.write_text(json.dumps(content, allow_nan=False), encoding="utf-8")
    return target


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
    http_tables: set[str] = field(default_factory=set)

    def measure_get(self, node_id, output, baselines, context):
        rows = output.get("items")
        if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
            if node_id in self.tables:
                raise WorkflowInputError("GET table name conflicts with an upstream table")
            self.tables[node_id] = rows
            self.http_tables.add(node_id)
            headers = {key for row in rows for key in row}
            if not rows:
                headers = {key for columns in baselines for key in columns}
            self.totals[node_id] = _TableTotals.from_records(rows, headers, baselines)
            context.update(source_table=node_id, source_indices={"items": list(range(len(rows)))})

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
        self.http_tables.update(other.http_tables)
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


def _form(config: InputFormConfig, request: RunRequest, baselines: set[tuple[str, ...]], staging: Path,
          replay: Optional[Record] = None) -> _Inputs:
    data = _Inputs()
    mappings = {mapping.table_key: mapping for mapping in config.column_mappings}
    for slot in config.inputs:
        value = (replay["tables"] if replay is not None else request.inputs).get(slot.key)
        if value is None:
            if slot.required:
                raise WorkflowInputError(f"missing required input {slot.key!r}")
            continue
        if isinstance(value, (str, Path)):
            value = _frozen_input(Path(value), staging)
            data.files[slot.key] = value
        try:
            sheet = request.sheet_selections.get(slot.key) or slot.sheet_name
            if replay is None:
                records, names, malformed = _read_records(slot.kind, value, sheet)
            else:
                records = [dict(row) for row in value]
                names = list(dict.fromkeys(key for row in records for key in row))
                malformed = {}
            headers = set(names)
            schema = mappings.get(slot.effective_mapping_key)
            if replay is not None:
                # The parent checkpoint already contains canonical columns and defaults.
                headers.update(replay["baseline_columns"][slot.key])
                if schema is not None:
                    headers.update(col.canonical_name for col in schema.columns)
                changes = replay["edits"].get(slot.key, {})
                specs = {col.canonical_name: col for col in schema.columns} if schema else {}
                for index, updates in changes.items():
                    for key, new_value in updates.items():
                        records[int(index)][key] = _cell(specs[key], new_value) if key in specs else new_value
                if slot.key in replay["files"]:
                    source = _frozen_input(Path(replay["files"][slot.key]), staging)
                    data.files[slot.key] = _edited_file(
                        source, staging, slot, sheet, schema, request.column_mappings.get(slot.effective_mapping_key, {}),
                        changes,
                    ) if changes else source
            elif schema is not None:
                if slot.kind == "xlsx" and not headers and not slot.allow_empty:
                    missing = [col.canonical_name for col in schema.columns if col.required]
                    if missing:
                        raise WorkflowInputError(f"empty worksheet is missing required columns: {missing}")
                records, headers = _map_records(
                    records, headers, schema, request.column_mappings.get(schema.table_key, {}),
                    headerless_empty=not records and not headers and (
                        slot.kind in ("records", "json") or slot.allow_empty
                        or slot.kind == "xlsx" and not any(col.required for col in schema.columns)
                    ),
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


def _matches_source(row: Record, candidate: Record) -> bool:
    columns = tuple((candidate.keys() & row.keys()).difference(_SOURCE_INDEX_FIELDS, ("_lilies_source_table",)))
    return bool(columns) and _operand_key(row, columns) == _operand_key(candidate, columns)


def _matching_source_index(row: Record, inputs: list[Record]) -> int:
    match = -1
    for index, candidate in enumerate(inputs):
        if _matches_source(row, candidate):
            if match >= 0:
                return -1
            match = index
    return match


def _source_index(row: Record, index: int, indices: Sequence[Optional[int]]) -> Optional[int]:
    origin = indices[index] if indices else None
    if origin is not None and (type(origin) is not int or origin < 0):
        raise ConservationFailureError("source_row_index must be a non-negative integer")
    for name in _SOURCE_INDEX_FIELDS:
        if name in row:
            value = row[name]
            if type(value) is not int or value < 0:
                raise ConservationFailureError("source_row_index must be a non-negative integer")
            if origin is not None and value != origin:
                raise ConservationFailureError("row_count or numeric_sum found inconsistent source row indices")
            origin = value
    return origin


def _gate(config: GateStepConfig, source: Record, data: _Inputs,
          source_indices: Sequence[Optional[int]], source_table: Optional[str]) -> tuple[Record, list[Record], dict]:
    records = source.get(config.records_key)
    if not isinstance(records, list) or any(not isinstance(row, dict) for row in records):
        raise ConservationAssertionError(f"expected a list of records at {config.records_key!r}")
    passed_indices = []
    quarantine = []
    # Prefer the named table, otherwise use the first declared, supplied input.
    table_key = source_table or (config.records_key if config.records_key in data.totals else next(iter(data.totals), None))
    if source_table is None and data.http_tables and len(data.tables) > 1:
        table_key = None
    row_tables = set()
    origins = []
    seen = set()
    for index, row in enumerate(records):
        origin = _source_index(row, index, source_indices)
        row_table = row.get("_lilies_source_table", table_key)
        if "_lilies_source_table" in row and (not isinstance(row_table, str) or row_table not in data.tables
                                              or source_table is not None and row_table != source_table):
            raise WorkflowInputError("invalid _lilies_source_table on gate row")
        row_tables.add(row_table)
        if row.get(config.quarantine_flag_field):
            if origin is None or (row_table is None and data.http_tables):
                origin = _matching_source_index(row, data.tables.get(row_table, []))
            reason = str(row.get(config.quarantine_reason_field) or "").strip() or "unspecified"
            quarantine.append(dict(row_index=index, source_row_index=origin, reason=reason, raw_row=row,
                                   editable_columns=config.editable_columns))
        else:
            passed_indices.append(index)
        if row_table is not None and origin not in (None, -1):
            identity = (row_table, origin)
            if origin >= data.totals[row_table].row_count or identity in seen:
                raise ConservationFailureError("row_count or numeric_sum found repeated or invalid source row indices")
            seen.add(identity)
        origins.append(None if origin == -1 else origin)
    passed = [records[i] for i in passed_indices]
    rejected = [entry["raw_row"] for entry in quarantine]
    if row_tables:
        table_key = row_tables.pop() if len(row_tables) == 1 else None
    primary = data.totals.get(table_key)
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
    passed_origins = [origins[i] for i in passed_indices]
    return (dict(records=passed, passed_rows=passed, quarantined_rows=rejected), quarantine,
            dict(records=passed_origins, passed_rows=passed_origins,
                 quarantined_rows=[origins[row["row_index"]] for row in quarantine]))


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


_TRACKED_STEP = '''
def main(context):
    """Sandbox entry point. Keep lineage out of business columns and generated reports."""
    import runpy
    from collections.abc import KeysView

    class Column(str):
        __slots__ = ("origin",)

    class CopyKeys(KeysView):
        def __iter__(self):
            return (Column(key) for key in self._mapping)

    class TrackedRow(dict):
        # Use the mapping protocol for dict(row) and {**row}. Iterating a row
        # for its column names alone carries no provenance from its values.
        def __iter__(self):
            return super().__iter__()

        def keys(self):
            return CopyKeys(self)

        def copy(self):
            return dict(self)

        def __getitem__(self, key):
            value = super().__getitem__(key)
            if isinstance(key, Column):
                key.origin = self.origin
            return value

    def track(row, index, table=None):
        row = TrackedRow(row)
        row.origin = (table, index)
        return row

    def track_tables(tables):
        for table, rows in tables.items():
            for index, row in enumerate(rows):
                rows[index] = track(row, index, table)

    def copied_origin(row):
        if isinstance(row, TrackedRow):
            return row.origin
        origins = {key.origin for key in row if isinstance(key, Column) and hasattr(key, "origin")}
        return origins.pop() if len(origins) == 1 else (None, None)

    index_fields = context.pop("_lilies_index_fields")
    script = context.pop("_lilies_step")
    track_tables(context["inputs"])
    for parent in context.pop("_lilies_forms"):
        track_tables(context["upstream_outputs"][parent]["inputs"])
    for parent, fields in context.pop("_lilies_origins").items():
        for field, indices in fields.items():
            rows = context["upstream_outputs"][parent][field]
            for position, (row, index) in enumerate(zip(rows, indices)):
                if index is not None and isinstance(row, dict):
                    rows[position] = track(row, index)
    output = runpy.run_path(script)["main"](context)
    if not isinstance(output, dict):
        raise TypeError("main(context) must return a dict")
    lineage = {}
    tables = set()
    for field, rows in output.items():
        if isinstance(rows, list) and rows and all(isinstance(row, dict) for row in rows):
            origins = [copied_origin(row) for row in rows]
            tables.update(table for table, _ in origins)
            indices = [next((row[key] for key in index_fields if key in row), index)
                       for row, (_, index) in zip(rows, origins)]
            if any(index is not None for index in indices):
                lineage[field] = indices
    provenance = {"source_indices": lineage}
    if len(tables) == 1 and None not in tables:
        provenance["source_table"] = tables.pop()
    return {"output": output, "context": provenance}
'''


def _python_source_table(node, output, contexts, tables, http_tables, context):
    if "_lilies_source_table" in output:
        table = output["_lilies_source_table"]
        if not isinstance(table, str) or table not in tables:
            raise WorkflowInputError("unknown _lilies_source_table in Python output")
        if "source_table" in context and table != context["source_table"]:
            raise ConservationFailureError("row_count or numeric_sum found a conflicting declared source table")
    elif "source_table" in context:
        # Direct input copies identify their measured table even after a different parent's gate.
        return
    else:
        sources = {contexts[parent]["source_table"] for parent in node.depends_on if "source_table" in contexts[parent]}
        if not sources:
            return
        if http_tables.intersection(tables):
            for parent in node.depends_on:
                sources.update(contexts[parent].get("totals", {}))
        elif len(sources) != 1:
            raise WorkflowInputError("multiple source tables require an explicit _lilies_source_table")
        table = sources.pop() if len(sources) == 1 else None
    context["source_table"] = table


class WorkflowRunner:
    def __init__(self, blob_store: BlobStore, db: Database, sandbox: SandboxExecutor, runs_root: Path):
        self.blob_store = blob_store
        self.db = db
        self.sandbox = sandbox
        self.runs_root = Path(runs_root)
        self.db.init_schema()
        self.environment = EnvironmentStore(db)
        self.http = HttpStepExecutor(db)
        self.model_registry = ModelRegistry(db, blob_store)
        self.model_host = LiliesModelHost(self.model_registry)

    def _model_binding(self, config: LlmStepConfig, package: LoadedPackage):
        binding = self.model_registry.resolve(config.model_slot)
        slot = next((s for s in package.manifest.model_slots if s.slot == config.model_slot), None)
        if slot is not None:
            self.blob_store.resolve(slot.sha256, verify=True)
            digest = binding.adapter.blob_sha256 if binding.adapter else binding.model.base_blob_sha256
            if digest != slot.sha256:
                raise ValueError("bound model weights differ from the package weight digest")
        return binding

    def contract_health(self, package: LoadedPackage) -> dict:
        nodes = {}
        for node in package.manifest.nodes:
            if node.type != NodeType.llm_step:
                continue
            config = node.typed_config()
            try:
                expected = self._model_binding(config, package).expected_hash
                bound = True
            except ModelUnavailableError:
                expected, bound = None, False
            health = evaluate_contract_health(config.context_policy, [], config.output_schema, expected,
                                              enforce=config.enforce_contract_hash)
            nodes[node.id] = dict(health.model_dump(), bound=bound)
        return nodes

    def _checked_model(self, config: LlmStepConfig, package: LoadedPackage):
        binding = self._model_binding(config, package)
        health = evaluate_contract_health(config.context_policy, [], config.output_schema, binding.expected_hash,
                                          enforce=config.enforce_contract_hash)
        if config.enforce_contract_hash and health.matched is not True:
            raise ContractHashMismatchError(health.message)
        return binding, health

    def _llm(self, config: LlmStepConfig, package: LoadedPackage, data: _Inputs, parents: Record, contexts: Record):
        binding, health = self._checked_model(config, package)
        system = "Return a JSON object."
        if config.prompt_template:
            path = (package.package_dir / config.prompt_template).resolve(strict=True)
            if not path.is_relative_to(package.package_dir / "prompts"):
                raise ValueError("prompt template is outside the package prompts directory")
            system = path.read_text(encoding="utf-8")
        system += "\n" + json.dumps(dict(context_policy=config.context_policy, output_schema=config.output_schema),
                                     ensure_ascii=False, allow_nan=False)
        context = {"contract_health": health.model_dump()}

        def infer(payload):
            return self.model_host.complete_json(binding, system, json.dumps(payload, ensure_ascii=False,
                                                                             allow_nan=False), config.output_schema,
                                                 context_policy=config.context_policy, tool_contracts=[],
                                                 enforce_contract_hash=config.enforce_contract_hash)

        if config.source_step is None:
            output = infer(dict(inputs=data.tables, params=data.params))
            records = output.get("records")
            return output, context, sum(map(len, data.tables.values())), len(records) if isinstance(records, list) else 1
        parent = parents[config.source_step]
        source = parent.get(config.records_key)
        indices = contexts[config.source_step].get("source_indices", {}).get(config.records_key)
        parent_context = contexts[config.source_step]
        if "totals" in parent_context:
            source = parent["inputs"].get(config.records_key)
            if isinstance(source, list):
                indices = list(range(len(source)))
                context["source_table"] = config.records_key
        elif "source_table" in parent_context:
            context["source_table"] = parent_context["source_table"]
        if not isinstance(source, list) or any(not isinstance(row, dict) for row in source):
            raise WorkflowInputError("llm_step source must contain a list of records")
        records = []
        for row in source:
            try:
                result = infer(dict(row=row, params=data.params))
                records.append({**row, config.output_field: result} if config.output_field else {**row, **result})
            except ModelOutputError as exc:
                if not config.quarantine_on_error:
                    raise
                records.append(dict(row, quarantined=True, quarantine_reason=str(exc)))
        if indices is not None:
            context["source_indices"] = {"records": indices}
        return {"records": records}, context, len(source), len(records)

    @classmethod
    def from_data_dir(cls, directory: Path, config: Optional[SandboxConfig] = None) -> WorkflowRunner:
        # Keep the original components for the output check when this root is used.
        runs_root = Path.cwd() / directory / "runs"
        directory = Path(directory).resolve()
        return cls(BlobStore(directory), Database(directory / "lilies.db"),
                   SandboxExecutor(config), runs_root)

    def _python(self, config: PythonStepConfig, package: LoadedPackage, data: _Inputs,
                upstream: Record, directory: Path, staging: Path, contexts: Record) -> tuple[Record, list, dict]:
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
        script = package.package_dir / config.script
        target = "/mnt/package/step.py"
        mounts[target] = script
        payload.update(_lilies_index_fields=_SOURCE_INDEX_FIELDS, _lilies_step=target if docker else str(script),
                       _lilies_forms=[p for p in upstream if "totals" in contexts[p]],
                       _lilies_origins={p: contexts[p]["source_indices"] for p in upstream if "source_indices" in contexts[p]})
        with tempfile.TemporaryDirectory(dir=staging) as temporary:
            adapter = Path(temporary) / script.name
            adapter.write_text(_TRACKED_STEP, encoding="utf-8")
            result = self.sandbox.execute(SandboxRequest(
                script_path=adapter, output_dir=directory, read_only_mounts=mounts, payload=payload,
                timeout_seconds=config.timeout_seconds,
            ))
        if result.timed_out:
            raise RuntimeError(f"step timed out after {config.timeout_seconds}s")
        if result.exit_code:
            raise RuntimeError(f"step exited with code {result.exit_code}: {result.stderr}")
        output = result.output["output"]
        missing = set(config.output_keys) - output.keys()
        if missing:
            raise ValueError(f"missing declared step outputs: {sorted(missing)}")
        artifacts = []
        for spec in package.manifest.output_artifacts:
            if spec.path_key in output:
                path = _artifact_file(directory, output[spec.path_key])
                artifacts.append((spec.name, spec.kind, str(path), *_file_digest(path)))
        return output, artifacts, result.output["context"]

    def run(self, request: RunRequest, on_event: Optional[Callable[[Record], None]] = None) -> RunResult:
        _, execute = self.prepare_run(request, on_event)
        return execute()

    def load_run_package(self, directory: Path, *, require_active: bool = True) -> tuple[LoadedPackage, str]:
        with self.db.connect(read_only=True) as conn:
            conn.execute("BEGIN")
            return self.db.load_installation(conn, directory, require_active=require_active)

    def prepare_run(self, request: RunRequest, on_event: Optional[Callable[[Record], None]] = None, *,
                    parent_run_id: Optional[str] = None, reviews: Optional[dict[int, tuple[str, Record]]] = None,
                    expected_sha256: Optional[str] = None, replay: Optional[Record] = None,
                    background: bool = False) -> tuple[str, Callable[[], RunResult]]:
        package, package_digest = self.load_run_package(request.package_dir, require_active=parent_run_id is None)
        if expected_sha256 is not None and expected_sha256 != package_digest:
            raise ResumeIntegrityError("package content changed")
        manifest = package.manifest
        run_id = uuid.uuid4().hex if request.run_id is None else request.run_id
        if (not re.fullmatch(r"[\w-][\w.-]*", run_id) or run_id.endswith(".")
                or PureWindowsPath(run_id).is_reserved()):
            raise WorkflowInputError("run_id must be a portable directory name")
        for node in manifest.nodes:
            if node.type == NodeType.llm_step:
                try:
                    self._checked_model(node.typed_config(), package)
                except (ModelUnavailableError, ValueError, FileNotFoundError) as error:
                    if not background:
                        self.db.create_run(run_id, manifest.package_id, manifest.version, self.sandbox.config.mode.value,
                                           status="failed", package_dir=str(package.package_dir), manifest_sha256=package_digest,
                                           fresh_admission=parent_run_id is None,
                                           preflight_failure=(node.id, node.type, str(error)))
                        error.run_id = run_id
                    raise
        bindings = self.environment.bindings(manifest.connector_slots)
        if parent_run_id is not None and self._scopes(bindings) != self.db.get_run(parent_run_id)["request_snapshot"]["scopes"]:
            raise ResumeIntegrityError("connector scope changed")
        inputs = {key: str(Path(value).absolute()) if isinstance(value, (Path, str)) else _clean(value)
                  for key, value in request.inputs.items()}
        snapshot = dict(inputs=inputs, params=request.params, column_mappings=request.column_mappings,
                        sheet_selections=request.sheet_selections,
                        output_dir=str((request.output_dir or self.runs_root).absolute()),
                        scopes=self._scopes(bindings), staging_name="inputs-" + uuid.uuid4().hex)
        if replay is not None:
            snapshot["replay"] = replay
        for secret in self.environment.secret_values(bindings.values()):
            reject_secret([snapshot, run_id, str(package.package_dir), manifest.model_dump(mode="json")], secret)
        claim_token = uuid.uuid4().hex
        self.db.create_run(run_id, manifest.package_id, manifest.version, self.sandbox.config.mode.value,
                           status="running", manifest_sha256=package_digest,
                           package_dir=str(package.package_dir), request_snapshot=snapshot, claim_token=claim_token,
                           parent_run_id=parent_run_id, reviews=reviews, fresh_admission=parent_run_id is None)

        def execute() -> RunResult:
            with self.db.worker_lease(run_id, claim_token):
                return self._attempt(run_id, request, package, bindings, on_event, snapshot["staging_name"],
                                     resume=False, replay=replay)
        return run_id, execute

    def prepare_rerun(self, run_id: str, *, background: bool = False) -> tuple[str, Callable[[], RunResult]]:
        parent = self.db.get_run(run_id)
        if parent is None:
            raise KeyError(run_id)
        snapshot = parent["request_snapshot"]
        if parent["status"] in ("pending", "running") or not snapshot:
            raise ResumeConflictError("review requires a finished run with a frozen intake snapshot")
        package = self._saved_package(parent)
        checkpoints = self.db.checkpoints(run_id)
        replay, versions = {}, {}
        origins: dict[str, dict[str, set[str]]] = {}
        contexts = {key: checkpoint["context"] for key, checkpoint in checkpoints.items()}
        get_tables = set()
        operations = {}
        for operation in self.db.get_operations(run_id):
            operations.setdefault(operation["node_id"], []).append(operation)
        for node in package.manifest.topological_order():
            tables: dict[str, set[str]] = {}
            for dep in node.depends_on:
                for key, forms in origins[dep].items():
                    tables.setdefault(key, set()).update(forms)
            if node.type == NodeType.input_form:
                saved = checkpoints.get(node.id)
                if saved is None:
                    raise ResumeConflictError("missing frozen input form")
                context = saved["context"]
                replay[node.id] = dict(tables=saved["output"]["inputs"], files=context["files"], edits={},
                                       baseline_columns={key: sorted({col for cols, _, _ in totals["sums"] for col in cols})
                                                         for key, totals in context["totals"].items()})
                for key in saved["output"]["inputs"]:
                    tables.setdefault(key, set()).add(node.id)
            elif node.type == NodeType.http_step and node.config["method"] == "GET":
                saved = checkpoints.get(node.id)
                if saved is None:
                    raise ResumeConflictError("missing frozen GET response")
                output = saved["output"]
                replay[node.id] = {"output": output}
                rows = output.get("items")
                if isinstance(rows, list) and all(isinstance(row, dict) for row in rows):
                    get_tables.add(node.id)
                    tables.setdefault(node.id, set()).add(node.id)
                    contexts[node.id].update(source_table=node.id, source_indices={"items": list(range(len(rows)))})
            elif node.type == NodeType.http_step and get_tables.intersection(tables) and node.id in operations:
                prior = {}
                cfg = node.typed_config()
                source = contexts.get(cfg.source_step, {})
                field = cfg.records_key or "records"
                indices = source.get("source_indices", {}).get(field, [])
                rows = checkpoints[cfg.source_step]["output"].get(field, []) if cfg.source_step else []
                for op in operations[node.id]:
                    identity = _review_write_key(cfg, op["operation_key"], op["wire_idempotency_key"], indices, rows)
                    if identity in prior:
                        raise ResumeConflictError("ambiguous prior write identity")
                    prior[identity] = {k: op[k] for k in ("operation_id", "wire_idempotency_key")}
                replay[node.id] = {"operations": prior}
            elif node.type == NodeType.python_step and node.id in checkpoints and "source_table" not in contexts[node.id]:
                _python_source_table(node, checkpoints[node.id]["output"], contexts, tables, get_tables, contexts[node.id])
            origins[node.id] = tables
        nodes = {n.id: n for n in package.manifest.nodes}
        for row in self.db.get_quarantine_rows(run_id):
            if row["status"] != "reviewed":
                continue
            gate = nodes[row["node_id"]].config
            source = origins[gate["source_step"]]
            context = checkpoints[gate["source_step"]]["context"]
            key = row["raw_row"].get("_lilies_source_table", context.get("source_table"))
            if key is None:
                if get_tables.intersection(source) and len(source) > 1:
                    raise ResumeConflictError("reviewed row has no unique source table")
                key = gate["records_key"] if gate["records_key"] in source else next(iter(source), None)
            if key not in source or len(source[key]) != 1:
                raise ResumeConflictError("reviewed row has no unique source table")
            form_id, = source[key]
            form = replay[form_id]
            is_get = nodes[form_id].type == NodeType.http_step
            records = form["output"]["items"] if is_get else form["tables"][key]
            index = row["source_row_index"]
            if index != _STORED_UNMAPPED_SOURCE_INDEX:
                # Older runs could persist an output position as the source index.
                lineage = context.get("source_indices", {}).get(gate["records_key"], ())
                origin = _source_index(row["raw_row"], row["row_index"], lineage)
                if origin is None:
                    index = _matching_source_index(row["raw_row"], records)
                elif origin != index:
                    raise ResumeConflictError("reviewed row has inconsistent source indices")
                elif is_get and lineage.count(origin) > 1:
                    batch = checkpoints[gate["source_step"]]["output"][gate["records_key"]]
                    if sum(i == origin and r.get("_lilies_source_table", key) == key for i, r in zip(lineage, batch)) > 1:
                        raise ResumeConflictError("reviewed row has repeated source indices")
            if not 0 <= index < len(records) or index == _STORED_UNMAPPED_SOURCE_INDEX:
                raise ResumeConflictError("reviewed row could not be mapped to a unique input row")
            changes = form.setdefault("edits", {}).setdefault(key, {}).setdefault(str(index), {})
            for column, value in row["edited_values"].items():
                if column not in gate["editable_columns"]:
                    raise WorkflowInputError("updates must contain only declared editable columns")
                if column in changes and changes[column] != value:
                    raise WorkflowInputError("conflicting reviews for the same input cell")
                changes[column] = value
            versions[row["id"]] = (row["updated_at"], row["edited_values"])
        if not versions:
            raise WorkflowInputError("no reviewed rows to resubmit")
        for node in package.manifest.nodes:
            if node.type == NodeType.http_step and node.config["method"] == "GET":
                frozen = replay[node.id]
                for index, updates in frozen.pop("edits", {}).get(node.id, {}).items():
                    frozen["output"]["items"][int(index)].update(updates)
        request = RunRequest(package_dir=package.package_dir, inputs=snapshot["inputs"], params=snapshot["params"],
                             column_mappings=snapshot["column_mappings"], sheet_selections=snapshot.get("sheet_selections", {}),
                             output_dir=snapshot["output_dir"])
        return self.prepare_run(request, parent_run_id=run_id, reviews=versions, expected_sha256=parent["manifest_sha256"],
                                replay=replay, background=background)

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

    @staticmethod
    def _saved_package(saved):
        root = Path(saved["package_dir"])
        try:
            package = load_package(root)
            if compute_package_digest(root, expected_manifest=package.manifest_sha256) == saved["manifest_sha256"]:
                return package
        except (OSError, ValueError) as exc:
            raise ResumeIntegrityError("package content changed") from exc
        raise ResumeIntegrityError("package content changed or snapshot predates content verification")

    def _resume_claimed(self, run_id: str, on_event: Optional[Callable[[Record], None]]) -> RunResult:
        bindings = {}
        try:
            saved = self.db.get_run(run_id)
            snapshot = saved["request_snapshot"]
            if not snapshot or saved["executor_mode"] != self.sandbox.config.mode.value:
                raise ResumeIntegrityError("missing snapshot or executor mode changed")
            package = self._saved_package(saved)
            try:
                bindings = self.environment.bindings(package.manifest.connector_slots)
            except ValueError:
                raise ResumeIntegrityError("connector scope changed") from None
            if self._scopes(bindings) != snapshot["scopes"]:
                raise ResumeIntegrityError("connector scope changed")
            request = RunRequest(package_dir=package.package_dir, run_id=run_id, inputs=snapshot["inputs"],
                                 params=snapshot["params"], column_mappings=snapshot["column_mappings"],
                                 sheet_selections=snapshot.get("sheet_selections", {}),
                                 output_dir=snapshot["output_dir"])
        except Exception as exc:
            error = _safe_failure(exc, self.environment.secret_values(bindings.values()))
            setattr(error, "run_id", run_id)
            self.db.update_run(run_id, "failed", error_message=str(error))
            raise error from None
        return self._attempt(run_id, request, package, bindings, on_event, snapshot["staging_name"], resume=True,
                             replay=snapshot.get("replay"))

    def _attempt(self, run_id, request, package, bindings, on_event, staging_name, *, resume: bool,
                 replay: Optional[Record] = None) -> RunResult:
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
        contexts: dict[str, Record] = {}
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
                       | (request.column_mappings.keys() - {m.table_key for f in forms for m in f.column_mappings})
                       | (request.sheet_selections.keys() - {s.key for f in forms for s in f.inputs if s.kind == "xlsx"}))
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
                        contexts[node.id] = saved["context"]
                        outputs[node.id] = saved["output"]
                        metrics[node.id] = saved["metrics"]
                        if isinstance(config, InputFormConfig):
                            data.include(_Inputs.restore(saved["output"], saved["context"]))
                        elif isinstance(config, HttpStepConfig) and config.method == "GET":
                            data.measure_get(node.id, saved["output"], baselines, saved["context"])
                        elif isinstance(config, PythonStepConfig):
                            missing_artifacts.difference_update(saved["output"])
                            if "source_table" not in saved["context"]:
                                _python_source_table(node, saved["output"], contexts, data.tables, data.http_tables,
                                                     saved["context"])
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
                        form = _form(config, request, baselines, staging, replay[node.id] if replay is not None else None)
                        context = form.checkpoint()
                        data.include(form)
                        output = dict(inputs=form.tables, params=form.params)
                        rows_in = rows_out = sum(map(len, form.tables.values()))
                    elif isinstance(config, PythonStepConfig):
                        counts = [metrics[parent]["rows_out"] for parent in parents]
                        rows_in = sum(counts) if None not in counts else None
                        attempt = f"step-{index}-{uuid.uuid4().hex}" if resume else f"step-{index}"
                        output, artifacts, context = self._python(
                            config, package, data, parents, directory / attempt, staging, contexts)
                        _python_source_table(node, output, contexts, data.tables, data.http_tables, context)
                        missing_artifacts.difference_update(output)
                        records = output.get("records")
                        rows_out = len(records) if isinstance(records, list) else None
                    elif isinstance(config, LlmStepConfig):
                        output, context, rows_in, rows_out = self._llm(config, package, data, parents, contexts)
                    elif isinstance(config, HttpStepConfig):
                        if config.method == "GET" and replay is not None:
                            if node.id not in replay:
                                raise ResumeConflictError("missing frozen GET response")
                            output = replay[node.id]["output"]
                        else:
                            executor = self.http
                            if replay and node.id in replay:
                                field = config.records_key or "records"
                                indices = contexts.get(config.source_step, {}).get("source_indices", {}).get(field, [])
                                rows = parents.get(config.source_step, {}).get(field, [])
                                executor = _ReviewWrites(self.http, replay[node.id]["operations"], indices, rows)
                            output = executor.execute(config, bindings[config.connector_slot], run_id, node.id,
                                                      parents, data.params, bound_secrets=bound_secrets)
                        if config.method == "GET":
                            data.measure_get(node.id, output, baselines, context)
                        records = output.get("records", output.get("items"))
                        rows_out = len(records) if isinstance(records, list) else None
                        rows_in = rows_out if config.source_step else None
                        if config.method != "GET" and config.source_step:
                            if "source_table" in contexts[config.source_step]:
                                context["source_table"] = contexts[config.source_step]["source_table"]
                            indices = contexts[config.source_step].get("source_indices", {}).get(config.records_key or "records")
                            if indices is not None:
                                # Batch writes return one receipt per request, in request order.
                                context["source_indices"] = dict(records=indices, receipts=indices)
                    elif isinstance(config, GateStepConfig):
                        source = parents[config.source_step]
                        indices = contexts[config.source_step].get("source_indices", {}).get(config.records_key, ())
                        if "source_table" in contexts[config.source_step]:
                            context["source_table"] = contexts[config.source_step]["source_table"]
                        output, quarantined, context["source_indices"] = _gate(
                            config, source, inputs_by_node[config.source_step], indices, context.get("source_table"))
                        rows_in = len(source[config.records_key])
                        rows_out = len(output["passed_rows"])
                        rows_quarantined = len(quarantined)
                        passed_count = rows_out
                        quarantine_count = rows_quarantined
                    else:
                        raise ValueError(f"unsupported node configuration for {node.id!r}")
                    outputs[node.id] = output
                    contexts[node.id] = context
                    metrics[node.id] = dict(rows_in=rows_in, rows_out=rows_out, rows_quarantined=rows_quarantined,
                                            duration_ms=int((time.monotonic() - started) * 1000))
                    if context.get("contract_health", {}).get("status") == "amber":
                        metrics[node.id]["contract_warning"] = context["contract_health"]["message"]
                    for secret in bound_secrets():
                        reject_secret([output, context, [list(a) for a in artifacts]], secret)
                    for row in quarantined:
                        if row["source_row_index"] == -1:
                            row["source_row_index"] = _STORED_UNMAPPED_SOURCE_INDEX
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
            warnings = {node: item["contract_warning"] for node, item in metrics.items() if "contract_warning" in item}
            if warnings:
                summary["contract_warnings"] = warnings
            step_numbers = {node: {k: v for k, v in output["summary"].items() if type(v) in (int, float)}
                            for node, output in outputs.items() if isinstance(output.get("summary"), dict)}
            if step_numbers:
                summary["step_numbers"] = step_numbers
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
