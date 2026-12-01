from __future__ import annotations

import ipaddress
import json
import os
import sqlite3
import tempfile
from dataclasses import dataclass
from http.client import HTTPException
from pathlib import Path, PureWindowsPath
from typing import Annotated, Any, Callable, Literal, Optional, Union
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

import jsonschema
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, field_validator, model_validator

from .cas import BlobStore, canonical_contract_hash, validate_sha256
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
    provider_kind: Literal["openai_compatible", "vllm", "llama_cpp", "mock"]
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
        if self.provider_kind != "mock" and not self.endpoint_url:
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
        responses = _json(model.mock_responses) if isinstance(model, MockModelRegistration) else None
        if model.base_blob_sha256:
            self.blob_store.resolve(model.base_blob_sha256, verify=True)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            if conn.execute("SELECT 1 FROM registered_adapters WHERE slot_name=?", (model.model_id,)).fetchone():
                raise ValueError("model identifier conflicts with an adapter slot")
            try:
                conn.execute("INSERT INTO registered_models(model_id,provider_kind,endpoint_url,served_model_name,"
                             "auth_secret_ref,base_blob_sha256,created_at,mock_responses_json) VALUES "
                             "(:model_id,:provider_kind,:endpoint_url,:served_model_name,:auth_secret_ref,"
                             ":base_blob_sha256,:created_at,:responses)",
                             dict(model.model_dump(), created_at=_now(), responses=responses))
            except sqlite3.IntegrityError:
                raise ValueError("model already registered") from None
        return model

    def bind_adapter(self, adapter: AdapterRegistration):
        self.blob_store.resolve(adapter.blob_sha256, verify=True)
        with self.db.connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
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
        return adapter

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
        if model.provider_kind == "mock":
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
            jsonschema.validate(instance=parsed, schema=output_schema, resolver=_OfflineResolver.from_schema(output_schema))
        except jsonschema.ValidationError:
            raise ModelOutputError("model output does not match the output schema") from None
        except (jsonschema.SchemaError, jsonschema.exceptions.RefResolutionError):
            raise ValueError("invalid or unresolved model output schema") from None
        return parsed
