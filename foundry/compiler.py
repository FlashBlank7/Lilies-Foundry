from __future__ import annotations

import csv
import fnmatch
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tarfile
import tempfile
from contextlib import closing, nullcontext
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from lilies.cas import BlobStore, canonical_contract_hash, validate_sha256
from lilies.db import Database
from lilies.environment import canonical
from lilies.manifest import LoadedPackage, NodeType, WorkflowManifest, compute_package_digest, installed_packages, load_package
from lilies.model_host import (AdapterRegistration, Digest, MockModelRegistration, ModelRegistration,
                               ModelRegistry, Name, _adapter_base_name, _base_model_paths, _json_value, _read_registration,
                               load_adapter_weights, load_projection_base, publish_gguf, verify_gguf)


def _read(path):
    return _json_value(path.read_bytes())


def _write(path, value):
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def _regular(path):
    info = path.lstat()
    if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ValueError("linked package or bundle entry")
    if not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode)):
        raise ValueError("expected a regular file or directory")


def _digest(path):
    h = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


class FoundryCompileError(ValueError):
    pass


def _portable_relpath(name, seen):
    path = PurePosixPath(name)
    if (not path.parts or path.is_absolute() or path.as_posix() != name
            or any(p in (".", "..") or p.endswith((".", " ")) or PureWindowsPath(p).is_reserved()
                   or any(c in '<>:"\\|?*' or ord(c) < 32 for c in p) for p in path.parts)):
        raise FoundryCompileError("unsafe package path: " + name)
    folded = name.casefold()
    if folded in seen:
        raise FoundryCompileError("duplicate or case-colliding package path: " + name)
    seen.add(folded)
    return path.parts


def _files(root, *, runtime_only=False):
    """Enumerate without following directory links, including Windows junctions."""
    _regular(root)
    files = {}
    seen = set()
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            rel = path.relative_to(root)
            parts = rel.parts
            if runtime_only:
                if (parts[0] not in ("steps", "prompts") and parts != ("manifest.json",)
                        or path.name.startswith(".") or path.name == "__pycache__" or path.suffix in (".pyc", ".pyo")):
                    _regular(path)
                    continue
            _portable_relpath(rel.as_posix(), seen)
            _regular(path)
            if path.is_dir():
                pending.append(path)
                continue
            if runtime_only:
                if len(parts) == 1 and parts != ("manifest.json",):
                    continue
                if parts[0] == "steps" and any(fnmatch.fnmatchcase(path.name.lower(), pattern)
                        for pattern in ("test_*.py", "*_test.py", "assert_*.py")):
                    raise FoundryCompileError("development script under steps: " + path.name)
            files[rel.as_posix()] = _digest(path)
    return files


def _sample_headers(path):
    if path.suffix.lower() == ".csv":
        with path.open(encoding="utf-8-sig", newline="") as stream:
            return [dict(headers=next(csv.reader(stream), []))]
    if path.suffix.lower() == ".xlsx":
        from openpyxl import load_workbook
        workbook = load_workbook(path, read_only=True, data_only=True)
        try:
            return [dict(sheet=sheet.title, headers=[str(v) if v is not None else "" for v in next(
                sheet.values, ())]) for sheet in workbook.worksheets]
        finally:
            workbook.close()
    raise ValueError("expected a CSV or XLSX sample")


def _package_name(name):
    if (not isinstance(name, str) or not name.endswith(".lilies") or len(name) <= len(".lilies")
            or PureWindowsPath(name).name != name or any(c in '<>:"/\\|?*' or ord(c) < 32 for c in name)
            or PureWindowsPath(name).is_reserved()):
        raise ValueError("invalid package directory name")
    return name


def _inspect_package(root):
    _package_name(root.name)
    files = _files(root, runtime_only=True)
    package = load_package(root)
    if files.get("manifest.json") != package.manifest_sha256:
        raise ValueError("manifest changed during validation")
    _read(root / "manifest.json")  # Reject duplicate JSON members, including inside node configs.
    hashes = {}
    for node in package.manifest.nodes:
        if node.type == NodeType.python_step and (root / node.config["script"]).relative_to(root).as_posix() not in files:
            raise FoundryCompileError("step script is outside the delivery inventory")
        if node.type == NodeType.llm_step:
            cfg = node.config
            if cfg["prompt_template"] and (root / cfg["prompt_template"]).relative_to(root).as_posix() not in files:
                raise ValueError("missing prompt template")
            hashes[node.id] = canonical_contract_hash(cfg["context_policy"], [], cfg["output_schema"])
    return package, hashes, files


