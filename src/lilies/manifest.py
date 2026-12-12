from __future__ import annotations

import hashlib
import io
import json
import stat
import re
import tarfile
from collections import deque
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from math import isfinite
from pathlib import Path, PureWindowsPath
from typing import Annotated, Any, Literal, Optional, Union

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator, model_validator

import jsonschema

from .cas import canonical_contract_hash, validate_sha256


class _ManifestModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)


class ResumeIntegrityError(ValueError):
    """The saved workflow no longer describes the requested execution."""


class NodeType(str, Enum):
    input_form = "input_form"
    python_step = "python_step"
    llm_step = "llm_step"
    http_step = "http_step"
    gate_step = "gate_step"


_NonEmptyString = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class ColumnSpec(_ManifestModel):
    canonical_name: _NonEmptyString
    label: str = ""
    aliases: list[str] = Field(default_factory=list)
    required: bool = True
    dtype: Literal["string", "int", "float", "bool", "datetime", "any"] = "any"
    default: JsonValue = None
    nullable: bool = True

    @model_validator(mode="after")
    def validate_default(self) -> ColumnSpec:
        if not self.required and not self.nullable and self.default is None:
            raise ValueError("Optional non-nullable column must specify a non-null default")
        if self.default is None or self.dtype == "any":
            return self
        types = {"string": (str,), "int": (int,), "float": (int, float), "bool": (bool,), "datetime": (str,)}
        if type(self.default) not in types[self.dtype]:
            raise ValueError(f"default must match column dtype {self.dtype!r}")
        if self.dtype == "datetime":
            try:
                datetime.fromisoformat(self.default.replace("Z", "+00:00"))
            except ValueError as exc:
                raise ValueError("datetime default must be an ISO date or datetime") from exc
        return self


class ColumnMappingSchema(_ManifestModel):
    table_key: str
    columns: list[ColumnSpec]
    allow_extra_columns: bool = True

    @model_validator(mode="after")
    def unique_columns(self) -> ColumnMappingSchema:
        owners = {column.canonical_name.strip(): column for column in self.columns}
        if len(owners) != len(self.columns):
            raise ValueError("duplicate canonical_name in column mapping")
        for column in self.columns:
            for alias in column.aliases:
                if owners.setdefault(alias.strip(), column) is not column:
                    raise ValueError(f"alias {alias!r} identifies multiple columns")
        return self


def _strict_choice_equal(a: Any, b: Any) -> bool:
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(_strict_choice_equal(a[key], b[key]) for key in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_strict_choice_equal(x, y) for x, y in zip(a, b))
    return isinstance(a, bool) == isinstance(b, bool) and a == b


class ParameterSpec(_ManifestModel):
    name: str
    label: str = ""
    param_type: Literal["string", "int", "float", "bool", "enum"]
    required: bool = False
    default: Any = None
    min_value: Optional[Union[int, float]] = None
    max_value: Optional[Union[int, float]] = None
    choices: Optional[list[Any]] = None

    def _validate_value(self, value: Any, label: str) -> None:
        types = {"string": (str,), "int": (int,), "float": (int, float), "bool": (bool,)}
        if self.param_type != "enum" and type(value) not in types[self.param_type]:
            raise ValueError(f"{label} must match param_type {self.param_type!r}")
        if type(value) is float and not isfinite(value):
            raise ValueError(f"{label} must be finite")
        if self.min_value is not None and value < self.min_value:
            raise ValueError(f"{label} is below min_value")
        if self.max_value is not None and value > self.max_value:
            raise ValueError(f"{label} exceeds max_value")

    @model_validator(mode="after")
    def validate_default_and_bounds(self) -> ParameterSpec:
        if self.param_type not in ("int", "float") and (self.min_value is not None or self.max_value is not None):
            raise ValueError("bounds require an int or float parameter")
        if self.param_type == "enum" and not self.choices:
            raise ValueError("enum requires non-empty choices")
        if self.min_value is not None and self.max_value is not None and self.min_value > self.max_value:
            raise ValueError("min_value exceeds max_value")
        if self.param_type != "enum" and self.choices is not None:
            for choice in self.choices:
                self._validate_value(choice, "choice")
        default = self.default
        if default is None:
            return self

        self._validate_value(default, "default")
        if self.choices is not None and not any(_strict_choice_equal(choice, default) for choice in self.choices):
            raise ValueError("default must be in choices")
        return self


