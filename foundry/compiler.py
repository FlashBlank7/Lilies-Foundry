from __future__ import annotations

import csv
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import tarfile
import tempfile
from contextlib import closing, nullcontext
from pathlib import Path, PureWindowsPath
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field

from lilies.cas import BlobStore, canonical_contract_hash, validate_sha256
from lilies.db import Database, _decode
from lilies.manifest import NodeType, WorkflowManifest, load_package
from lilies.model_host import (AdapterRegistration, Digest, MockModelRegistration, ModelRegistration,
                               ModelRegistry, Name, _json_value, load_adapter_weights, load_projection_base)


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


def _files(root):
    """Enumerate without following directory links, including Windows junctions."""
    _regular(root)
    files = {}
    pending = [root]
    while pending:
        for path in pending.pop().iterdir():
            _regular(path)
            if path.is_dir():
                pending.append(path)
            else:
                files[path.relative_to(root).as_posix()] = _digest(path)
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
    files = _files(root)
    package = load_package(root)
    if files.get("manifest.json") != package.manifest_sha256:
        raise ValueError("manifest changed during validation")
    _read(root / "manifest.json")  # Reject duplicate JSON members, including inside node configs.
    hashes = {}
    for node in package.manifest.nodes:
        if node.type == NodeType.llm_step:
            cfg = node.config
            if cfg["prompt_template"] and not (root / cfg["prompt_template"]).is_file():
                raise ValueError("missing prompt template")
            hashes[node.id] = canonical_contract_hash(cfg["context_policy"], [], cfg["output_schema"])
    return package, hashes, files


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
            raise ValueError("unknown model slot")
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
                sample_headers=sample)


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
        if "adapter_config" in metadata:
            config = metadata["adapter_config"]
            if (not isinstance(config, dict)
                    or config.get("base_model_name_or_path", self.base_model_path) != self.base_model_path):
                raise ValueError("adapter config differs from base_model_path")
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
    archive_digest = _archive_hash(root)
    required = {*slots.values(), archive_digest}
    seen_ids, seen_slots = set(), set()
    for binding in bindings:
        registration = binding.registration(binding.base_model_path)
        if registration.adapter_id in seen_ids or binding.slot_name in seen_slots:
            raise ValueError("duplicate adapter binding")
        seen_ids.add(registration.adapter_id)
        seen_slots.add(binding.slot_name)
        pins = {hashes[n.id] for n in manifest.nodes
                if n.type == NodeType.llm_step and n.config["model_slot"] == binding.slot_name}
        if pins != {binding.expected_contract_hash}:
            raise ValueError("adapter contract differs from package slot")
        if slots.get(binding.slot_name, binding.blob_sha256) != binding.blob_sha256:
            raise ValueError("adapter digest differs from package slot")
        required.add(binding.blob_sha256)
        config = (binding.adapter_metadata or {}).get("adapter_config", {})
        if "base_blob_sha256" in config:
            required.add(validate_sha256(config["base_blob_sha256"]))
    missing = {node.config["model_slot"] for node in manifest.nodes if node.type == NodeType.llm_step}
    missing = (missing & slots.keys()) - seen_slots
    if missing:
        raise ValueError("missing adapter registrations for pinned slots: " + ", ".join(sorted(missing)))
    return _Bundle(package_name=root.name, manifest_sha256=package.manifest_sha256,
                   package_archive_sha256=archive_digest, package_files=files, blobs=sorted(required), adapter_registrations=bindings)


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
    if dest.exists() and any(dest.iterdir()):
        raise ValueError("bundle destination must be empty")
    if adapter_registrations is not None and not isinstance(adapter_registrations, list):
        raise ValueError("expected an array of adapter registrations")
    bindings = [_Binding.model_validate(item) for item in (adapter_registrations or [])]
    contract = _bundle_contract(root, bindings)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=dest.parent) as temp:
        staged = Path(temp) / "bundle"
        copy = staged / "package" / root.name
        shutil.copytree(root, copy, symlinks=True)
        if _files(copy) != contract.package_files:
            raise ValueError("package changed during export")
        store = BlobStore(staged)
        archive_path = Path(temp) / "package.tar"
        with archive_path.open("wb") as stream:
            _archive(copy, stream)
        store.ingest_file(archive_path, contract.package_archive_sha256)
        source = BlobStore(source_data_dir, create=False)
        for digest in contract.blobs:
            if digest != contract.package_archive_sha256:
                store.ingest_file(source.resolve(digest), digest)
        result = contract.model_dump(exclude_none=True)
        _write(staged / "bundle_manifest.json", result)
        _publish(staged, dest)
    return result


