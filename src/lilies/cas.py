from __future__ import annotations

import hashlib
import io
import json
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO, Optional
from urllib.parse import unquote


_DIGEST = re.compile(r"[0-9a-f]{64}")
_CHUNK_SIZE = 1024 * 1024
_WRITE_BITS = stat.S_IWRITE if os.name == "nt" else 0o222
_SUBSCHEMA_MAPS = {"properties", "$defs", "definitions", "patternProperties", "dependentSchemas", "dependencies"}
_LITERAL_KEYWORDS = {
    "enum", "const", "default", "dependentRequired", "examples", "minContains", "maxContains",
    "readOnly", "writeOnly", "deprecated", "$schema", "$id", "$anchor", "$dynamicRef", "$dynamicAnchor",
    "contentEncoding", "contentMediaType", "$vocabulary",
}
_PUBLIC_KEYWORDS = _SUBSCHEMA_MAPS | _LITERAL_KEYWORDS | {
    "type", "required", "additionalProperties", "items", "prefixItems", "contains", "propertyNames",
    "additionalItems", "unevaluatedItems", "unevaluatedProperties", "contentSchema",
    "description", "title", "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "minLength",
    "maxLength", "pattern", "format", "minItems", "maxItems", "uniqueItems", "minProperties",
    "maxProperties", "multipleOf", "anyOf", "oneOf", "allOf", "not", "$ref", "if", "then", "else", "nullable",
}


class BlobIntegrityError(ValueError):
    """The bytes do not match the declared digest."""


class BlobNotFoundError(FileNotFoundError):
    """The requested digest is absent from the store."""


@dataclass(frozen=True)
class BlobRecord:
    sha256: str
    size_bytes: int
    path: Path
    existed: bool


def validate_sha256(digest: str) -> str:
    if not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
        raise ValueError("expected a 64-character lowercase SHA-256 hex digest")
    return digest


def _hash_stream(source: BinaryIO, copy_to: Optional[BinaryIO] = None) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(_CHUNK_SIZE):
        digest.update(chunk)
        size += len(chunk)
        if copy_to is not None:
            copy_to.write(chunk)
    return digest.hexdigest(), size


class BlobStore:
    def __init__(self, root: Path, *, create: bool = True):
        self.directory = Path(root) / "blobs" / "sha256"
        if create:
            self.directory.mkdir(parents=True, exist_ok=True)

    def ingest_file(self, source: Path, expected_sha256: Optional[str] = None) -> BlobRecord:
        with Path(source).open("rb") as stream:
            return self._ingest(stream, expected_sha256)

    def ingest_bytes(self, data: bytes, expected_sha256: Optional[str] = None) -> BlobRecord:
        with io.BytesIO(data) as stream:
            return self._ingest(stream, expected_sha256)

    def _ingest(self, stream: BinaryIO, expected: Optional[str]) -> BlobRecord:
        if expected is not None:
            validate_sha256(expected)
        digest, size = _hash_stream(stream)
        if expected is not None and digest != expected:
            raise BlobIntegrityError(f"expected {expected}, received {digest}")
        path = self.directory / digest
        if path.exists():
            return self._reuse_blob(digest, size)

        stream.seek(0)
        temp = tempfile.NamedTemporaryFile(dir=self.directory, delete=False)
        staged = Path(temp.name)
        try:
            with temp:
                if _hash_stream(stream, temp) != (digest, size):
                    raise BlobIntegrityError("source changed during ingestion")
            staged.chmod(0o444)
            try:
                # Windows rename and POSIX link both fail if another writer won.
                if os.name == "nt":
                    os.rename(staged, path)
                else:
                    os.link(staged, path)
            except FileExistsError:
                return self._reuse_blob(digest, size)
            return BlobRecord(digest, size, path, existed=False)
        finally:
            if os.name == "nt" and staged.exists():
                staged.chmod(0o600)
            staged.unlink(missing_ok=True)

    def _reuse_blob(self, digest: str, size: int) -> BlobRecord:
        path = self.resolve(digest, verify=False)
        self._verify_content(path, digest)
        if path.stat().st_mode & _WRITE_BITS:
            path.chmod(0o444)
        return BlobRecord(digest, size, path, existed=True)

    @staticmethod
    def _verify_content(path: Path, sha256: str) -> None:
        with path.open("rb") as stream:
            actual, _ = _hash_stream(stream)
        if actual != sha256:
            raise BlobIntegrityError(f"expected {sha256}, stored {actual}")

    def resolve(self, sha256: str, verify: bool = True) -> Path:
        path = self.directory / validate_sha256(sha256)
        if path.is_symlink():
            raise BlobIntegrityError(f"unexpected symbolic link at {path}")
        if not path.is_file():
            raise BlobNotFoundError(path)
        if verify:
            if path.stat().st_mode & _WRITE_BITS:
                raise BlobIntegrityError("Blob file is writable; expected read-only")
            self._verify_content(path, sha256)
        return path

    def exists(self, sha256: str) -> bool:
        path = self.directory / validate_sha256(sha256)
        return path.is_file() and not path.is_symlink()

    def list_blobs(self) -> list[BlobRecord]:
        records = []
        for path in sorted(self.directory.iterdir()):
            if _DIGEST.fullmatch(path.name):
                self.resolve(path.name)
                records.append(BlobRecord(path.name, path.stat().st_size, path, existed=True))
        return records