_SUPPORTED_SCHEMA_KEYS = frozenset({
    "$schema", "title", "description", "default", "type", "properties", "required", "additionalProperties",
    "items", "maxItems", "minItems", "uniqueItems", "enum", "const", "minLength", "maxLength", "pattern",
    "format", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
})


def check_llm_step_narrowness(manifest):
    """Inspect ordinary schema properties and items without expanding references."""
    warnings = []
    partial = False

    def visit(node_id, schema, pointer, depth):
        nonlocal partial
        if not isinstance(schema, dict):
            return
        partial |= (not schema.keys() <= _SUPPORTED_SCHEMA_KEYS or schema.get("additionalProperties") not in (None, False)
                    or "items" in schema and not isinstance(schema["items"], dict))
        types = schema.get("type", [])
        types = types if isinstance(types, list) else [types]
        array_capable = "type" not in schema or "array" in types
        object_capable = "type" not in schema or "object" in types
        props = schema.get("properties") if object_capable else None
        is_object = object_capable and (not pointer or "object" in types or bool(schema.keys() & {"properties", "additionalProperties", "required"}))
        object_depth = depth + int(is_object)
        item = schema.get("items", {})
        allows_objects = item is True
        if isinstance(item, dict) and ("type" in item or item.keys() <= _SUPPORTED_SCHEMA_KEYS):
            item_types = item.get("type", ["object"])
            allows_objects = item_types == "object" or isinstance(item_types, list) and "object" in item_types
            if isinstance(item.get("enum"), list):
                allows_objects &= any(isinstance(value, dict) for value in item["enum"])
            if "const" in item:
                allows_objects &= isinstance(item["const"], dict)
        bound = schema.get("maxItems")
        bounded = (isinstance(bound, int) and not isinstance(bound, bool)
                   or isinstance(bound, float) and bound.is_integer()) and bound >= 0
        unbounded = (array_capable and ("array" in types or schema.keys() & {"items", "minItems", "uniqueItems"}) and allows_objects
                     and not bounded and not {"enum", "const"}.intersection(schema))
        if (not pointer and isinstance(props, dict) and len(props) > 6) or (object_depth > 2 and is_object) or unbounded:
            warnings.append(dict(node_id=node_id, json_pointer=pointer, code="NARROW_OUTPUT_SCHEMA"))
        if ("number" in types or "integer" in types) and not {"enum", "const"}.intersection(schema):
            warnings.append(dict(node_id=node_id, json_pointer=pointer, code="MOVE_NUMERIC_CALC_TO_PYTHON_STEP"))
        if isinstance(props, dict):
            for name, child in props.items():
                visit(node_id, child, pointer + "/properties/" + name.replace("~", "~0").replace("/", "~1"), object_depth)
        if object_capable:
            visit(node_id, schema.get("additionalProperties"), f"{pointer}/additionalProperties", object_depth)
        if array_capable:
            visit(node_id, schema.get("items"), f"{pointer}/items", depth)
        if array_capable and isinstance(schema.get("prefixItems"), list):
            for index, child in enumerate(schema["prefixItems"]):
                visit(node_id, child, f"{pointer}/prefixItems/{index}", depth)

    if isinstance(manifest, WorkflowManifest):
        manifest = manifest.model_dump()
    for node in manifest["nodes"]:
        if node["type"] == NodeType.llm_step:
            visit(node["id"], node["config"]["output_schema"], "", 0)
    return dict(schema_warnings=sorted(warnings, key=lambda w: (w["node_id"], w["json_pointer"], w["code"])),
                analysis_partial=partial)


