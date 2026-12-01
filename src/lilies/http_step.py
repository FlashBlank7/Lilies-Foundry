from __future__ import annotations

import http.client
import json
import os
import re
import sqlite3
import tempfile
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from .db import Database
from .environment import ConnectorBinding, EnvironmentStore, authorize_request, canonical, fingerprint, reject_secret
from .manifest import HttpStepConfig, ResumeIntegrityError


class HttpDisconnectError(ConnectionError):
    """No trustworthy response was received."""


class AmbiguousHttpOutcomeError(RuntimeError):
    """The remote system could not establish whether a write was applied."""


class HttpResponseError(RuntimeError):
    """The remote response cannot be used."""


class NoRedirectHandler(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


@dataclass(repr=False)
class HttpCall:
    binding: ConnectorBinding
    method: str
    path: str
    query: dict
    headers: dict[str, str]
    body: Any
    lookup_key: Optional[str] = None


@dataclass(frozen=True, repr=False)
class HttpResponse:
    status_code: int
    body: Any


class UrllibHttpTransport:
    def send(self, call: HttpCall) -> HttpResponse:
        url = call.binding.base_url + quote(call.path, safe="/%:@!$&'()*+,;=-._~")
        if call.query:
            url += "?" + urlencode(call.query, doseq=True)
        body = None if call.body is None else canonical(call.body).encode("utf-8")
        headers = {"Content-Type": "application/json", **call.headers}
        request = Request(url, data=body, method=call.method, headers=headers)
        try:
            with build_opener(ProxyHandler({}), NoRedirectHandler()).open(
                    request, timeout=call.binding.timeout_seconds) as response:
                content = response.read()
                try:
                    payload = {} if response.status == 204 else json.loads(content)
                except ValueError:
                    if response.status != 202:
                        raise
                    # A 202 may have an empty or non-JSON acknowledgement.
                    payload = {}
                return HttpResponse(response.status, payload)
        except HTTPError as exc:
            exc.close()
            raise HttpResponseError(f"HTTP status {exc.code}") from None
        except (OSError, URLError, http.client.HTTPException):
            raise HttpDisconnectError("HTTP connection interrupted") from None
        except (ValueError, UnicodeError):
            raise HttpResponseError("invalid HTTP JSON response") from None


class FaultInjectingTransport:
    def __init__(self, transport, rules: list[dict]):
        self.transport = transport
        self.rules = rules
        self.counts: dict[tuple[str, str], int] = {}

    def send(self, call: HttpCall) -> HttpResponse:
        response = self.transport.send(call)
        route = (call.method, call.path)
        self.counts[route] = count = self.counts.get(route, 0) + 1
        if _disconnect(self.rules, call, count):
            raise HttpDisconnectError("connection interrupted after commit")
        return response


def _disconnect(rules: list, call: HttpCall, count: int) -> bool:
    return any(rule["method"] == call.method and rule["path"] == call.path
               and rule.get("match_count", 1) == count and rule["fault"] == "post_commit_disconnect"
               for rule in rules)


class MockHttpTransport:
    """Key responses and optional status_codes by method/path or method/path?sorted-query."""

    def send(self, call: HttpCall) -> HttpResponse:
        path = Path(call.binding.mock_state_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        # Serialize the JSON read/modify/replace across threads and independent CLI processes.
        with closing(sqlite3.connect(str(path) + ".lock", timeout=30)) as lock:
            lock.execute("BEGIN IMMEDIATE")
            state = json.loads(path.read_bytes()) if path.exists() else {}
            route = call.method + " " + call.path
            calls = state.setdefault("counts", {})
            calls[route] = count = calls.get(route, 0) + 1
            receipts = state.setdefault("receipts", {})
            query_route = route + "?" + urlencode(sorted(call.query.items()), doseq=True)
            responses = state.get("responses", {})
            codes = state.get("status_codes", {})
            preset = responses.get(query_route, responses.get(route))
            code = codes.get(query_route, codes.get(route, 200))
            if type(code) is not int or not 100 <= code <= 599:
                raise HttpResponseError("invalid mock HTTP status")
            if not 200 <= code < 300:
                raise HttpResponseError(f"HTTP status {code}")
            if call.lookup_key is not None:
                if preset is not None:
                    response = preset
                elif call.lookup_key in receipts:
                    response = {"status": "completed", "report": receipts[call.lookup_key]}
                else:
                    response = {"status": "missing"}
            elif call.method == "GET":
                if preset is None:
                    raise HttpResponseError("missing mock response")
                response = preset
            else:
                key = call.headers[call.binding.idempotency_header_name]
                receipt = receipts.setdefault(key, call.body)
                response = preset if preset is not None else {"status": "created", "report": receipt}
            staged = tempfile.NamedTemporaryFile(dir=path.parent, delete=False)
            temp = Path(staged.name)
            try:
                with staged:
                    staged.write(canonical(state).encode("utf-8"))
                    staged.flush()
                    os.fsync(staged.fileno())
                os.replace(temp, path)
            finally:
                temp.unlink(missing_ok=True)
            disconnect = _disconnect(state.get("faults", []), call, count)
        if disconnect:
            raise HttpDisconnectError("connection interrupted after commit")
        return HttpResponse(code, {} if code == 204 else response)


_PLACEHOLDER = re.compile(r"\{([^{}]+)\}")


def _render(value: Any, params: dict, row: dict) -> Any:
    if isinstance(value, list):
        return [_render(item, params, row) for item in value]
    if isinstance(value, dict):
        return {key: _render(item, params, row) for key, item in value.items()}
    if not isinstance(value, str):
        return value

    def resolve(match):
        name = match.group(1)
        source = params if name.startswith("param.") else row
        key = name.removeprefix("param.") if source is params else name.removeprefix("row.")
        if key not in source:
            raise ValueError("unknown HTTP template field")
        return source[key]

    match = _PLACEHOLDER.fullmatch(value)
    return resolve(match) if match else _PLACEHOLDER.sub(lambda m: str(resolve(m)), value)


class HttpStepExecutor:
    def __init__(self, db: Database, transport=None):
        self.db = db
        self.environment = EnvironmentStore(db)
        self.http = transport or UrllibHttpTransport()
        self.mock = MockHttpTransport()

    def _call(self, binding, method, path, query, headers, body=None, wire=None, lookup=None, *, bound_secrets):
        current = self.environment.get_connector(binding.slot_name)
        if current.resume_scope() != binding.resume_scope():
            raise ResumeIntegrityError("connector scope changed during execution")
        binding = current
        authorized = authorize_request(binding, method, path, headers)
        if wire is not None:
            authorized[binding.idempotency_header_name] = wire
        transport = self.mock if binding.transport_mode == "mock" else self.http
        secrets_before = bound_secrets()
        try:
            result = transport.send(HttpCall(binding, method, path, query, authorized, body, lookup))
        except (TimeoutError, ConnectionResetError, BrokenPipeError):
            raise HttpDisconnectError("HTTP connection interrupted") from None
        reject_secret(result.body, None, auth_header_name=binding.auth_header_name)
        for secret in set(secrets_before + bound_secrets() + self.environment.secret_values()):
            reject_secret(result.body, secret)
        canonical(result.body)  # Reject non-finite JSON before it enters the operation log.
        return result

    def _read(self, config, binding, params, bound_secrets):
        query = _render(config.query_params, params, {})
        pages = config.pagination
        if pages is None:
            result = self._call(binding, "GET", config.path, query, config.headers, bound_secrets=bound_secrets).body
            return result if isinstance(result, dict) else {"items": result}
        items = []
        total = None
        for page in range(1, pages.max_pages + 1):
            page_query = {**query, pages.page_param: page, pages.page_size_param: pages.page_size}
            result = self._call(binding, "GET", config.path, page_query, config.headers, bound_secrets=bound_secrets).body
            if not isinstance(result, dict) or not isinstance(result.get(pages.items_field), list):
                raise HttpResponseError("invalid paginated items")
            count = result.get(pages.total_pages_field)
            if (type(count) is not int or not 0 <= count <= pages.max_pages
                    or total is not None and count != total or count == 0 and result[pages.items_field]):
                raise HttpResponseError("invalid total page count")
            total = count
            items.extend(result[pages.items_field])
            if page >= total:
                return {"items": items, "total_pages": total, "page_size": pages.page_size}
        raise HttpResponseError("pagination limit exceeded")

    def _write(self, config, binding, run_id, node_id, key, operation_id, wire, query, body, *, bound_secrets):
        signature = fingerprint([config.method, config.path, query, body])
        previous = self.db.begin_operation(run_id, node_id, operation_id, key, wire, signature)
        outcome = config.outcome_query
        if previous is not None:
            if previous["request_fingerprint"] != signature or previous["wire_idempotency_key"] != wire:
                raise ResumeIntegrityError("HTTP operation differs from its saved request")
            if previous["status"] == "completed":
                return previous["receipt"]
            self.db.set_operation(operation_id, "unknown")
            if outcome is None:
                raise AmbiguousHttpOutcomeError("unknown write has no outcome query")
            try:
                response = self._call(binding, "GET", outcome.path, {outcome.query_param: wire},
                                      config.headers, lookup=wire, bound_secrets=bound_secrets)
                if response.status_code != 200:
                    raise AmbiguousHttpOutcomeError("inconclusive outcome response")
                result = response.body
                status = result[outcome.status_field]
                if status in outcome.completed_values:
                    receipt = result[outcome.receipt_field]
                    self.db.set_operation(operation_id, "completed", receipt)
                    return receipt
                if status not in outcome.not_applied_values:
                    raise ValueError()
            except ResumeIntegrityError:
                raise
            except Exception:
                raise AmbiguousHttpOutcomeError("outcome query did not establish write status") from None
            self.db.set_operation(operation_id, "sending")
        try:
            response = self._call(binding, config.method, config.path, query, config.headers, body, wire,
                                  bound_secrets=bound_secrets)
            result = response.body
            if (response.status_code not in (200, 201, 204)
                    or outcome and isinstance(result, dict) and outcome.status_field in result
                    and result[outcome.status_field] not in outcome.completed_values):
                raise AmbiguousHttpOutcomeError("write completion was not confirmed")
            receipt = result.get(outcome.receipt_field, result) if outcome and isinstance(result, dict) else result
        except Exception:
            self.db.set_operation(operation_id, "unknown")
            raise
        self.db.set_operation(operation_id, "completed", receipt)
        return receipt

    def execute(self, config: HttpStepConfig, binding: ConnectorBinding, run_id: str, node_id: str,
                parents: dict, params: dict, *, bound_secrets: Callable[[], tuple[Optional[str], ...]] = tuple) -> dict:
        if config.method == "GET":
            return self._read(config, binding, params, bound_secrets)
        authorize_request(binding, config.method, config.path, config.headers)
        rows = [{}] if config.source_step is None else parents[config.source_step].get(config.records_key or "records")
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise ValueError("batch write requires a list of records")
        requests = []
        keys = set()
        wires = set()
        for index, row in enumerate(rows):
            if any(field not in row for field in config.operation_key_fields):
                raise ValueError("missing operation identity field")
            identity = [row[field] for field in config.operation_key_fields] if config.operation_key_fields else index
            key = canonical(identity)
            operation_id = fingerprint([run_id, node_id, key])
            wire = operation_id
            if config.idempotency_key_template:
                wire = str(_render(config.idempotency_key_template, params, row))
                if not wire or wire != wire.strip() or not wire.isprintable():
                    raise ValueError("invalid wire idempotency key")
                wire = quote(wire, safe=":-_.")
            if key in keys or wire in wires:
                raise ValueError("duplicate operation identity or wire key")
            keys.add(key)
            wires.add(wire)
            query = _render(config.query_params, params, row)
            body = row if config.body_template is None else _render(config.body_template, params, row)
            for secret in (binding.secret(), *bound_secrets()):
                reject_secret([key, wire, query, body], secret)
            requests.append((key, operation_id, wire, query, body))
        receipts = [self._write(config, binding, run_id, node_id, *request, bound_secrets=bound_secrets)
                    for request in requests]
        return {"records": receipts, "receipts": receipts}