class InputSlotSpec(_ManifestModel):
    key: str
    kind: Literal["csv", "xlsx", "json", "records"]
    required: bool = True
    description: str = ""
    column_mapping_key: Optional[str] = None
    sheet_name: Optional[Annotated[str, Field(min_length=1)]] = None
    allow_empty: bool = False

    @model_validator(mode="after")
    def validate_sheet(self) -> InputSlotSpec:
        if self.sheet_name is not None and self.kind != "xlsx":
            raise ValueError("sheet_name requires an xlsx slot")
        return self

    @property
    def effective_mapping_key(self) -> str:
        return self.column_mapping_key if self.column_mapping_key is not None else self.key


class InputFormConfig(_ManifestModel):
    inputs: list[InputSlotSpec] = Field(default_factory=list)
    column_mappings: list[ColumnMappingSchema] = Field(default_factory=list)
    parameters: list[ParameterSpec] = Field(default_factory=list)

    @model_validator(mode="after")
    def resolve_mappings(self) -> InputFormConfig:
        if len({slot.key for slot in self.inputs}) != len(self.inputs):
            raise ValueError("duplicate input slot key")
        if len({param.name for param in self.parameters}) != len(self.parameters):
            raise ValueError("duplicate parameter name")
        keys = {mapping.table_key for mapping in self.column_mappings}
        if len(keys) != len(self.column_mappings):
            raise ValueError("duplicate column mapping table_key")
        referenced = {slot.effective_mapping_key for slot in self.inputs}
        for slot in self.inputs:
            if slot.column_mapping_key is not None and slot.column_mapping_key not in keys:
                raise ValueError(f"unknown column_mapping_key: {slot.column_mapping_key}")
        if keys - referenced:
            raise ValueError(f"unreferenced column mappings: {sorted(keys - referenced)}")
        return self


def _package_relative_path(value: str, directory: str) -> str:
    # Validate portable path components even when loading on a POSIX host.
    parts = value.replace("\\", "/").split("/")
    if len(parts) < 2 or parts[0] != directory:
        raise ValueError(f"path must be relative to the package and inside {directory}/")
    for part in parts[1:]:
        if (
            not part or part.endswith((".", " ")) or PureWindowsPath(part).is_reserved()
            or any(ord(char) < 32 or char in '<>:"|?*' for char in part)
        ):
            raise ValueError("invalid path component")
    return "/".join(parts)


class PythonStepConfig(_ManifestModel):
    script: str
    timeout_seconds: int = Field(60, ge=1, le=300)
    required_blobs: dict[str, str] = Field(default_factory=dict)
    output_keys: list[str] = Field(default_factory=list)

    @field_validator("script")
    @classmethod
    def inside_steps(cls, script: str) -> str:
        return _package_relative_path(script, "steps")


class ConservationRule(_ManifestModel):
    kind: Literal["row_count", "numeric_sum"]
    field: Optional[str] = None
    tolerance: float = Field(1e-6, ge=0)
    input_product_fields: Optional[Annotated[list[_NonEmptyString], Field(min_length=2)]] = None

    @model_validator(mode="after")
    def require_sum_field(self) -> ConservationRule:
        if self.kind == "numeric_sum":
            if self.field is None or not self.field.strip():
                raise ValueError("numeric_sum requires a non-empty field")
            self.field = self.field.strip()
        elif self.input_product_fields is not None:
            raise ValueError("input_product_fields requires a numeric_sum rule")
        return self


class GateStepConfig(_ManifestModel):
    source_step: str
    records_key: str = "records"
    quarantine_flag_field: str = "quarantined"
    quarantine_reason_field: str = "quarantine_reason"
    editable_columns: list[str] = Field(default_factory=list)
    conservation_rules: list[ConservationRule] = Field(default_factory=list)


class LlmStepConfig(_ManifestModel):
    prompt_template: str
    output_schema: dict[str, Any]
    model_slot: _NonEmptyString
    context_policy: dict[str, JsonValue] = Field(default_factory=lambda: {
        "id": "single_turn_json", "template_version": 1, "params": {},
    })
    source_step: Optional[_NonEmptyString] = None
    records_key: _NonEmptyString = "records"
    output_field: Optional[_NonEmptyString] = None
    quarantine_on_error: bool = True
    enforce_contract_hash: bool = False

    @model_validator(mode="after")
    def validate_contract(self) -> LlmStepConfig:
        canonical_contract_hash(self.context_policy, [], self.output_schema)
        try:
            jsonschema.Draft202012Validator.check_schema(self.output_schema)
        except jsonschema.SchemaError:
            raise ValueError("invalid llm_step output schema") from None
        if self.output_field is not None and self.source_step is None:
            raise ValueError("output_field requires source_step")
        return self

    @field_validator("prompt_template")
    @classmethod
    def inside_prompts(cls, value: str) -> str:
        return _package_relative_path(value, "prompts") if value else value


