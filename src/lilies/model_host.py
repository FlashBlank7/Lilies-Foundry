from __future__ import annotations

import hashlib
import ntpath
import shutil
import ipaddress
import math
import re
import json
import os
import sqlite3
import struct
import tempfile
import unicodedata
from collections import Counter
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path, PureWindowsPath
from typing import Annotated, Any, Callable, Literal, Optional, Union
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator, model_validator

from .cas import BlobStore, _normalize_json_schema, canonical_contract_hash, validate_sha256
from .db import Database, _decode, _json, _now
from .environment import canonical, reject_secret


class ContractHashMismatchError(ValueError):
    pass


class ModelUnavailableError(RuntimeError):
    pass


class ModelOutputError(ValueError):
    """Only malformed assistant output is eligible for row-level quarantine."""


class _Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, hide_input_in_errors=True, allow_inf_nan=False)


class ContractHealth(_Strict):
    status: Literal["green", "amber", "red", "unpinned"]
    actual_hash: str
    expected_hash: Optional[str]
    matched: Optional[bool]
    message: str


def evaluate_contract_health(context_policy: dict, tool_contracts: list, output_schema: dict,
                             expected_contract_hash: Optional[str], *, enforce: bool = False) -> ContractHealth:
    actual = canonical_contract_hash(context_policy, tool_contracts, output_schema)
    matched = None if expected_contract_hash is None else actual == validate_sha256(expected_contract_hash)
    if matched is None:
        status, message = "red" if enforce else "unpinned", "No expected contract hash is bound"
    elif matched:
        status, message = "green", "Contract hash matches"
    else:
        status = "red" if enforce else "amber"
        message = f"Contract hash drift: expected {expected_contract_hash}, actual {actual}"
    return ContractHealth(status=status, actual_hash=actual, expected_hash=expected_contract_hash,
                          matched=matched, message=message)


def _endpoint(value: str) -> str:
    if not value.isascii() or any(ord(c) <= 32 or ord(c) == 127 or c in "\\?#" for c in value):
        raise ValueError("invalid model endpoint")
    parts = urlsplit(value)
    if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username is not None
            or parts.path not in ("", "/", "/v1", "/v1/")):
        raise ValueError("expected an HTTP(S) model endpoint origin")
    port = parts.port  # Also validates the supplied port.
    origin = parts.scheme + "://" + parts.netloc.lower()
    allowed = {s.strip().lower().rstrip("/") for s in os.getenv("LILIES_MODEL_ALLOWED_ENDPOINTS", "").split(",")}
    try:
        local = ipaddress.ip_address(parts.hostname).is_loopback
    except ValueError:
        local = parts.hostname == "localhost"
    if port == 0 or (not local and origin not in allowed):
        raise ValueError("model endpoint is outside the allowed origins")
    return origin


Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]
Digest = Annotated[str, Field(min_length=64, max_length=64, pattern="^[0-9a-f]{64}$")]


class ModelRegistration(_Strict):
    model_id: Name
    provider_kind: Literal["openai_compatible", "vllm", "llama_cpp", "mock", "local_safetensors"]
    endpoint_url: Optional[str] = None
    served_model_name: str = Field(min_length=1)
    auth_secret_ref: Optional[Annotated[str, Field(pattern=r"^env:[A-Za-z_][A-Za-z0-9_]*$")]] = None
    base_blob_sha256: Optional[Digest] = None

    @field_validator("endpoint_url")
    @classmethod
    def allowed_origin(cls, value):
        return _endpoint(value) if value is not None else None

    @model_validator(mode="after")
    def require_endpoint(self):
        if self.provider_kind == "local_safetensors":
            if not self.base_blob_sha256 or self.endpoint_url or self.auth_secret_ref:
                raise ValueError("local model requires a base blob and no endpoint credentials")
        elif self.provider_kind != "mock" and not self.endpoint_url:
            raise ValueError("model endpoint is required")
        return self


class MockModelRegistration(ModelRegistration):
    provider_kind: Literal["mock"]
    mock_responses: dict[str, JsonValue]


def _read_registration(row, cls):
    fields = _decode(row)
    fields.pop("created_at")
    if cls is ModelRegistration:
        if fields.get("mock_responses") is None:
            fields.pop("mock_responses", None)
        else:
            cls = MockModelRegistration
    return cls.model_validate(fields)


PROJECTION_BASE_NAME = "lilies-hash-projection"


def _base_model_paths(model):
    served = model.served_model_name
    if model.provider_kind == "local_safetensors":
        return served, PROJECTION_BASE_NAME
    if model.provider_kind == "vllm" and os.getenv("LILIES_VLLM_ADAPTER_DIR"):
        return served, os.getenv("LILIES_VLLM_BASE_MODEL_PATH", served)
    return served, served


def _adapter_base_name(config, default):
    if "base_model_name_or_path" not in config:
        return default
    name = config["base_model_name_or_path"]
    if not isinstance(name, str) or not name.strip():
        raise ValueError("base_model_name_or_path must be a nonblank string")
    return name


def _environment_base(slot):
    endpoint = os.getenv("LILIES_MODEL_ENDPOINT")
    if slot == "base" and endpoint:
        return ModelRegistration(model_id=slot, provider_kind=os.getenv("LILIES_MODEL_BACKEND", "vllm"),
                                 endpoint_url=endpoint, served_model_name=os.getenv("LILIES_SERVED_MODEL_NAME", "base"))


def _absolute_adapter_path(path):
    if not isinstance(path, str):
        return None
    windows = PureWindowsPath(path)
    if windows.is_absolute():
        if not windows.name or {".", ".."}.intersection(re.split(r"[\\/]", path)):
            return None
        return ntpath.normcase(ntpath.normpath(path))
    if path.startswith("/"):
        return None if {"", ".", ".."}.intersection(path[1:].split("/")) else path


