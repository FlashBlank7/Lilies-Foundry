from __future__ import annotations

import hashlib
import json
import os
import re
from pathlib import Path
from threading import Lock
from typing import Any, Iterable, Literal, Optional, get_args
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from .db import Database, _decode
from .manifest import ConnectorSlotSpec, HttpMethod, validate_http_path


def canonical(value: Any) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False, ensure_ascii=False)


def fingerprint(value: Any) -> str:
    return hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


_TOKEN = re.compile(r"[!#$%&'*+.^_\x60|~0-9A-Za-z-]+")
_RESERVED = {"host", "content-length", "transfer-encoding", "connection", "proxy-authorization"}


def _header_name(name: str) -> str:
    if not _TOKEN.fullmatch(name) or name.lower() in _RESERVED:
        raise ValueError("invalid or protected HTTP header name")
    return name


def _header_value(value: str) -> str:
    if not value.isascii() or not value.isprintable():
        raise ValueError("invalid HTTP header value")
    return value


class ConnectorBinding(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, allow_inf_nan=False, hide_input_in_errors=True)
    _store_path: Optional[Path] = PrivateAttr(default=None)
    slot_name: str = Field(min_length=1)
    base_url: str
    allowed_methods: list[HttpMethod] = Field(default_factory=lambda: ["GET"])
    allowed_path_prefixes: list[str]
    auth_header_name: str = "Authorization"
    auth_scheme: str = "Bearer"
    secret_ref: Optional[str] = Field(None, pattern=r"^env:[A-Za-z_][A-Za-z0-9_]*$")
    idempotency_header_name: str = "Idempotency-Key"
    transport_mode: Literal["http", "mock"] = "http"
    mock_state_path: Optional[str] = None
    timeout_seconds: float = Field(15.0, gt=0)

    @field_validator("base_url")
    @classmethod
    def normalize_url(cls, value: str) -> str:
        if any(ord(c) <= 32 or ord(c) == 127 or c in "\\?#" for c in value):
            raise ValueError("invalid connector base URL")
        url = urlsplit(value)
        if url.scheme not in ("http", "https") or not url.hostname or url.username is not None:
            raise ValueError("expected an HTTP(S) base URL without credentials")
        host = url.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        port = url.port
        if port is not None and port != {"http": 80, "https": 443}[url.scheme]:
            host += f":{port}"
        path = validate_http_path(url.path or "/").rstrip("/")
        return f"{url.scheme}://{host}{path}"

    @field_validator("allowed_path_prefixes")
    @classmethod
    def validate_prefixes(cls, paths: list[str]) -> list[str]:
        for path in paths:
            validate_http_path(path)
            if "*" in path.removesuffix("/**"):
                raise ValueError("wildcards are only supported as a terminal /**")
        return sorted(set(paths))

    @model_validator(mode="after")
    def validate_binding(self) -> ConnectorBinding:
        if not self.slot_name.strip():
            raise ValueError("blank connector slot")
        _header_name(self.auth_header_name)
        _header_name(self.idempotency_header_name)
        if self.auth_header_name.lower() == self.idempotency_header_name.lower():
            raise ValueError("connector headers must be distinct")
        if self.auth_scheme and not _TOKEN.fullmatch(self.auth_scheme):
            raise ValueError("invalid credential scheme")
        return self

    @property
    def scope_fingerprint(self) -> str:
        return fingerprint([self.base_url, sorted(set(self.allowed_methods)), sorted(self.allowed_path_prefixes),
                            self.transport_mode])

    def resume_scope(self) -> dict:
        return {"scope_fingerprint": self.scope_fingerprint, "mock_state_path": self.mock_state_path,
                "idempotency_header_name": self.idempotency_header_name.lower()}

    def allows(self, path: str) -> bool:
        validate_http_path(path)
        for rule in self.allowed_path_prefixes:
            if rule.endswith("/**"):
                prefix = rule[:-3]
                if path == prefix or path.startswith(prefix + "/"):
                    return True
            elif rule == path:
                return True
        return False

    def credential_value(self) -> Optional[str]:
        value = os.environ.get(self.secret_ref[4:]) if self.secret_ref else None
        if value and self._store_path is not None:
            EnvironmentStore._remember_secret(self._store_path, value)
        return value

    def secret(self) -> Optional[str]:
        if self.secret_ref is None:
            return None
        value = self.credential_value()
        if not value:
            raise ValueError("connector credential is unavailable")
        return _header_value(value)


def reject_secret(value: Any, secret: Optional[str], *, auth_header_name: Optional[str] = None) -> None:
    if not (secret or auth_header_name):
        return
    if auth_header_name and isinstance(value, str):
        for line in value.splitlines():
            if line.partition(":")[0].strip().lower() == auth_header_name.lower():
                raise ValueError("credential header found in HTTP response")
    if secret and ((isinstance(value, str) and secret in value)
                   or (type(value) in (int, float) and str(value) == secret)):
        raise ValueError("credential found in workflow data")
    if isinstance(value, dict):
        for key, item in value.items():
            reject_secret(key, secret, auth_header_name=auth_header_name)
            reject_secret(item, secret, auth_header_name=auth_header_name)
    if isinstance(value, list):
        for item in value:
            reject_secret(item, secret, auth_header_name=auth_header_name)