def compile_or_validate_package(package_dir: Path, sample_csv_or_xlsx: Optional[Path] = None,
                                update_model_slot: Optional[tuple[str, str]] = None) -> dict:
    root = Path(package_dir)
    package, hashes, _ = _inspect_package(root)
    sample = _sample_headers(sample_csv_or_xlsx) if sample_csv_or_xlsx is not None else []
    if update_model_slot is not None:
        manifest_path = root / "manifest.json"
        raw = _read(manifest_path)
        slot_name, digest = update_model_slot
        validate_sha256(digest)
        slot = next((entry for entry in raw.get("model_slots", []) if entry["slot"] == slot_name), None)
        if slot is None:
            if not any(n.type == NodeType.llm_step and n.config["model_slot"] == slot_name for n in package.manifest.nodes):
                raise ValueError("unknown model slot")
            slot = dict(slot=slot_name, filename="adapter_model.safetensors")
            raw.setdefault("model_slots", []).append(slot)
        slot["sha256"] = digest
        WorkflowManifest.model_validate(raw)
        with tempfile.NamedTemporaryFile(dir=root, delete=False) as f:
            staged = Path(f.name)
        try:
            _write(staged, raw)
            staged.replace(manifest_path)
        finally:
            staged.unlink(missing_ok=True)
        package = load_package(root)
    return dict(package_id=package.manifest.package_id, version=package.manifest.version,
                package_name=root.name, manifest_sha256=package.manifest_sha256,
                nodes=[n.id for n in package.manifest.topological_order()], llm_contract_hashes=hashes,
                sample_headers=sample, **check_llm_step_narrowness(package.manifest))


class _Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    slot_name: Name
    blob_sha256: Digest
    expected_contract_hash: Digest
    base_model_path: Name
    base_model_id: Optional[Name] = None
    adapter_id: Optional[Name] = None
    adapter_metadata: Optional[dict] = None

    def registration(self, base_id):
        metadata = dict(self.adapter_metadata or {})
        if metadata.setdefault("base_model_path", self.base_model_path) != self.base_model_path:
            raise ValueError("inconsistent adapter base_model_path")
        if not isinstance(metadata.get("adapter_config", {}), dict):
            raise ValueError("expected an adapter config object")
        return AdapterRegistration(adapter_id=self.adapter_id or self.slot_name, slot_name=self.slot_name,
                                   base_model_id=self.base_model_id or base_id, blob_sha256=self.blob_sha256,
                                   expected_contract_hash=self.expected_contract_hash, adapter_metadata=metadata)