class AdapterRegistration(_Strict):
    adapter_id: Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")]
    slot_name: Name
    base_model_id: Name
    blob_sha256: Digest
    expected_contract_hash: Digest
    adapter_metadata: Optional[dict[str, JsonValue]] = None

    @field_validator("adapter_metadata")
    @classmethod
    def validate_adapter_metadata(cls, metadata):
        if metadata is None:
            return None
        if "gguf_sha256" in metadata:
            validate_sha256(metadata["gguf_sha256"])
        if "server_lora_path" in metadata and not _absolute_adapter_path(metadata["server_lora_path"]):
            raise ValueError("server_lora_path must be an absolute path")
        value = metadata.get("lora_id")
        if "lora_id" in metadata and (type(value) is not int or value < 0):
            raise ValueError("adapter_metadata.lora_id must be a non-negative integer")
        return metadata

    @field_validator("adapter_id")
    @classmethod
    def portable_adapter_id(cls, value):
        if PureWindowsPath(value).is_reserved() or value.endswith("."):
            raise ValueError("adapter_id must be a portable model name")
        return value


@dataclass(frozen=True)
class ModelBinding:
    model: ModelRegistration
    adapter: Optional[AdapterRegistration]
    blob_path: Optional[Path]

    @property
    def expected_hash(self) -> Optional[str]:
        return self.adapter.expected_contract_hash if self.adapter else None


class ModelRegistry:
    def __init__(self, db: Database, blob_store: BlobStore):
        self.db = db
        self.blob_store = blob_store

    def register_model(self, model: ModelRegistration):
        fixture = os.getenv("LILIES_MOCK_RESPONSES_FILE")
        if model.provider_kind == "mock" and not isinstance(model, MockModelRegistration) and fixture:
            model = MockModelRegistration(**model.model_dump(), mock_responses=_json_value(Path(fixture).read_bytes()))
        if model.base_blob_sha256:
            path = self.blob_store.resolve(model.base_blob_sha256, verify=True)
            if model.provider_kind == "local_safetensors":
                load_projection_base(path)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.insert_model(conn, model)
        return model

    @staticmethod
    def insert_model(conn, model):
        if model.provider_kind == "local_safetensors":
            ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='registered_models'").fetchone()[0]
            if "'local_safetensors'" not in ddl:
                # Preserve the legacy table and its children together under the same writer lock.
                conn.execute("ALTER TABLE registered_adapters RENAME TO adapters_before_local")
                adapter_ddl = conn.execute("SELECT sql FROM sqlite_master WHERE name='adapters_before_local'").fetchone()[0]
                conn.execute("ALTER TABLE registered_models RENAME TO models_before_local")
                conn.execute(ddl.replace("'llama_cpp','mock'", "'llama_cpp','mock','local_safetensors'"))
                conn.execute("INSERT INTO registered_models SELECT * FROM models_before_local")
                conn.execute(adapter_ddl.replace('"adapters_before_local"', 'registered_adapters', 1))
                conn.execute("INSERT INTO registered_adapters SELECT * FROM adapters_before_local")
                conn.execute("DROP TABLE adapters_before_local")
                conn.execute("DROP TABLE models_before_local")
        if conn.execute("SELECT 1 FROM registered_adapters WHERE slot_name=?", (model.model_id,)).fetchone():
            raise ValueError("model identifier conflicts with an adapter slot")
        responses = _json(model.mock_responses) if isinstance(model, MockModelRegistration) else None
        try:
            conn.execute("INSERT INTO registered_models(model_id,provider_kind,endpoint_url,served_model_name,"
                         "auth_secret_ref,base_blob_sha256,created_at,mock_responses_json) VALUES "
                         "(:model_id,:provider_kind,:endpoint_url,:served_model_name,:auth_secret_ref,"
                         ":base_blob_sha256,:created_at,:responses)",
                         dict(model.model_dump(), created_at=_now(), responses=responses))
        except sqlite3.IntegrityError:
            raise ValueError("model already registered") from None

    def bind_adapter(self, adapter: AdapterRegistration):
        path = self.blob_store.resolve(adapter.blob_sha256, verify=True)
        with self.db.connect(read_only=True) as conn:
            base = conn.execute("SELECT provider_kind,base_blob_sha256 FROM registered_models WHERE model_id=?",
                                (adapter.base_model_id,)).fetchone()
        if base and base["provider_kind"] == "local_safetensors":
            digest = base["base_blob_sha256"]
            _projection_weights(self.blob_store.resolve(digest), digest, adapter, path)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.insert_adapter(conn, adapter)
            publish_gguf(self.blob_store, adapter, base["provider_kind"])
        return adapter

    @staticmethod
    def insert_adapter(conn, adapter):
        if conn.execute("SELECT 1 FROM registered_models WHERE model_id=?", (adapter.slot_name,)).fetchone():
            raise ValueError("adapter slot conflicts with a model identifier")
        base = conn.execute("SELECT served_model_name FROM registered_models WHERE model_id=?",
                            (adapter.base_model_id,)).fetchone()
        if base is None or base[0] == adapter.adapter_id:
            raise ValueError("adapter requires a registered base with a distinct served name")
        try:
            conn.execute("INSERT INTO registered_adapters VALUES (?,?,?,?,?,?,?)",
                         (adapter.adapter_id, adapter.slot_name, adapter.base_model_id, adapter.blob_sha256,
                          adapter.expected_contract_hash, _json(adapter.adapter_metadata), _now()))
        except sqlite3.IntegrityError:
            raise ValueError("unknown base model or duplicate adapter binding") from None

    def list_models(self) -> dict:
        with self.db.connect(read_only=True) as conn:
            return dict(models=[_decode(row) for row in conn.execute("SELECT * FROM registered_models ORDER BY model_id")],
                        adapters=[_decode(row) for row in conn.execute("SELECT * FROM registered_adapters ORDER BY adapter_id")])

    def resolve(self, slot: str) -> ModelBinding:
        with self.db.connect(read_only=True) as conn:
            row = conn.execute("SELECT * FROM registered_adapters WHERE slot_name=?", (slot,)).fetchone()
            adapter = None
            path = None
            if row:
                adapter = _read_registration(row, AdapterRegistration)
                path = self.blob_store.resolve(adapter.blob_sha256, verify=True)
            row = conn.execute("SELECT * FROM registered_models WHERE model_id=?",
                               (adapter.base_model_id if adapter else slot,)).fetchone()
            if row is None:
                default = _environment_base(slot) if adapter is None else None
                if default:
                    return ModelBinding(default, None, None)
                raise ModelUnavailableError(f"unbound model_slot: {slot}")
            model = _read_registration(row, ModelRegistration)
        if model.base_blob_sha256:
            self.blob_store.resolve(model.base_blob_sha256, verify=True)
        return ModelBinding(model, adapter, path)