HttpMethod = Literal["GET", "POST", "PUT", "PATCH", "DELETE"]


def validate_http_path(path: str) -> str:
    if (not path.startswith("/") or any(piece in path for piece in ("..", "//", "\\", "#", "?"))
            or re.search(r"%(2e|2f|5c|25|0[0-9a-f]|1[0-9a-f]|7f)|%(?![0-9a-f]{2})", path, re.I)
            or " " in path or not path.isprintable()
            or "." in path.split("/")):
        raise ValueError("invalid connector path")
    return path


class ConnectorSlotSpec(_ManifestModel):
    slot: _NonEmptyString
    required_methods: list[HttpMethod] = Field(default_factory=lambda: ["GET"])
    required_paths: list[str] = Field(default_factory=list)
    description: str = ""

    @field_validator("required_paths")
    @classmethod
    def paths(cls, paths: list[str]) -> list[str]:
        return [validate_http_path(path) for path in paths]


class HttpPaginationConfig(_ManifestModel):
    page_param: _NonEmptyString = "page"
    page_size_param: _NonEmptyString = "page_size"
    page_size: int = Field(50, ge=1, le=500)
    items_field: _NonEmptyString = "rows"
    total_pages_field: _NonEmptyString = "total_pages"
    max_pages: int = Field(100, ge=1, le=1000)

    @model_validator(mode="after")
    def distinct_params(self) -> HttpPaginationConfig:
        if self.page_param == self.page_size_param:
            raise ValueError("pagination requires distinct query parameters")
        return self


class OutcomeQueryConfig(_ManifestModel):
    path: str
    query_param: _NonEmptyString = "idempotency_key"
    status_field: _NonEmptyString = "status"
    completed_values: list[_NonEmptyString] = Field(default_factory=lambda: ["completed", "created", "duplicate_ignored"])
    not_applied_values: list[_NonEmptyString] = Field(default_factory=lambda: ["not_applied", "missing"])
    receipt_field: _NonEmptyString = "report"

    _path = field_validator("path")(validate_http_path)

    @model_validator(mode="after")
    def distinct_statuses(self) -> OutcomeQueryConfig:
        if set(self.completed_values).intersection(self.not_applied_values):
            raise ValueError("ambiguous outcome status contract")
        return self


class HttpStepConfig(_ManifestModel):
    connector_slot: _NonEmptyString
    method: HttpMethod
    path: str
    query_params: dict[str, JsonValue] = Field(default_factory=dict)
    headers: dict[str, str] = Field(default_factory=dict)
    pagination: Optional[HttpPaginationConfig] = None
    source_step: Optional[_NonEmptyString] = None
    records_key: Optional[_NonEmptyString] = None
    body_template: Optional[dict[str, JsonValue]] = None
    operation_key_fields: list[_NonEmptyString] = Field(default_factory=list)
    idempotency_key_template: Optional[_NonEmptyString] = None
    outcome_query: Optional[OutcomeQueryConfig] = None

    _path = field_validator("path")(validate_http_path)

    @model_validator(mode="after")
    def validate_dispatch(self) -> HttpStepConfig:
        if self.method != "GET" and self.pagination is not None:
            raise ValueError("pagination requires GET")
        if self.method == "GET" and any((self.source_step, self.body_template is not None, self.outcome_query)):
            raise ValueError("GET does not support write dispatch")
        if self.records_key is not None and self.source_step is None:
            raise ValueError("records_key requires source_step")
        return self


class ModelSlotSpec(_ManifestModel):
    slot: str
    sha256: str
    filename: str
    description: str = ""
    required: bool = True

    _digest = field_validator("sha256")(validate_sha256)


class OutputArtifactSpec(_ManifestModel):
    name: _NonEmptyString
    kind: Literal["json", "csv", "xlsx", "metric", "report"]
    path_key: _NonEmptyString
    description: str = ""


_CONFIG_TYPES = {
    NodeType.input_form: InputFormConfig,
    NodeType.python_step: PythonStepConfig,
    NodeType.gate_step: GateStepConfig,
    NodeType.llm_step: LlmStepConfig,
    NodeType.http_step: HttpStepConfig,
}


