from __future__ import annotations

import hashlib
import ipaddress
import math
import re
import json
import os
import sqlite3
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
        status, message = "unpinned", "No expected contract hash is bound"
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


class AdapterRegistration(_Strict):
    adapter_id: Annotated[str, Field(min_length=1, max_length=160, pattern=r"^[A-Za-z0-9_-][A-Za-z0-9_.-]*$")]
    slot_name: Name
    base_model_id: Name
    blob_sha256: Digest
    expected_contract_hash: Digest
    adapter_metadata: Optional[dict[str, JsonValue]] = None

    @field_validator("adapter_metadata")
    @classmethod
    def validate_lora_id(cls, metadata):
        value = (metadata or {}).get("lora_id", 0)
        if type(value) is not int or value < 0:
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
            config = (adapter.adapter_metadata or {}).get("adapter_config", {})
            if not isinstance(config, dict) or config.get("base_blob_sha256") != base["base_blob_sha256"]:
                raise ValueError("adapter was trained against a different base")
            weights, _ = load_projection_base(self.blob_store.resolve(base["base_blob_sha256"]))
            load_adapter_weights(path, config, weights["head.weight"].shape[1])
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            self.insert_adapter(conn, adapter)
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
                fields = _decode(row)
                fields.pop("created_at")
                adapter = AdapterRegistration(**fields)
                path = self.blob_store.resolve(adapter.blob_sha256, verify=True)
            row = conn.execute("SELECT * FROM registered_models WHERE model_id=?",
                               (adapter.base_model_id if adapter else slot,)).fetchone()
            if row is None:
                raise ModelUnavailableError(f"unbound model_slot: {slot}")
            fields = _decode(row)
            fields.pop("created_at")
            if fields["mock_responses"] is None:
                fields.pop("mock_responses")
                model = ModelRegistration(**fields)
            else:
                model = MockModelRegistration(**fields)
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
    base_path = os.getenv("LILIES_VLLM_BASE_MODEL_PATH", binding.model.served_model_name)
    served_name = binding.model.served_model_name
    if metadata.get("base_model_name_or_path", base_path) not in (base_path, served_name):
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
    rank, alpha = config.get("r"), config.get("lora_alpha")
    if type(rank) is not int or rank < 1 or type(alpha) not in (int, float) or not math.isfinite(alpha) or alpha <= 0:
        raise ValueError("invalid LoRA rank or alpha")
    modules = config.get("target_modules")
    if not isinstance(modules, list) or not modules or any(not isinstance(m, str) or not m for m in modules):
        raise ValueError("invalid LoRA target modules")
    weights = load_file(str(path), device="cpu")
    pairs = {}
    for key, tensor in weights.items():
        match = re.fullmatch(r"(.+)\.lora_([AB])\.weight", key)
        if not match or match[1].split(".")[-1] not in modules or tensor.ndim != 2:
            raise ValueError("unexpected LoRA tensor")
        side = match[2]
        if tensor.shape[0 if side == "A" else 1] != rank or not tensor.is_floating_point() or not tensor.isfinite().all():
            raise ValueError("invalid LoRA tensor or rank")
        pairs.setdefault(match[1], set()).add(side)
    if ({key.split(".")[-1] for key in pairs} != set(modules) or any(sides != {"A", "B"} for sides in pairs.values())):
        raise ValueError("incomplete LoRA tensor pairs")
    if dimension is not None:
        expected = {"base_model.model." + layer + ".lora_" + side + ".weight":
                    (rank, dimension) if side == "A" else (dimension, rank)
                    for layer in ("q_proj", "v_proj") for side in ("A", "B")}
        if set(weights) != set(expected) or any(weights[k].shape != shape or weights[k].element_size() != 4
                                                for k, shape in expected.items()):
            raise ValueError("adapter and base dimensions differ")
    return weights


class LiliesModelHost:
    def __init__(self, registry: ModelRegistry, mock_responses: Optional[Union[dict, Callable]] = None):
        self.registry = registry
        self.mock_responses = mock_responses
        self.opener = build_opener(ProxyHandler({}), NoRedirectHandler())

    def complete_json(self, binding: Union[str, ModelBinding], system: str, user: str, output_schema: dict) -> dict:
        if isinstance(binding, str):
            binding = self.registry.resolve(binding)
        model = binding.model
        secret = None
        if model.provider_kind == "local_safetensors":
            import torch
            base, spec = load_projection_base(self.registry.blob_store.resolve(model.base_blob_sha256))
            dimension = base["head.weight"].shape[1]
            weights, scale = None, 0
            if binding.adapter:
                config = (binding.adapter.adapter_metadata or {}).get("adapter_config", {})
                if config.get("base_blob_sha256") != model.base_blob_sha256:
                    raise ValueError("adapter was trained against a different base")
                weights = load_adapter_weights(binding.blob_path, config, dimension)
                scale = config["lora_alpha"] / config["r"]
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
            if binding.adapter and model.provider_kind == "llama_cpp":
                lora_id = (binding.adapter.adapter_metadata or {}).get("lora_id", 0)
                payload["lora"] = [{"id": lora_id, "scale": 1.0}]
            elif binding.adapter and model.provider_kind == "vllm":
                layout = os.getenv("LILIES_VLLM_ADAPTER_DIR")
                if layout:
                    _prepare_vllm_layout(self.registry.db, Path(layout), binding)
            elif binding.blob_path:
                root = os.getenv("LILIES_MODEL_BLOB_DIR")
                path = Path(root) / binding.blob_path.name if root else binding.blob_path
                payload["extra_body"] = {"lora_adapter_path": str(path)}
            headers = {"Content-Type": "application/json"}
            if model.auth_secret_ref:
                secret = os.environ.get(model.auth_secret_ref[4:])
                if not secret or not secret.isascii() or not secret.isprintable():
                    raise ModelUnavailableError("model credential is unavailable or invalid")
                headers["Authorization"] = "Bearer " + secret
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