class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _json_value(content):
    def reject_constant(_):
        raise ValueError("non-finite JSON number")

    def unique(pairs):
        result = dict(pairs)
        if len(result) != len(pairs):
            raise ValueError("duplicate JSON member")
        return result

    value = json.loads(content, parse_constant=reject_constant, object_pairs_hook=unique)
    canonical(value)  # Reject overflow to infinity as well.
    return value


class _OfflineResolver(jsonschema.RefResolver):
    def resolve_remote(self, uri):
        raise ValueError("schema references must resolve locally")


def output_validator(schema):
    jsonschema.Draft202012Validator.check_schema(schema)
    public = _normalize_json_schema(schema, fixed_dialect=True)
    return jsonschema.Draft202012Validator(public, resolver=_OfflineResolver.from_schema(public))


def _prepare_vllm_layout(db: Database, root: Path, binding: ModelBinding) -> None:
    """Publish the local resolver's PEFT filenames without duplicating the CAS weights."""
    adapter = binding.adapter
    target = root / adapter.adapter_id
    metadata = (adapter.adapter_metadata or {}).get("adapter_config")
    if not isinstance(metadata, dict):
        raise ValueError("local vLLM adapter requires adapter_metadata.adapter_config")
    if metadata.get("peft_type") != "LORA":
        raise ValueError("local vLLM resolver requires peft_type LORA")
    served_name, base_path = _base_model_paths(binding.model)
    if _adapter_base_name(metadata, base_path) not in (base_path, served_name):
        raise ValueError("adapter configuration names a different base model path")
    config = {**metadata, "base_model_name_or_path": base_path}
    root.mkdir(parents=True, exist_ok=True)
    if not target.exists():
        with db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if not target.exists():
                # A retry can finish a staging directory left by a stopped worker.
                # Never chmod or remove a staged hard link to a read-only blob.
                staged = root / (".pending-" + adapter.adapter_id)
                staged.mkdir(exist_ok=True)
                weight = staged / "adapter_model.safetensors"
                if not weight.exists():
                    os.link(binding.blob_path, weight)
                if not weight.samefile(binding.blob_path):
                    raise ValueError("staged adapter has a different weight file")
                (staged / "adapter_config.json").write_text(canonical(config), encoding="utf-8")
                staged.rename(target)
    config_path = target / "adapter_config.json"
    if (target.is_symlink() or config_path.is_symlink()
            or not (target / "adapter_model.safetensors").samefile(binding.blob_path)):
        raise ValueError("published adapter differs from its registered binding")
    published = _json_value(config_path.read_bytes())
    if published == config:
        return
    # Upgrade a previously published served-name layout without replacing its CAS link.
    if published != {**config, "base_model_name_or_path": served_name}:
        raise ValueError("published adapter differs from its registered binding")
    with tempfile.NamedTemporaryFile(dir=target, delete=False) as temp:
        replacement = Path(temp.name)
    try:
        replacement.write_text(canonical(config), encoding="utf-8")
        replacement.chmod(config_path.stat().st_mode & 0o777)
        replacement.replace(config_path)
    finally:
        replacement.unlink(missing_ok=True)


def _legacy_projection_features(row, dimension):
    """Signed feature hashing over JSON paths, text n-grams and collection sizes."""
    values = [0.] * dimension

    def add(path, token, weight):
        digest = hashlib.sha256(canonical([path, token]).encode()).digest()
        index = int.from_bytes(digest[:8], "big") % dimension
        values[index] += weight if digest[8] & 1 else -weight

    def visit(value, path):
        if isinstance(value, dict):
            for key, child in sorted(value.items()):
                visit(child, (*path, key))
        elif isinstance(value, list):
            add(path, ["length", len(value)], 4)
            for index, child in enumerate(value):
                visit(child, (*path, index))
        else:
            add(path, value, 1)
            if isinstance(value, str):
                grams = {value[i:i+n] for n in (1, 2, 3) for i in range(len(value) - n + 1)}
                weight = 1 / math.sqrt(max(1, len(grams)))
                for gram in sorted(grams):
                    add(path, gram, weight)
    visit(row, ())
    # Relational features survive changes in document identifiers and wording.
    if isinstance(row, dict):
        queries = {k: v for k, v in row.items() if isinstance(v, str)}
        for key, entries in row.items():
            if not isinstance(entries, list):
                continue
            for index, entry in enumerate(entries):
                if not isinstance(entry, dict):
                    continue
                for field, passage in entry.items():
                    if not isinstance(passage, str):
                        continue
                    for query_key, query in queries.items():
                        for n in (2, 3):
                            overlap = sum(g in passage for g in
                                          {query[i:i+n] for i in range(len(query) - n + 1)})
                            add((key, index, field, query_key, n), min(overlap, 4), 1)
    add((), None, 1)
    return values


def _identifier_key(key):
    words = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key).casefold()
    return re.split("[-_]", words)[-1] in {"id", "guid", "uuid"}


def _projection_text(value):
    text = unicodedata.normalize("NFKC", value).casefold()
    # Mask serials in free text too, before measuring relative field lengths.
    serial = r"(?<![a-z0-9])(?=[a-z0-9_.-]*\d)[a-z0-9]+(?:[_.-][a-z0-9]+)*(?![a-z0-9])"
    return re.sub(serial, " ", text, flags=re.ASCII).strip()