class WorkflowNode(_ManifestModel):
    id: str
    type: NodeType = Field(strict=False)
    title: str = ""
    depends_on: list[str] = Field(default_factory=list)
    config: dict[str, Any]

    def typed_config(self) -> _ManifestModel:
        return _CONFIG_TYPES[self.type].model_validate(self.config)

    @model_validator(mode="after")
    def validate_config(self) -> WorkflowNode:
        self.config = self.typed_config().model_dump()
        return self


class WorkflowManifest(_ManifestModel):
    schema_version: Literal["1.0"] = "1.0"
    package_id: str
    version: str
    name: str
    description: str = ""
    nodes: list[WorkflowNode]
    model_slots: list[ModelSlotSpec] = Field(default_factory=list)
    connector_slots: list[ConnectorSlotSpec] = Field(default_factory=list)
    output_artifacts: list[OutputArtifactSpec] = Field(default_factory=list)

    def topological_order(self) -> list[WorkflowNode]:
        by_id = {node.id: node for node in self.nodes}
        if len(by_id) != len(self.nodes):
            raise ValueError("duplicate node ID")
        children: dict[str, list[str]] = {key: [] for key in by_id}
        pending = {}
        for node in self.nodes:
            pending[node.id] = len(node.depends_on)
            for parent in node.depends_on:
                if parent == node.id or parent not in by_id:
                    raise ValueError(f"invalid dependency {parent!r} on node {node.id!r}")
                children[parent].append(node.id)

        ready = deque(key for key in by_id if pending[key] == 0)
        order = []
        while ready:
            key = ready.popleft()
            order.append(by_id[key])
            for child in children[key]:
                pending[child] -= 1
                if pending[child] == 0:
                    ready.append(child)
        if len(order) != len(by_id):
            raise ValueError("cycle in node dependencies")
        return order

    @model_validator(mode="after")
    def validate_workflow(self) -> WorkflowManifest:
        self.topological_order()
        if not any(node.type == NodeType.input_form for node in self.nodes):
            raise ValueError("workflow requires an input_form")
        if self.output_artifacts and not any(
            node.type in (NodeType.python_step, NodeType.llm_step, NodeType.http_step) for node in self.nodes
        ):
            raise ValueError("output_artifacts requires an artifact-producing step")
        slots = {model.slot for model in self.model_slots}
        if len(slots) != len(self.model_slots):
            raise ValueError("duplicate model slot")
        connectors = {spec.slot for spec in self.connector_slots}
        if len(connectors) != len(self.connector_slots):
            raise ValueError("duplicate connector slot")
        for node in self.nodes:
            if node.type in (NodeType.http_step, NodeType.llm_step):
                if node.type == NodeType.http_step and node.config["connector_slot"] not in connectors:
                    raise ValueError("unknown connector slot")
                source = node.config["source_step"]
                if source is not None and source not in node.depends_on:
                    raise ValueError("source_step must be a direct dependency")
            if node.type == NodeType.python_step:
                for slot in node.config["required_blobs"].values():
                    if slot not in slots:
                        raise ValueError(f"unknown model slot {slot!r} on node {node.id!r}")
            if node.type == NodeType.gate_step and node.config["source_step"] not in node.depends_on:
                raise ValueError(f"source_step must be a direct dependency of {node.id!r}")
        return self


@dataclass(frozen=True)
class LoadedPackage:
    package_dir: Path
    manifest: WorkflowManifest
    manifest_sha256: str


def _contained_path(path: Path, directory: Path, *, strict: bool = True) -> Path:
    target = path.resolve(strict=strict)
    if target == directory or not target.is_relative_to(directory):
        raise ValueError(f"{path} resolves outside {directory}")
    return target


def _executable_paths(root: Path):
    pending = [root / name for name in ("steps", "prompts") if (root / name).exists()
               or (root / name).is_symlink()]
    pending.append(root / "manifest.json")
    while pending:
        path = pending.pop()
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise ValueError("linked executable package entry")
        if stat.S_ISDIR(info.st_mode):
            pending.extend(path.iterdir())
        elif not stat.S_ISREG(info.st_mode):
            raise ValueError("invalid executable package entry")
        yield path, info


def _executable_digest(entries: list[tuple[str, str]], expected_manifest: Optional[str]) -> str:
    if expected_manifest is not None and ("manifest.json", expected_manifest) not in entries:
        raise ResumeIntegrityError("package manifest changed")
    return hashlib.sha256(json.dumps(sorted(entries), separators=(",", ":")).encode()).hexdigest()