def authorize_request(binding: ConnectorBinding, method: str, path: str,
                      headers: dict[str, str]) -> dict[str, str]:
    if method not in binding.allowed_methods or not binding.allows(path):
        raise ValueError("request outside authorized connector scope")
    forbidden = {binding.auth_header_name.lower(), binding.idempotency_header_name.lower(),
                 "authorization", "idempotency-key"}
    result = {}
    for name, value in headers.items():
        if _header_name(name).lower() in forbidden:
            raise ValueError("protected connector header")
        result[name] = _header_value(value)
    secret = binding.secret()
    if secret:
        result[binding.auth_header_name] = (binding.auth_scheme + " " + secret).lstrip()
    return result


CopilotTool = Literal["list_deployed_packages", "inspect_package_inputs", "trigger_deployed_workflow",
                      "explain_run_quarantine"]


class CopilotPolicy(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    copilot_allowed_tools: list[CopilotTool]

    @field_validator("copilot_allowed_tools")
    @classmethod
    def unique_grants(cls, tools):
        if len(tools) != len(set(tools)):
            raise ValueError("duplicate Copilot tool grant")
        return tools


class EnvironmentStore:
    # Fresh runners in this process share history only for the same database.
    _history: dict[Path, set[str]] = {}
    _history_lock = Lock()

    def __init__(self, db: Database):
        self.db = db

    def get_copilot_policy(self) -> CopilotPolicy:
        with self.db.connect(read_only=True) as conn:
            row = conn.execute("SELECT copilot_allowed_tools_json FROM copilot_policy WHERE singleton=1").fetchone()
        grants = json.loads(row[0]) if row else list(get_args(CopilotTool))
        return CopilotPolicy(copilot_allowed_tools=grants)

    def set_copilot_policy(self, policy: CopilotPolicy) -> CopilotPolicy:
        policy = CopilotPolicy.model_validate(policy.model_dump())
        with self.db.connect() as conn:
            conn.execute("INSERT OR REPLACE INTO copilot_policy(singleton,copilot_allowed_tools_json) VALUES(1,?)",
                         (canonical(policy.copilot_allowed_tools),))
        return policy

    @classmethod
    def _remember_secret(cls, path: Path, value: str) -> None:
        with cls._history_lock:
            cls._history.setdefault(path, set()).add(value)

    def secret_values(self, bindings: Iterable[ConnectorBinding] = ()) -> tuple[str, ...]:
        for binding in bindings:
            binding.credential_value()
        with self._history_lock:
            return tuple(self._history.get(self.db.db_path, ()))

    def _binding(self, data: dict) -> ConnectorBinding:
        binding = ConnectorBinding.model_validate(data)
        binding._store_path = self.db.db_path
        return binding

    def bind_connector(self, binding: ConnectorBinding) -> ConnectorBinding:
        binding = self._binding(binding.model_dump())
        if binding.transport_mode == "mock":
            path = binding.mock_state_path or str(self.db.db_path.parent / ("mock-" + fingerprint(binding.slot_name) + ".json"))
            binding = binding.model_copy(update={"mock_state_path": str(Path(path).resolve())})
        with self.db.connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO connector_bindings(slot_name,base_url,allowed_methods_json,"
                "allowed_path_prefixes_json,auth_header_name,auth_scheme,secret_ref,idempotency_header_name,"
                "transport_mode,mock_state_path,timeout_seconds) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (binding.slot_name, binding.base_url, canonical(binding.allowed_methods),
                 canonical(binding.allowed_path_prefixes), binding.auth_header_name, binding.auth_scheme,
                 binding.secret_ref, binding.idempotency_header_name, binding.transport_mode, binding.mock_state_path,
                 binding.timeout_seconds),
            )
        return binding

    def get_connector(self, slot_name: str) -> ConnectorBinding:
        with self.db.connect(read_only=True) as conn:
            row = conn.execute("SELECT * FROM connector_bindings WHERE slot_name=?", (slot_name,)).fetchone()
            if row is None:
                raise ValueError("missing connector binding")
            return self._binding(_decode(row))

    def list_connectors(self) -> list[ConnectorBinding]:
        with self.db.connect(read_only=True) as conn:
            return [self._binding(_decode(row)) for row in conn.execute(
                "SELECT * FROM connector_bindings ORDER BY slot_name")]

    def bindings(self, slots: list[ConnectorSlotSpec]) -> dict[str, ConnectorBinding]:
        configured = {item.slot_name: item for item in self.list_connectors()} if slots else {}
        result = {}
        for spec in slots:
            binding = configured.get(spec.slot)
            if binding is None:
                raise ValueError("missing connector binding")
            if set(spec.required_methods) - set(binding.allowed_methods) or not all(
                    binding.allows(path) for path in spec.required_paths):
                raise ValueError("binding does not provide required connector scope")
            result[spec.slot] = binding
        return result