def _text_grams(text, max_size=3):
    words = re.findall(r"[^\W_]+", text)
    return [Counter(word[i:i+n] for word in words for i in range(len(word) - n + 1))
            for n in range(1, max_size + 1)]


def _text_fields(obj):
    return {key: _projection_text(value) for key, value in sorted(obj.items())
            if isinstance(value, str) and not _identifier_key(key)}


def projection_features(row, dimension, version=2):
    """Encode text frequencies, collection structure and query-to-item similarity."""
    if version == 1:
        return _legacy_projection_features(row, dimension)
    if version not in (2, 3):
        raise ValueError("unknown projection feature version")
    rich = version == 3
    max_size = 4 if rich else 3
    vector = [0.] * dimension

    def add(path, token, weight):
        digest = hashlib.sha256(canonical([path, token]).encode()).digest()
        index = int.from_bytes(digest[:8], "big") % dimension
        vector[index] += weight if digest[8] & 1 else -weight

    def encode(path, groups, strength):
        for group in groups:
            norm = math.sqrt(sum(count * count for count in group.values())) or 1.
            for token, count in sorted(group.items()):
                add(path, token, strength * count / norm)

    def compare(path, queries, entries):
        similarities = {}
        best_matches = {}
        for index, item in enumerate(entries):
            if isinstance(item, dict):
                fields = _text_fields(item)
            elif rich and isinstance(item, str):
                fields = {None: _projection_text(item)}
            else:
                continue
            for field, text in fields.items():
                reference = _text_grams(text, max_size)
                for key, (grams, strength) in queries.items():
                    match = 0.
                    for n, (a, b) in enumerate(zip(grams, reference), 1):
                        dot = sum(count * b[token] for token, count in a.items())
                        norm = math.sqrt(sum(v*v for v in a.values()) * sum(v*v for v in b.values()))
                        cosine = dot / norm if norm else 0.
                        if norm:
                            weight = 2 * strength * cosine if rich else 2 * strength * dot / norm
                            add((*path, index, field, key), ["cos", n], weight)
                        if rich and n <= 2:
                            coverage = sum(count for token, count in a.items() if b[token]) / (sum(a.values()) or 1)
                            add((*path, index, field, key), ["coverage", n], 2 * strength * coverage)
                            similarities.setdefault((field, key, n), []).append((cosine, coverage))
                            match += cosine + coverage
                    if rich and match > best_matches.get((field, key), 0.):
                        best_matches[field, key] = match
        for (field, key, n), scores in similarities.items():
            strength = queries[key][1]
            for metric, values in zip(("cos", "coverage"), zip(*scores)):
                add((*path, field, key), ["max", metric, n], 2 * strength * max(values))
                add((*path, field, key), ["mean", metric, n], 2 * strength * sum(values) / len(values))
        # Couple query grams to the strongest matching item, independent of its slot.
        for (field, key), match in best_matches.items():
            grams, strength = queries[key]
            encode((*path, field, key, "match"), grams[:2], strength * match / 4)

    def visit(value, path, in_array=False):
        if isinstance(value, dict):
            fields = _text_fields(value)
            longest = max(map(len, fields.values()), default=0) or 1
            queries = {}
            for key, text in fields.items():
                strength = len(text) / longest
                grams = _text_grams(text, max_size)
                queries[key] = (grams, strength)
                weight = strength if in_array else 2 * strength
                if rich and in_array:
                    weight *= 0.5
                encode((*path, key), grams, weight)
                phrases = re.findall(r"[^,，。；;:：！？!?\n]+", text)
                if not in_array and len(phrases) > 1:
                    encode((*path, key, "end"), _text_grams(phrases[-1], max_size), weight)
            for key, child in sorted(value.items()):
                if isinstance(child, str) or _identifier_key(key):
                    continue
                visit(child, (*path, key), in_array)
                if isinstance(child, list):
                    compare((*path, key), queries, child)
        elif isinstance(value, list):
            add(path, ["empty", not value], 1.)
            if rich:
                add(path, ["count"], math.log1p(len(value)))
            for index, item in enumerate(value):
                visit(item, (*path, index), True)
        elif isinstance(value, str):
            encode(path, _text_grams(_projection_text(value), max_size), 1.)
        else:
            add(path, value, 1.)

    visit(row, ())
    add((), None, 1.)
    norm = math.sqrt(sum(v*v for v in vector)) or 1.
    return [v / norm for v in vector]


_PathPart = Union[str, Annotated[int, Field(ge=0)]]
_CopyPath = Annotated[list[_PathPart], Field(min_length=1)]


class _ProjectionClass(_Strict):
    value: JsonValue
    copies: list[Annotated[list[_CopyPath], Field(min_length=2, max_length=2)]]
    eligible: bool

    @model_validator(mode="after")
    def validate_destinations(self):
        if self.eligible and not isinstance(self.value, dict):
            raise ValueError("output classes must decode to objects")
        for target, _ in self.copies:
            node = self.value
            try:
                for part in target:
                    if not isinstance(node, (list, dict)):
                        raise ValueError("copy destination must be a JSON path")
                    node = node[part]
            except (TypeError, IndexError, KeyError):
                raise ValueError("invalid copy destination") from None
            if node is not None:
                raise ValueError("expected a copy placeholder")
        return self


class _ProjectionSpec(_Strict):
    classes: Annotated[list[_ProjectionClass], Field(min_length=1)]
    feature_version: Annotated[int, Field(ge=1, le=3)] = 1
    activation: Literal["tanh", "gelu"] = "tanh"