def _binding_plan(conn, base, bindings):
    models, adapters = {}, {}
    if conn is not None and conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='registered_models'").fetchone():
        for row in conn.execute("SELECT * FROM registered_models"):
            data = _decode(row)
            data.pop("created_at")
            cls = MockModelRegistration if data.get("mock_responses") is not None else ModelRegistration
            if cls is ModelRegistration:
                data.pop("mock_responses", None)
            models[data["model_id"]] = cls.model_validate(data)
        for row in conn.execute("SELECT * FROM registered_adapters"):
            data = _decode(row)
            data.pop("created_at")
            adapters[data["slot_name"]] = AdapterRegistration.model_validate(data)
    ids = {a.adapter_id for a in adapters.values()}
    add_base = base is not None and base.model_id not in models
    if base is not None:
        if base.model_id in adapters:
            raise ValueError("base model conflicts with an adapter slot")
        if not add_base and models[base.model_id] != base:
            raise ValueError("different base model already installed")
        models[base.model_id] = base
    pending, resolved = [], {}
    for binding in bindings:
        base_id = base.model_id if base else binding.base_model_path
        if not binding.base_model_id and base is None and base_id not in models:
            if binding.slot_name in adapters:
                base_id = adapters[binding.slot_name].base_model_id
            else:
                matches = [m.model_id for m in models.values() if m.served_model_name == base_id]
                if len(matches) == 1:
                    base_id = matches[0]
        adapter = binding.registration(base_id)
        if adapter.slot_name in models or adapter.base_model_id not in models:
            raise ValueError("adapter requires a distinct slot and registered base")
        model = models[adapter.base_model_id]
        config = (adapter.adapter_metadata or {}).get("adapter_config", {})
        if model.provider_kind == "local_safetensors":
            if config.get("base_blob_sha256") != model.base_blob_sha256:
                raise ValueError("adapter and registered base digests differ")
        elif "base_model_name_or_path" in config:
            base_paths = {model.served_model_name}
            if model.provider_kind == "vllm" and os.getenv("LILIES_VLLM_ADAPTER_DIR"):
                base_paths.add(os.getenv("LILIES_VLLM_BASE_MODEL_PATH", model.served_model_name))
            if binding.base_model_path not in base_paths:
                raise ValueError("adapter and registered base model paths differ")
        resolved[binding.slot_name] = model
        if model.served_model_name == adapter.adapter_id:
            raise ValueError("adapter conflicts with served model name")
        if adapter.slot_name in adapters:
            if adapters[adapter.slot_name] != adapter:
                raise ValueError("different adapter already installed")
        elif adapter.adapter_id in ids:
            raise ValueError("adapter identifier already installed")
        else:
            pending.append(adapter)
    return add_base, pending, resolved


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


def import_offline_bundle(bundle_dir: Path, appliance_data_dir: Path, appliance_packages_dir: Path,
                          base_model_config: Optional[dict] = None) -> dict:
    root = Path(bundle_dir)
    _regular(root)
    index = root / "bundle_manifest.json"
    _regular(index)
    manifest = _Bundle.model_validate(_read(index))
    parent = root / "package"
    _regular(parent)
    package = parent / _package_name(manifest.package_name)
    if list(parent.iterdir()) != [package]:
        raise ValueError("unexpected package entries")
    if _bundle_contract(package, manifest.adapter_registrations) != manifest:
        raise ValueError("bundle package or digest inventory changed")
    _regular(root / "blobs")
    blobs = root / "blobs" / "sha256"
    if _files(blobs) != {digest: digest for digest in manifest.blobs}:
        raise ValueError("bundle blob digest mismatch")

    base = None
    if base_model_config is not None:
        cls = MockModelRegistration if "mock_responses" in base_model_config else ModelRegistration
        base = cls.model_validate(base_model_config)
    parent = Path(appliance_packages_dir)
    destination = parent / package.name
    if destination.resolve().is_relative_to(root.resolve()) or Path(appliance_data_dir).resolve().is_relative_to(root.resolve()):
        raise ValueError("installation overlaps bundle")
    db = Database(Path(appliance_data_dir) / "lilies.db")
    store = BlobStore(appliance_data_dir, create=False)
    if db.db_path.exists():
        with db.connect(read_only=True) as conn:
            _, _, models = _binding_plan(conn, base, manifest.adapter_registrations)
    else:
        _, _, models = _binding_plan(None, base, manifest.adapter_registrations)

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
        if model.base_blob_sha256:
            asset(model.base_blob_sha256)
        if model.provider_kind == "local_safetensors":
            weights, _ = load_projection_base(asset(model.base_blob_sha256))
            dimension = weights["head.weight"].shape[1]
        load_adapter_weights(blobs / binding.blob_sha256, config, dimension)

    def check_destination():
        if not destination.exists() and not destination.is_symlink():
            return
        files = _files(destination)
        if files != manifest.package_files or _archive_hash(destination) != manifest.package_archive_sha256:
            raise ValueError("different package already installed")
        if any((destination / name).stat().st_mode & stat.S_IWRITE for name in files):
            raise ValueError("installed package files must be read-only")

    check_destination()
    parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=parent) as temp:
        staged = Path(temp) / package.name
        shutil.copytree(package, staged, symlinks=True)
        if _files(staged) != manifest.package_files or _archive_hash(staged) != manifest.package_archive_sha256:
            raise ValueError("package changed during import")
        load_package(staged, expected_sha256=manifest.manifest_sha256)
        store.directory.mkdir(parents=True, exist_ok=True)
        created = []
        # Serialize imports across the registry commit and filesystem publish.
        with closing(sqlite3.connect(str(db.db_path) + ".install.lock", timeout=30)) as lock, db.connect() as conn:
            lock.execute("BEGIN IMMEDIATE")
            _InstallSchema(conn).init_schema()  # Acquires BEGIN IMMEDIATE.
            add_base, pending, _ = _binding_plan(conn, base, manifest.adapter_registrations)
            check_destination()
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
                if conn.execute("PRAGMA foreign_key_check").fetchone():
                    raise ValueError("invalid model binding references")
                conn.commit()
            except BaseException:
                for path in created:
                    path.chmod(0o600)
                    path.unlink()
                raise
            if publish:
                try:
                    staged.rename(destination)
                except OSError:
                    conn.execute("BEGIN IMMEDIATE")
                    conn.executemany("DELETE FROM registered_adapters WHERE adapter_id=?",
                                     [(adapter.adapter_id,) for adapter in pending])
                    if add_base:
                        conn.execute("DELETE FROM registered_models WHERE model_id=? AND NOT EXISTS "
                                     "(SELECT 1 FROM registered_adapters WHERE base_model_id=?)",
                                     (base.model_id, base.model_id))
                    conn.commit()
                    raise
    return manifest.model_dump(exclude_none=True)