class _Bundle(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    package_name: str
    manifest_sha256: Digest
    package_archive_sha256: Digest
    package_files: dict[str, Digest]
    blobs: list[Digest]
    adapter_registrations: list[_Binding] = Field(default_factory=list)


def _archive(root, sink):
    """Canonical tar with fixed ownership, modes, timestamps and entry order."""
    with tarfile.open(fileobj=sink, mode="w|", format=tarfile.PAX_FORMAT) as archive:
        for path in [root, *sorted(root.rglob("*"), key=lambda p: p.relative_to(root).as_posix())]:
            _regular(path)
            info = tarfile.TarInfo(path.relative_to(root.parent).as_posix())
            if path.is_dir():
                info.type, info.mode = tarfile.DIRTYPE, 0o555
                archive.addfile(info)
            else:
                info.mode, info.size = 0o444, path.stat().st_size
                with path.open("rb") as stream:
                    archive.addfile(info, stream)


class _ArchiveHash:
    def __init__(self):
        self.digest = hashlib.sha256()

    def write(self, data):
        self.digest.update(data)
        return len(data)


def _archive_hash(root):
    sink = _ArchiveHash()
    _archive(root, sink)
    return sink.digest.hexdigest()


def _bundle_contract(root, bindings):
    package, hashes, files = _inspect_package(root)
    manifest = package.manifest
    slots = {entry.slot: entry.sha256 for entry in manifest.model_slots}
    if _files(root) != files:
        raise FoundryCompileError("unexpected file in delivery package")
    archive_digest = _archive_hash(root)
    required = {*slots.values(), archive_digest}
    seen_ids, seen_slots = set(), set()
    for binding in bindings:
        registration = binding.registration(binding.base_model_path)
        if registration.adapter_id in seen_ids or binding.slot_name in seen_slots:
            raise ValueError("duplicate adapter binding")
        seen_ids.add(registration.adapter_id)
        seen_slots.add(binding.slot_name)
        if slots.get(binding.slot_name) != binding.blob_sha256:
            raise FoundryCompileError(f"model_slots must pin the adapter digest for {binding.slot_name}")
        pins = {hashes[n.id] for n in manifest.nodes
                if n.type == NodeType.llm_step and n.config["model_slot"] == binding.slot_name}
        if pins != {binding.expected_contract_hash}:
            raise ValueError("adapter contract differs from package slot")
        metadata = binding.adapter_metadata or {}
        if "gguf_sha256" in metadata:
            required.add(validate_sha256(metadata["gguf_sha256"]))
        config = metadata.get("adapter_config", {})
        if "base_blob_sha256" in config:
            required.add(validate_sha256(config["base_blob_sha256"]))
    llm_slots = {n.config["model_slot"] for n in manifest.nodes if n.type == NodeType.llm_step}
    unbound = (llm_slots & slots.keys()) - seen_slots
    missing = sorted(unbound - {"base"})
    if missing:
        raise FoundryCompileError("missing adapter registrations for pinned slots: " + ", ".join(missing))
    contract = _Bundle(package_name=root.name, manifest_sha256=package.manifest_sha256,
                       package_archive_sha256=archive_digest, package_files=files, blobs=sorted(required),
                       adapter_registrations=bindings)
    return contract, slots["base"] if "base" in unbound else None


def _publish(staged, destination):
    if destination.is_dir():
        destination.rmdir()  # Only replace an empty directory.
    staged.rename(destination)


def export_offline_bundle(package_dir: Path, source_data_dir: Path, bundle_dir: Path,
                          adapter_registrations: Optional[list[dict]] = None) -> dict:
    root = Path(package_dir)
    dest = Path(bundle_dir).resolve()
    if dest.is_relative_to(root.resolve()) or root.resolve().is_relative_to(dest):
        raise ValueError("bundle overlaps package")
    single_file = dest.suffix == ".tar" and not dest.is_dir()
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise ValueError("bundle destination must be empty")
    if adapter_registrations is not None and not isinstance(adapter_registrations, list):
        raise ValueError("expected an array of adapter registrations")
    bindings = [_Binding.model_validate(item) for item in (adapter_registrations or [])]
    _, _, runtime_files = _inspect_package(root)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        staged = Path(temp) / "bundle"
        copy = staged / "package" / root.name
        for name in runtime_files:
            target = copy / name
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(root / name, target, follow_symlinks=False)
        contract, _ = _bundle_contract(copy, bindings)
        if contract.package_files != runtime_files:
            raise ValueError("package changed during export")
        store = BlobStore(staged)
        archive_path = Path(temp) / "package.tar"
        with archive_path.open("wb") as stream:
            _archive(copy, stream)
        store.ingest_file(archive_path, contract.package_archive_sha256)
        source = BlobStore(source_data_dir, create=False)
        for binding in bindings:
            metadata = binding.adapter_metadata or {}
            if "gguf_sha256" in metadata:
                verify_gguf(source.resolve(metadata["gguf_sha256"]))
        for digest in contract.blobs:
            if digest != contract.package_archive_sha256:
                store.ingest_file(source.resolve(digest), digest)
        result = contract.model_dump(exclude_none=True)
        _write(staged / "bundle_manifest.json", result)
        if single_file:
            packed = Path(temp) / "delivery.tar"
            with packed.open("xb") as stream:
                _archive(staged, stream)
            packed.chmod(0o444)
            if os.name == "nt":
                packed.rename(dest)
            else:
                os.link(packed, dest)
        else:
            _publish(staged, dest)
    return result


def _binding_plan(conn, base, bindings, pinned_base_sha256):
    models, adapters = {}, {}
    if conn is not None and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='registered_models'").fetchone():
        for row in conn.execute("SELECT * FROM registered_models"):
            models[row["model_id"]] = _read_registration(row, ModelRegistration)
        for row in conn.execute("SELECT * FROM registered_adapters"):
            adapters[row["slot_name"]] = _read_registration(row, AdapterRegistration)
    ids = {a.adapter_id for a in adapters.values()}
    add_base = base is not None and base.model_id not in models
    if base is not None:
        if base.model_id in adapters:
            raise ValueError("base model conflicts with an adapter slot")
        if not add_base and canonical(models[base.model_id].model_dump()) != canonical(base.model_dump()):
            raise ValueError("different base model already installed")
        models[base.model_id] = base
    if pinned_base_sha256 is not None:
        target = models.get("base")
        if target is None or target.base_blob_sha256 != pinned_base_sha256 or "base" in adapters:
            raise ValueError("pinned base slot requires a registered base with matching base_blob_sha256")
    pending, updates, resolved = [], [], {}
    for binding in bindings:
        config = (binding.adapter_metadata or {}).get("adapter_config", {})
        base_paths = (binding.base_model_path, _adapter_base_name(config, binding.base_model_path))
        if binding.base_model_id:
            base_id = binding.base_model_id
        elif binding.slot_name in adapters:
            base_id = adapters[binding.slot_name].base_model_id
        elif base is not None:
            base_id = base.model_id
        else:
            matches = [m.model_id for m in models.values() if m.provider_kind == "local_safetensors"
                       and m.base_blob_sha256 == config.get("base_blob_sha256")]
            if not matches:
                matches = [m.model_id for m in models.values() if m.provider_kind != "local_safetensors"
                           and all(name in _base_model_paths(m) for name in base_paths)]
            if len(matches) != 1:
                raise ValueError("adapter requires a unique registered base")
            base_id = matches[0]
        adapter = binding.registration(base_id)
        if adapter.slot_name in models or adapter.base_model_id not in models:
            raise ValueError("adapter requires a distinct slot and registered base")
        model = models[adapter.base_model_id]
        if model.provider_kind == "local_safetensors":
            if config.get("base_blob_sha256") != model.base_blob_sha256:
                raise ValueError("adapter and registered base digests differ")
        elif any(name not in _base_model_paths(model) for name in base_paths):
            raise ValueError("adapter and registered base model paths differ")
        resolved[binding.slot_name] = model
        if model.served_model_name == adapter.adapter_id:
            raise ValueError("adapter conflicts with served model name")
        if adapter.slot_name in adapters:
            old = adapters[adapter.slot_name]
            if canonical(old.model_dump()) != canonical(adapter.model_dump()):
                without_gguf = dict(adapter.adapter_metadata or {})
                if (without_gguf.pop("gguf_sha256", None) is None or "gguf_sha256" in (old.adapter_metadata or {})
                        or canonical(adapter.model_copy(update={"adapter_metadata": without_gguf}).model_dump())
                        != canonical(old.model_dump())):
                    raise ValueError("different adapter already installed")
                updates.append((adapter, old))
        elif adapter.adapter_id in ids:
            raise ValueError("adapter identifier already installed")
        else:
            pending.append(adapter)
    return add_base, pending, updates, resolved


def _freeze_package(root):
    for path in sorted(root.rglob("*"), reverse=True):
        path.chmod(0o555 if path.is_dir() else 0o444)
    root.chmod(0o555)


class _InstallSchema(Database):
    """Run the standard schema migrations within the installer's transaction."""
    def __init__(self, connection):
        self.connection = connection

    def connect(self, read_only=False):
        return nullcontext(self.connection)


def _unpack_delivery(source, destination):
    """Extract only ordinary, portable paths into a private empty directory."""
    seen = set()
    with tarfile.open(source, "r|") as archive:
        for entry in archive:
            name = entry.name
            parts = _portable_relpath(name, seen)
            if parts[0] != "bundle" or not (entry.isdir() or entry.type in (tarfile.REGTYPE, tarfile.AREGTYPE)):
                raise ValueError("unsafe or duplicate delivery archive entry")
            if len(parts) > 1 and parts[1] not in ("bundle_manifest.json", "blobs", "package"):
                raise ValueError("unexpected delivery archive entry")
            path = destination.joinpath(*parts)
            if entry.isdir():
                path.mkdir(parents=True, exist_ok=True)
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                with archive.extractfile(entry) as stream, path.open("xb") as out:
                    shutil.copyfileobj(stream, out)
    return destination / "bundle"


def import_offline_bundle(bundle_dir: Path, appliance_data_dir: Path, appliance_packages_dir: Path,
                          base_model_config: Optional[dict] = None, *, activate: bool = True) -> dict:
    if type(activate) is not bool:
        raise ValueError("activate must be a boolean")
    root = Path(bundle_dir)
    _regular(root)
    if root.is_file():
        with tempfile.TemporaryDirectory() as temp:
            unpacked = _unpack_delivery(root, Path(temp))
            return import_offline_bundle(unpacked, appliance_data_dir, appliance_packages_dir, base_model_config,
                                         activate=activate)
    index = root / "bundle_manifest.json"
    _regular(index)
    manifest = _Bundle.model_validate(_read(index))
    parent = root / "package"
    _regular(parent)
    package = parent / _package_name(manifest.package_name)
    if list(parent.iterdir()) != [package]:
        raise ValueError("unexpected package entries")
    contract, pinned_base_sha256 = _bundle_contract(package, manifest.adapter_registrations)
    if contract != manifest:
        raise ValueError("bundle package or digest inventory changed")
    _regular(root / "blobs")
    blobs = root / "blobs" / "sha256"
    if _files(blobs) != {digest: digest for digest in manifest.blobs}:
        raise ValueError("bundle blob digest mismatch")

    base = None
    if base_model_config is not None:
        cls = MockModelRegistration if "mock_responses" in base_model_config else ModelRegistration
        base = cls.model_validate(base_model_config)
    parent = Path(appliance_packages_dir).resolve()
    if (parent / package.name).resolve().is_relative_to(root.resolve()) or Path(appliance_data_dir).resolve().is_relative_to(root.resolve()):
        raise ValueError("installation overlaps bundle")
    db = Database(Path(appliance_data_dir) / "lilies.db")
    store = BlobStore(appliance_data_dir, create=False)
    if db.db_path.exists():
        with db.connect(read_only=True) as conn:
            _, _, _, models = _binding_plan(conn, base, manifest.adapter_registrations, pinned_base_sha256)
    else:
        _, _, _, models = _binding_plan(None, base, manifest.adapter_registrations, pinned_base_sha256)

    def asset(digest):
        return blobs / digest if digest in manifest.blobs else store.resolve(digest)

    for digest in manifest.blobs:
        target = store.directory / digest
        if target.exists() or target.is_symlink():
            store.resolve(digest)
    if base and base.base_blob_sha256:
        path = asset(base.base_blob_sha256)
        if base.provider_kind == "local_safetensors":
            load_projection_base(path)
    for binding in manifest.adapter_registrations:
        config = (binding.adapter_metadata or {}).get("adapter_config")
        dimension = None
        model = models[binding.slot_name]
        metadata = binding.adapter_metadata or {}
        if model.provider_kind == "llama_cpp" or "gguf_sha256" in metadata:
            verify_gguf(blobs / validate_sha256(metadata.get("gguf_sha256")))
        if model.base_blob_sha256:
            asset(model.base_blob_sha256)
        if model.provider_kind == "local_safetensors":
            weights, _ = load_projection_base(asset(model.base_blob_sha256))
            dimension = weights["head.weight"].shape[1]
        load_adapter_weights(blobs / binding.blob_sha256, config, dimension)

    def check_destination(destination):
        if not destination.exists() and not destination.is_symlink():
            return
        files = _files(destination)
        if files != manifest.package_files or _archive_hash(destination) != manifest.package_archive_sha256:
            raise ValueError("different package already installed")
        if any((destination / name).stat().st_mode & stat.S_IWRITE for name in files):
            raise ValueError("installed package files must be read-only")

    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        staged = Path(temp) / package.name
        shutil.copytree(package, staged, symlinks=True)
        if _files(staged) != manifest.package_files or _archive_hash(staged) != manifest.package_archive_sha256:
            raise ValueError("package changed during import")
        loaded = load_package(staged, expected_sha256=manifest.manifest_sha256)
        package_id, version = loaded.manifest.package_id, loaded.manifest.version
        for component in (package_id, version):
            if len(_portable_relpath(component, set())) != 1:
                raise ValueError("invalid package identity component")
        store.directory.mkdir(parents=True, exist_ok=True)
        created = []
        # Serialize imports across the registry commit and filesystem publish.
        with closing(sqlite3.connect(str(db.db_path) + ".install.lock", timeout=30)) as lock, db.connect() as conn:
            lock.execute("BEGIN IMMEDIATE")
            _InstallSchema(conn).init_schema()  # Acquires BEGIN IMMEDIATE.
            add_base, pending, updates, models = _binding_plan(conn, base, manifest.adapter_registrations, pinned_base_sha256)
            paths = [Path(p) for p, in conn.execute("SELECT package_dir FROM registered_packages")]
            installed, _ = installed_packages(parent, paths)
            previous = [p for p in installed if p.manifest.package_id == package_id]
            pin = conn.execute("SELECT archive_sha256 FROM package_versions WHERE package_id=? AND package_version=?",
                               (package_id, version)).fetchone()
            if pin and pin[0] != manifest.package_archive_sha256:
                raise ValueError("different package already installed for this version")
            matches = [p.package_dir for p in previous if p.manifest.version == version]
            if len(matches) > 1:
                raise ValueError("multiple installed copies of the same version")
            destination = parent / package.name
            if matches:
                destination, = matches
            elif previous or not activate:
                destination = parent / ".versions" / package_id / version / package.name
            for directory in destination.relative_to(parent).parents:
                ancestor = parent / directory
                if ancestor.exists() or ancestor.is_symlink():
                    _regular(ancestor)
            check_destination(destination)
            publish = not destination.exists()
            try:
                for digest in manifest.blobs:
                    record = store.ingest_file(blobs / digest, digest)
                    if not record.existed:
                        created.append(record.path)
                if publish:
                    _freeze_package(staged)
                if add_base:
                    ModelRegistry.insert_model(conn, base)
                for adapter in pending:
                    ModelRegistry.insert_adapter(conn, adapter)
                for new, old in updates:
                    conn.execute("UPDATE registered_adapters SET adapter_metadata_json=? WHERE slot_name=?",
                                 (json.dumps(new.adapter_metadata), new.slot_name))
                for binding in manifest.adapter_registrations:
                    model = models[binding.slot_name]
                    publish_gguf(store, binding.registration(model.model_id), model.provider_kind)
                if conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("invalid model binding references")
                conn.commit()
            except BaseException:
                for path in created:
                    # A published content-addressed link must retain its immutable CAS source.
                    if (store.directory.parent / "llamacpp" / (path.name + ".gguf")).exists():
                        continue
                    path.chmod(0o600)
                    path.unlink()
                raise
            published = False
            try:
                conn.execute("BEGIN IMMEDIATE")
                conn.execute("INSERT OR IGNORE INTO package_versions VALUES (?,?,?,?)",
                             (package_id, version, manifest.package_archive_sha256, compute_package_digest(staged)))
                if publish:
                    destination.parent.mkdir(parents=True, exist_ok=True)
                    staged.rename(destination)
                    published = True
                if activate:
                    db.activate_package(conn, LoadedPackage(destination, loaded.manifest, loaded.manifest_sha256))
                conn.commit()
            except BaseException:
                conn.rollback()
                if published:
                    destination.rename(staged)
                conn.execute("BEGIN IMMEDIATE")
                conn.executemany("DELETE FROM registered_adapters WHERE adapter_id=?",
                                 [(adapter.adapter_id,) for adapter in pending])
                for new, old in updates:
                    conn.execute("UPDATE registered_adapters SET adapter_metadata_json=? WHERE slot_name=?",
                                 (json.dumps(old.adapter_metadata), old.slot_name))
                if add_base:
                    conn.execute("DELETE FROM registered_models WHERE model_id=? AND NOT EXISTS "
                                 "(SELECT 1 FROM registered_adapters WHERE base_model_id=?)",
                                 (base.model_id, base.model_id))
                conn.commit()
                raise
    return manifest.model_dump(exclude_none=True)