def load_projection_base(path):
    import torch
    from safetensors import safe_open
    from safetensors.torch import load_file

    weights = load_file(str(path), device="cpu")
    with safe_open(str(path), framework="pt", device="cpu") as stream:
        spec = _json_value((stream.metadata() or {}).get("projection_v1", "null"))
    spec = _ProjectionSpec.model_validate(spec).model_dump()
    if not any(item["eligible"] for item in spec["classes"]):
        raise ValueError("invalid projection decoder metadata")
    if set(weights) != {"q_proj.weight", "v_proj.weight", "head.weight"}:
        raise ValueError("invalid base tensor inventory")
    head = weights["head.weight"]
    if head.ndim != 2 or head.shape[0] != len(spec["classes"]):
        raise ValueError("base classifier shape differs from decoder")
    dim = head.shape[1]
    if dim < 2 or any(weights[k + ".weight"].shape != (dim, dim) for k in ("q_proj", "v_proj")):
        raise ValueError("invalid base projection dimensions")
    if any(w.dtype != torch.float32 or not w.isfinite().all() for w in weights.values()):
        raise ValueError("expected finite float32 base weights")
    return weights, spec


def projection_logits(x, base, adapter, scale, *, activation="tanh"):
    from torch.nn.functional import gelu, linear, normalize
    x = normalize(x, dim=-1)
    for layer in ("q_proj", "v_proj"):
        hidden = linear(x, base[layer + ".weight"])
        if adapter:
            prefix = "base_model.model." + layer
            hidden = hidden + scale * linear(linear(x, adapter[prefix + ".lora_A.weight"]),
                                              adapter[prefix + ".lora_B.weight"])
        x = hidden
        if layer == "q_proj":
            x = gelu(x) if activation == "gelu" else x.tanh()
    return linear(x, base["head.weight"])


def decode_projection(spec, logits, row):
    # A class describes an output shape with optional copies from this input.
    for index in logits.argsort(descending=True).tolist():
        item = spec["classes"][index]
        if not item["eligible"]:
            continue
        result = json.loads(canonical(item["value"]))
        try:
            for output_path, input_path in item["copies"]:
                src = row
                for part in input_path:
                    src = src[part]
                dst = result
                for part in output_path[:-1]:
                    dst = dst[part]
                dst[output_path[-1]] = src
        except (KeyError, IndexError, TypeError):
            continue
        return result
    raise ModelOutputError("no applicable output class")


def load_adapter_weights(path, config, dimension=None):
    from safetensors.torch import load_file
    if not isinstance(config, dict) or config.get("peft_type") != "LORA":
        raise ValueError("expected a LoRA configuration")
    if any(config.get(key) not in (None, {}) for key in ("rank_pattern", "alpha_pattern")):
        raise ValueError("uniform LoRA requires empty rank_pattern and alpha_pattern")
    rank, alpha = config.get("r"), config.get("lora_alpha")
    if type(rank) is not int or rank < 1 or type(alpha) not in (int, float) or not math.isfinite(alpha) or alpha <= 0:
        raise ValueError("invalid LoRA rank or alpha")
    modules = config.get("target_modules")
    if not isinstance(modules, (list, str)) or not modules:
        raise ValueError("invalid LoRA target modules")
    if isinstance(modules, list) and any(not isinstance(m, str) or not m for m in modules):
        raise ValueError("invalid LoRA target modules")
    try:
        pattern = re.compile(modules) if isinstance(modules, str) and modules != "all-linear" else None
    except re.error as exc:
        raise ValueError("invalid LoRA target module regex") from exc
    weights = load_file(str(path), device="cpu")
    pairs = {}
    matched_modules = set()
    for key, tensor in weights.items():
        match = re.fullmatch(r"(.+)\.lora_([AB])\.weight", key)
        if not match or tensor.ndim != 2:
            raise ValueError("unexpected LoRA tensor")
        parts = match[1].split(".")
        if isinstance(modules, list):
            targets = [t for t in modules if match[1] == t or match[1].endswith("." + t)]
            if not targets:
                raise ValueError("unexpected LoRA tensor")
            matched_modules.update(targets)
        if pattern and not any(pattern.fullmatch(".".join(parts[i:])) for i in range(len(parts))):
            raise ValueError("unexpected LoRA tensor")
        side = match[2]
        if tensor.shape[0 if side == "A" else 1] != rank or not tensor.is_floating_point() or not tensor.isfinite().all():
            raise ValueError("invalid LoRA tensor or rank")
        pairs.setdefault(match[1], set()).add(side)
    if (not pairs or any(sides != {"A", "B"} for sides in pairs.values())
            or isinstance(modules, list) and matched_modules != set(modules)):
        raise ValueError("incomplete LoRA tensor pairs")
    if dimension is not None:
        expected = {"base_model.model." + layer + ".lora_" + side + ".weight":
                    (rank, dimension) if side == "A" else (dimension, rank)
                    for layer in ("q_proj", "v_proj") for side in ("A", "B")}
        if set(weights) != set(expected) or any(weights[k].shape != shape or weights[k].element_size() != 4
                                                for k, shape in expected.items()):
            raise ValueError("adapter and base dimensions differ")
    return weights


def _projection_weights(base_path, base_digest, adapter, adapter_path):
    base, spec = load_projection_base(base_path)
    if not adapter:
        return base, spec, None, 0
    config = (adapter.adapter_metadata or {}).get("adapter_config", {})
    if not isinstance(config, dict) or config.get("base_blob_sha256") != base_digest:
        raise ValueError("adapter was trained against a different base")
    weights = load_adapter_weights(adapter_path, config, base["head.weight"].shape[1])
    return base, spec, weights, config["lora_alpha"] / config["r"]