_Pointer = tuple[str, ...]


def _public_schema(value: Any, refs: set[tuple[_Pointer, _Pointer]],
                   path: _Pointer = (), resource: _Pointer = (), *, fixed_dialect: bool = False) -> Any:
    if isinstance(value, dict):
        public = {}
        if isinstance(value.get("$id"), str) and value["$id"].split("#", 1)[0]:
            resource = path
        for key, item in value.items():
            if key == "$ref" and isinstance(item, str) and item.startswith("#/"):
                pointer = tuple(token.replace("~1", "/").replace("~0", "~")
                                for token in unquote(item[2:]).split("/"))
                refs.add((resource, resource + pointer))
            if key not in _PUBLIC_KEYWORDS and not key.startswith("$"):
                continue
            if key in _SUBSCHEMA_MAPS and isinstance(item, dict):
                public[key] = {name: _public_schema(schema, refs, (*path, key, name), resource, fixed_dialect=fixed_dialect)
                               for name, schema in item.items()}
            elif key == "$schema" and fixed_dialect:
                # Validator descent otherwise reselects the dialect at nested resources.
                public[key] = "https://json-schema.org/draft/2020-12/schema"
            elif key in _LITERAL_KEYWORDS:
                public[key] = item
            else:
                public[key] = _public_schema(item, refs, (*path, key), resource, fixed_dialect=fixed_dialect)
        return public
    if isinstance(value, (list, tuple)):
        return [_public_schema(item, refs, (*path, str(i)), resource, fixed_dialect=fixed_dialect) for i, item in enumerate(value)]
    return value


def _normalize_json_schema(value: dict, *, fixed_dialect: bool = False) -> dict:
    pending: set[tuple[_Pointer, _Pointer]] = set()
    public = _public_schema(value, pending, fixed_dialect=fixed_dialect)
    targets = {}
    while pending:
        resource, path = pending.pop()
        if path in targets:
            continue
        target = value
        for key in path:
            if isinstance(target, list) and re.fullmatch(r"0|[1-9][0-9]*", key) and int(key) < len(target):
                target = target[int(key)]
            elif isinstance(target, dict) and key in target:
                target = target[key]
            else:
                raise ValueError("unresolved local schema reference")
        if not isinstance(target, (dict, bool)):
            raise ValueError("local schema reference must target a schema")
        targets[path] = _public_schema(target, pending, path, resource, fixed_dialect=fixed_dialect)

    # Restore just the referenced paths, including array positions. Parents go first
    # so a reference into a custom namespace inside another target survives as well.
    for path in sorted(targets, key=len):
        original, dest = value, public
        for depth, key in enumerate(path, 1):
            if isinstance(original, list):
                key = int(key)
                if len(dest) <= key:
                    dest.extend([None] * (key + 1 - len(dest)))
            original = original[key]
            if (isinstance(dest, list) and dest[key] is None) or (isinstance(dest, dict) and key not in dest):
                dest[key] = targets[path] if depth == len(path) else ([] if isinstance(original, list) else {})
            dest = dest[key]
    return public


def canonical_contract_hash(context_policy: dict, tool_contracts: list[dict], output_schema: dict) -> str:
    if not isinstance(context_policy, dict) or not (
        isinstance(context_policy.get("id"), str)
        and type(context_policy.get("template_version")) is int
        and isinstance(context_policy.get("params"), dict)
    ):
        raise ValueError("context_policy requires id, integer template_version and params")
    if not isinstance(output_schema, dict) or not isinstance(tool_contracts, list):
        raise ValueError("expected an output schema object and a list of tool contracts")

    public_tools = []
    names = set()
    for tool in tool_contracts:
        if not isinstance(tool, dict) or not (
            isinstance(tool.get("name"), str)
            and isinstance(tool.get("description"), str)
            and isinstance(tool.get("parameters_schema"), dict)
        ):
            raise ValueError("tool requires name, description and parameters_schema")
        if tool["name"] in names:
            raise ValueError(f"duplicate tool name: {tool['name']}")
        names.add(tool["name"])
        public_tools.append({
            "name": tool["name"],
            "description": tool["description"],
            "parameters_schema": _normalize_json_schema(tool["parameters_schema"]),
        })

    contract = {
        "context_policy": context_policy,
        "tool_contracts": sorted(public_tools, key=lambda tool: tool["name"]),
        "output_schema": _normalize_json_schema(output_schema),
    }
    payload = json.dumps(contract, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()