def compute_package_digest(package_dir: Path, *, expected_manifest: Optional[str] = None) -> str:
    """Fingerprint the complete executable contract, including filenames."""
    root = Path(package_dir)
    entries = [(path.relative_to(root).as_posix(), hashlib.sha256(path.read_bytes()).hexdigest())
               for path, info in _executable_paths(root) if stat.S_ISREG(info.st_mode)]
    return _executable_digest(entries, expected_manifest)


def registration_digests(package: LoadedPackage) -> tuple[str, str]:
    """Hash the canonical archive and its executable content from the same bytes."""
    root = package.package_dir
    digest = hashlib.sha256()
    entries = []

    class Sink:
        def write(self, data: bytes) -> int:
            digest.update(data)
            return len(data)

    paths = sorted(_executable_paths(root), key=lambda entry: entry[0].relative_to(root).as_posix())
    with tarfile.open(fileobj=Sink(), mode="w|", format=tarfile.PAX_FORMAT) as archive:
        for path, status in [(root, root.stat()), *paths]:
            entry = tarfile.TarInfo(path.relative_to(root.parent).as_posix())
            if stat.S_ISDIR(status.st_mode):
                entry.type, entry.mode = tarfile.DIRTYPE, 0o555
                archive.addfile(entry)
            else:
                data = path.read_bytes()
                entries.append((path.relative_to(root).as_posix(), hashlib.sha256(data).hexdigest()))
                entry.size, entry.mode = len(data), 0o444
                archive.addfile(entry, io.BytesIO(data))
    return digest.hexdigest(), _executable_digest(entries, package.manifest_sha256)


def load_package(package_dir: Path, *, expected_sha256: Optional[str] = None) -> LoadedPackage:
    root = Path(package_dir).resolve(strict=True)
    manifest_path = _contained_path(root / "manifest.json", root)
    content = manifest_path.read_bytes()
    digest = hashlib.sha256(content).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ResumeIntegrityError("package manifest changed")
    manifest = WorkflowManifest.model_validate_json(content)
    for node in manifest.nodes:
        if node.type == NodeType.python_step:
            steps = _contained_path(root / "steps", root)
            script = _contained_path(root / node.config["script"], steps)
            if not script.is_file():
                raise ValueError(f"expected a script file at {script}")
        elif node.type == NodeType.llm_step and node.config["prompt_template"]:
            template = _contained_path(root / node.config["prompt_template"], root / "prompts", strict=False)
            if template.exists() and not template.is_file():
                raise ValueError(f"expected a prompt template file at {template}")
    return LoadedPackage(root, manifest, digest)


def installed_packages(root: Path, registered=(), *, confined=True, loader=load_package):
    """Read both deployment layouts and isolate invalid catalog entries."""
    packages, errors = [], {}
    try:
        root = root.resolve()
        paths = set(registered).union(root.glob("*.lilies"), root.glob(".versions/*/*/*.lilies"))
    except (OSError, RuntimeError, ValueError) as exc:
        return [], {str(root): str(exc)}
    seen = set()
    for entry in sorted(paths):
        try:
            path = entry.resolve(strict=True)
            if confined and (path == root or not path.is_relative_to(root)
                             or not (path / "manifest.json").resolve().is_relative_to(root)):
                continue
            if path.is_dir() and path not in seen:
                packages.append(loader(path))
                seen.add(path)
        except (OSError, RuntimeError, ValueError) as exc:
            errors[str(entry)] = str(exc)
    return packages, errors


class ActivePackages(dict[str, tuple[str, str]]):
    """Active pointers plus registered versions that require an explicit selection."""

    def __init__(self, selected: dict[str, tuple[str, str]], versions: dict[tuple[str, str], str],
                 installations: dict[Path, tuple[str, str, str]]):
        super().__init__(selected)
        self.versions = versions
        self.installations = installations


def package_is_active(package: LoadedPackage, root: Path, pointers: dict[str, tuple[str, str]]) -> bool:
    key, version = package.manifest.package_id, package.manifest.version
    selected = pointers.get(key)
    if isinstance(pointers, ActivePackages):
        pin = pointers.installations.get(package.package_dir)
        version_digest = pointers.versions.get((key, version))
        if pin or version_digest:
            if selected != (version, str(package.package_dir)) or pin and pin[:2] != (key, version):
                return False
            try:
                digest = compute_package_digest(package.package_dir, expected_manifest=package.manifest_sha256)
            except (OSError, RuntimeError, ValueError):
                return False
            return (pin is None or pin[2] == digest) and (version_digest is None or version_digest == digest)
    if selected is not None:
        return selected == (version, str(package.package_dir))
    return not package.package_dir.is_relative_to(root / ".versions")