def verify_gguf(path: Path) -> None:
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size

        def read(n):
            if n > size - stream.tell():
                raise ValueError("truncated GGUF adapter")
            data = stream.read(n)
            if len(data) != n:
                raise ValueError("truncated GGUF adapter")
            return data

        def unpack(fmt):
            return struct.unpack("<" + fmt, read(struct.calcsize("<" + fmt)))

        def string():
            return read(unpack("Q")[0]).decode("utf-8")

        scalars = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f",
                   7: "B", 10: "Q", 11: "q", 12: "d"}

        def value(kind):
            if kind == 8:
                return string()
            if kind in scalars:
                scalar, = unpack(scalars[kind])
                if kind == 7 and scalar > 1:
                    raise ValueError("invalid GGUF boolean")
                return scalar
            if kind == 9:
                element, count = unpack("IQ")
                if element in (7, 8):
                    for _ in range(count):
                        value(element)
                    return
                if element in scalars:
                    length = count * struct.calcsize("<" + scalars[element])
                    if length > size - stream.tell():
                        raise ValueError("truncated GGUF array")
                    stream.seek(length, os.SEEK_CUR)
                    return
            raise ValueError("invalid GGUF metadata type")

        magic, version, tensors, fields = unpack("4sIQQ")
        if magic != b"GGUF" or version != 3 or not tensors or not fields:
            raise ValueError("expected a GGUF v3 adapter")
        metadata = {}
        for _ in range(fields):
            key, kind = string(), unpack("I")[0]
            if len(key) > 65535 or not re.fullmatch(r"[a-z0-9_]+(?:\.[a-z0-9_]+)*", key) or key in metadata:
                raise ValueError("invalid GGUF metadata key")
            metadata[key] = kind, value(kind)
        arch_type, arch = metadata.get("general.architecture", (None, None))
        alpha_type, alpha = metadata.get("adapter.lora.alpha", (None, None))
        align_type, alignment = metadata.get("general.alignment", (4, 32))
        if (metadata.get("general.type") != (8, "adapter") or metadata.get("adapter.type") != (8, "lora")
                or arch_type != 8 or not arch.strip() or alpha_type != 6 or not math.isfinite(alpha) or alpha <= 0
                or align_type != 4 or not alignment or alignment & (alignment - 1)):
            raise ValueError("invalid GGUF LoRA metadata")
        pairs = {}
        expected_offset = 0
        for _ in range(tensors):
            name = string()
            prefix, _, side = name.rpartition(".lora_")
            if not re.fullmatch(r"[!-~]{1,63}", name) or not prefix or side not in ("a", "b") or unpack("I") != (2,):
                raise ValueError("invalid GGUF LoRA tensor")
            width, height, dtype, offset = unpack("QQIQ")
            pair = pairs.setdefault(prefix, {})
            if not width or not height or dtype not in (0, 1, 30) or offset != expected_offset or side in pair:
                raise ValueError("invalid GGUF tensor layout")
            pair[side] = height if side == "a" else width
            raw_end = offset + width * height * (4 if dtype == 0 else 2)
            expected_offset = (raw_end + alignment - 1) & -alignment
        data_start = (stream.tell() + alignment - 1) & -alignment
        if data_start + raw_end > size:
            raise ValueError("truncated GGUF tensors")
        if any(pair.keys() != {"a", "b"} for pair in pairs.values()):
            raise ValueError("incomplete GGUF LoRA pair")
        if any(pair["a"] != pair["b"] for pair in pairs.values()):
            raise ValueError("GGUF LoRA pair ranks differ")


def publish_gguf(store, adapter, backend):
    digest = (adapter.adapter_metadata or {}).get("gguf_sha256")
    if digest is None and backend != "llama_cpp":
        return
    if not digest:
        raise ValueError("llama_cpp requires gguf_sha256")
    target = store.directory.parent / "llamacpp" / (digest + ".gguf")
    def check_layout():
        for path in (store.directory.parent.parent, store.directory.parent, store.directory, target.parent, target):
            if path.is_symlink() or path.resolve() != path.parent.resolve() / path.name:
                raise ValueError("linked adapter layout")

    check_layout()
    source = store.resolve(digest)
    verify_gguf(source)
    target.parent.mkdir(exist_ok=True)
    try:
        os.link(source, target)
    except FileExistsError:
        pass
    if target.is_symlink() or target.stat().st_mode & 0o222 or not target.samefile(source):
        raise ValueError("published GGUF must be a read-only hard link to its CAS blob")
    check_layout()


def _model_headers(model):
    headers = {"Content-Type": "application/json"}
    if model.auth_secret_ref:
        secret = os.environ.get(model.auth_secret_ref[4:])
        if not secret or not secret.isascii() or not secret.isprintable():
            raise ModelUnavailableError("model credential is unavailable or invalid")
        headers["Authorization"] = "Bearer " + secret
    return headers


def _model_get(opener, model, route, timeout):
    request = Request(_endpoint(model.endpoint_url) + route, headers=_model_headers(model))
    try:
        with opener.open(request, timeout=timeout) as response:
            raw = response.read((1 << 20) + 1)
        if len(raw) <= 1 << 20:
            return _json_value(raw)
    except (OSError, ValueError, HTTPException):
        pass
    raise ModelUnavailableError("model endpoint failed at " + route)


def _llama_adapter_id(opener, binding, timeout):
    metadata = binding.adapter.adapter_metadata or {}
    filename = validate_sha256(metadata.get("gguf_sha256")) + ".gguf"
    published = binding.blob_path.parents[1] / "llamacpp" / filename
    paths = [metadata["server_lora_path"]] if "server_lora_path" in metadata else ["/models/loras/" + filename, str(published.resolve())]
    paths = {_absolute_adapter_path(path) for path in paths}
    entries = _model_get(opener, binding.model, "/lora-adapters", timeout)
    matches = [item.get("id") for item in entries if isinstance(item, dict)
               and _absolute_adapter_path(item.get("path")) in paths] if isinstance(entries, list) else []
    if len(matches) != 1 or type(matches[0]) is not int or matches[0] < 0:
        raise ModelUnavailableError("expected one matching adapter with a valid id at /lora-adapters")
    if sum(isinstance(item, dict) and item.get("id") == matches[0] for item in entries) != 1:
        raise ModelUnavailableError("ambiguous adapter id at /lora-adapters")
    return matches[0]


def probe_model_environment(home_dir, timeout_s=2.0, *, packages_dir=None):
    """Inspect deployed slots using read-only storage and small HTTP inventories."""
    from contextlib import closing
    from .manifest import NodeType, load_package

    home = Path(home_dir)
    store = BlobStore(home, create=False)
    db = home / "lilies.db"
    models, adapters, registered_paths, slots = {}, {}, set(), {}
    packages = {}
    if db.is_file():
        # An immutable snapshot avoids creating WAL sidecars on an idle database.
        wal = Path(str(db) + "-wal")
        if wal.exists() and not Path(str(db) + "-shm").exists():
            raise ModelUnavailableError("live registry has no readable WAL index")
        uri = db.resolve().as_uri() + ("?mode=ro" if wal.exists() else "?mode=ro&immutable=1")
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            conn.row_factory = sqlite3.Row
            tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "registered_packages" in tables:
                for (rowid,) in conn.execute("SELECT rowid FROM registered_packages"):
                    try:
                        path, = conn.execute("SELECT package_dir FROM registered_packages WHERE rowid=?", (rowid,)).fetchone()
                        registered_paths.add(Path(path).resolve())
                    except Exception as exc:
                        packages[f"<corrupt_package_row:{rowid}>"] = dict(error=str(exc), runnable=False, runnable_in_lite=False)
            for table, key, cls, registrations in (
                    ("registered_models", "model_id", ModelRegistration, models),
                    ("registered_adapters", "slot_name", AdapterRegistration, adapters)):
                if table not in tables:
                    continue
                base_id = f"CASE WHEN typeof({key})='text' AND {key}='base' THEN {key} END"
                for rowid, base_name in conn.execute(f"SELECT rowid, {base_id} FROM {table}"):
                    name = base_name or f"{table}[{rowid}]"
                    try:
                        row = conn.execute(f"SELECT * FROM {table} WHERE rowid=?", (rowid,)).fetchone()
                        raw_id = row[key]
                        if isinstance(raw_id, str) and raw_id:
                            name = raw_id
                        registrations[name] = _read_registration(row, cls)
                    except Exception as exc:
                        slots[name] = dict(ready=False, error=str(exc))

    opener = build_opener(ProxyHandler({}), NoRedirectHandler())

    def probe(model, adapter=None):
        metadata = (adapter.adapter_metadata or {}) if adapter else {}
        digest = adapter.blob_sha256 if adapter else model.base_blob_sha256
        slot = dict(backend=model.provider_kind, ready=False, expected_contract_hash=adapter.expected_contract_hash
                    if adapter else None, blob_sha256=digest, gguf_sha256=metadata.get("gguf_sha256"),
                    primary_valid=False, gguf_valid=False)
        try:
            base = store.resolve(model.base_blob_sha256) if model.base_blob_sha256 else None
            primary = store.resolve(adapter.blob_sha256) if adapter else base
            slot["primary_valid"] = primary is not None
            if "gguf_sha256" in metadata:
                verify_gguf(store.resolve(metadata["gguf_sha256"]))
                slot["gguf_valid"] = True
            if model.provider_kind in ("vllm", "openai_compatible"):
                inventory = _model_get(opener, model, "/v1/models", timeout_s)
                name = adapter.adapter_id if adapter else model.served_model_name
                slot["ready"] = any(isinstance(item, dict) and item.get("id") == name for item in inventory["data"])
            elif model.provider_kind == "llama_cpp" and (not adapter or slot["gguf_valid"]):
                health = _model_get(opener, model, "/health", timeout_s)
                if adapter:
                    slot["server_id"] = _llama_adapter_id(opener, ModelBinding(model, adapter, primary), timeout_s)
                slot["ready"] = health.get("status") == "ok"
            elif model.provider_kind == "local_safetensors":
                _projection_weights(base, model.base_blob_sha256, adapter, primary)
                slot["ready"] = True
            elif model.provider_kind == "mock":
                slot["ready"] = isinstance(model, MockModelRegistration) and bool(model.mock_responses)
        except Exception as exc:
            slot["error"] = str(exc)
        return slot

    slots.update((model_id, probe(model)) for model_id, model in models.items())
    for name, adapter in adapters.items():
        try:
            slots[name] = probe(models[adapter.base_model_id], adapter)
        except Exception as exc:
            slots[name] = dict(ready=False, error=str(exc))
    if "base" not in slots:
        try:
            model = _environment_base("base")
            if model:
                slots["base"] = probe(model)
        except ValueError as exc:
            slots["base"] = dict(ready=False, error=str(exc))
    if packages_dir is None:
        packages_dir = os.getenv("LILIES_PACKAGES_DIR")
    catalog = Path(packages_dir) if packages_dir is not None else home / "packages"
    deployed = set()
    try:
        catalog = catalog.resolve()
        entries = registered_paths.union(catalog.glob("*.lilies"))
    except Exception as exc:
        packages[str(catalog)] = dict(error=str(exc), runnable=False, runnable_in_lite=False)
        entries = set()
    for entry in entries:
        try:
            path = entry.resolve(strict=True)
            if (path != catalog and path.is_relative_to(catalog) and path.is_dir()
                    and (path / "manifest.json").resolve().is_relative_to(catalog)):
                deployed.add(path)
        except Exception as exc:
            packages[str(entry)] = dict(error=str(exc), runnable=False, runnable_in_lite=False)
    seen_valid_package_ids = set()
    for path in sorted(deployed):
        try:
            manifest = load_package(path).manifest
            if manifest.package_id in seen_valid_package_ids:
                packages[manifest.package_id] = dict(error="ambiguous deployed package id", runnable=False, runnable_in_lite=False)
                continue
            seen_valid_package_ids.add(manifest.package_id)
            for node in manifest.nodes:
                reference = node.config.get("prompt_template") or node.config.get("script")
                if reference:
                    asset = path / reference
                    if asset.is_symlink() or not asset.is_file() or not asset.resolve(strict=True).is_relative_to(path):
                        raise ValueError(f"expected a regular package file for node {node.id!r} at {asset}")
        except Exception as exc:
            packages[str(path)] = dict(error=str(exc), runnable=False, runnable_in_lite=False)
            continue
        pins = {entry.slot: entry.sha256 for entry in manifest.model_slots}
        needed = set()
        blocked = set()
        for name, digest in pins.items():
            try:
                store.resolve(digest)
            except Exception:
                blocked.add(name)
        for node in manifest.nodes:
            if node.type != NodeType.llm_step:
                continue
            cfg = node.typed_config()
            name = cfg.model_slot
            needed.add(name)
            slot = slots.get(name, {})
            if (not slot.get("ready") or name in pins and pins[name] != slot["blob_sha256"]
                    or cfg.enforce_contract_hash and canonical_contract_hash(cfg.context_policy, [], cfg.output_schema)
                    != slot.get("expected_contract_hash")):
                blocked.add(name)
        packages[manifest.package_id] = dict(runnable=not blocked, runnable_in_lite=not (needed or blocked),
                                             required_slots=sorted(needed | pins.keys()), blocked_slots=sorted(blocked))
    tiers = {slot["backend"] for slot in slots.values() if slot["ready"]}
    if "openai_compatible" in tiers:
        tiers.add("vllm")
    gpu = os.getenv("CUDA_VISIBLE_DEVICES")
    return dict(cpu_logical_cores=os.cpu_count(), gpu_hint=(gpu not in ("", "-1") if gpu is not None
                else shutil.which("nvidia-smi") is not None), slots=slots, packages=packages,
                recommended_tier=next((tier for tier in ("vllm", "llama_cpp") if tier in tiers), "lite_only"))


class LiliesModelHost:
    def __init__(self, registry: ModelRegistry, mock_responses: Optional[Union[dict, Callable]] = None):
        self.registry = registry
        self.mock_responses = mock_responses
        self.opener = build_opener(ProxyHandler({}), NoRedirectHandler())

    def complete_json(self, binding: Union[str, ModelBinding], system: str, user: str, output_schema: dict, *,
                      context_policy: Optional[dict] = None, tool_contracts: Optional[list[dict]] = None,
                      enforce_contract_hash: bool = False) -> dict:
        if isinstance(binding, str):
            binding = self.registry.resolve(binding)
        if context_policy is not None:
            health = evaluate_contract_health(context_policy, tool_contracts or [], output_schema,
                                              binding.expected_hash, enforce=enforce_contract_hash)
            if enforce_contract_hash and health.matched is not True:
                raise ContractHashMismatchError(health.message)
        elif enforce_contract_hash:
            raise ContractHashMismatchError("explicit context_policy required")
        model = binding.model
        secret = None
        if model.provider_kind == "local_safetensors":
            import torch
            base_path = self.registry.blob_store.resolve(model.base_blob_sha256)
            base, spec, weights, scale = _projection_weights(base_path, model.base_blob_sha256, binding.adapter, binding.blob_path)
            dimension = base["head.weight"].shape[1]
            payload = _json_value(user)
            row = payload["row"] if "row" in payload else payload["inputs"]
            with torch.inference_mode():
                features = torch.tensor([projection_features(row, dimension, spec["feature_version"])])
                logits = projection_logits(features, base, weights, scale, activation=spec["activation"])
                content = decode_projection(spec, logits[0], row)
        elif model.provider_kind == "mock":
            responses = self.mock_responses
            if responses is None and isinstance(model, MockModelRegistration):
                responses = model.mock_responses
            if callable(responses):
                content = responses(system, user)
            elif responses is not None:
                content = responses.get(user, responses.get(system))
            else:
                raise ModelUnavailableError("no mock responses configured")
        else:
            name = model.served_model_name
            if binding.adapter and model.provider_kind != "llama_cpp":
                name = binding.adapter.adapter_id
            payload = dict(model=name, temperature=0, messages=[dict(role="system", content=system),
                           dict(role="user", content=user)], response_format={"type": "json_object"})
            if model.provider_kind == "llama_cpp":
                payload["lora"] = ([{"id": _llama_adapter_id(self.opener, binding, 2), "scale": 1.0}]
                                   if binding.adapter else [])
            elif binding.adapter and model.provider_kind == "vllm":
                layout = os.getenv("LILIES_VLLM_ADAPTER_DIR")
                if layout:
                    _prepare_vllm_layout(self.registry.db, Path(layout), binding)
            elif binding.blob_path:
                root = os.getenv("LILIES_MODEL_BLOB_DIR")
                path = Path(root) / binding.blob_path.name if root else binding.blob_path
                payload["extra_body"] = {"lora_adapter_path": str(path)}
            headers = _model_headers(model)
            secret = headers.get("Authorization", "")[7:] or None
            url = _endpoint(model.endpoint_url) + "/v1/chat/completions"
            req = Request(url, data=canonical(payload).encode("utf-8"), headers=headers, method="POST")
            try:
                with self.opener.open(req, timeout=30) as response:
                    raw = response.read(8 * 1024 * 1024 + 1)
                if len(raw) > 8 * 1024 * 1024:
                    raise ValueError()
                content = _json_value(raw)["choices"][0]["message"]["content"]
            except (OSError, ValueError, HTTPException, KeyError, IndexError, TypeError):
                raise ModelUnavailableError("model endpoint failed or returned an invalid completion envelope") from None
            if not isinstance(content, str):
                raise ModelOutputError("assistant content must contain a JSON object as text")
        try:
            parsed = _json_value(content if isinstance(content, str) else canonical(content))
            if not isinstance(parsed, dict):
                raise ValueError()
        except (ValueError, TypeError):
            raise ModelOutputError("model output must be a JSON object") from None
        reject_secret(parsed, secret)
        try:
            output_validator(output_schema).validate(parsed)
        except jsonschema.ValidationError:
            raise ModelOutputError("model output does not match the output schema") from None
        except (jsonschema.SchemaError, jsonschema.exceptions.RefResolutionError):
            raise ValueError("invalid or unresolved model output schema") from None
        return parsed
