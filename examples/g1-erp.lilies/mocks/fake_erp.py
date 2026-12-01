"""Loopback ERP fixture and durable MockHttpTransport preset generator."""

from __future__ import annotations

import argparse
import json
import socket
from datetime import date
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock
from typing import Optional
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

TOKEN = "erp-demo-token"
DATA_DATE = "2026-08-07"
TARGETS = {"华东一店": 5000, "华东二店": 8000, "西南一店": 12780}
SALES = "/api/sales/daily"
TARGET = "/api/targets"
REPORTS = "/api/kpi-reports"
OUTCOME = REPORTS + "/outcome"


def _sales(day: str, page: int, page_size: int) -> dict:
    rows = []
    if day == DATA_DATE:
        rows = [dict(order_no=f"SO-{day}-{index}-{line + 1:03d}", store=store,
                     sku=f"SKU-{line % 8 + 1}", qty=1 + line % 3, amount=100 * index + line)
                for index, store in enumerate(TARGETS, start=1) for line in range(40)]
    start = (page - 1) * page_size
    return dict(date=day, page=page, page_size=page_size, total=len(rows),
                total_pages=(len(rows) + page_size - 1) // page_size, rows=rows[start:start + page_size])


def _targets(day: str) -> dict:
    return dict(date=day, targets=[dict(store=store, target_amount=amount) for store, amount in TARGETS.items()])


def _date(value: str) -> str:
    if date.fromisoformat(value).isoformat() != value:
        raise ValueError("expected YYYY-MM-DD")
    return value


def write_mock_state(path: Path, report_date: str, *, disconnect_after_post: Optional[int] = None) -> None:
    """Initialize a fresh state file whose receipts and counts MockHttpTransport persists."""
    responses = {}
    for day in sorted({DATA_DATE, "2026-08-01", _date(report_date)}):
        responses[f"GET {TARGET}?" + urlencode({"date": day})] = _targets(day)
        for size in range(1, 51):
            first = _sales(day, 1, size)
            for page in range(1, max(1, first["total_pages"]) + 1):
                query = urlencode({"date": day, "page": page, "page_size": size})
                responses[f"GET {SALES}?{query}"] = first if page == 1 else _sales(day, page, size)
    state = {"responses": responses, "receipts": {}, "counts": {}}
    if disconnect_after_post is not None:
        state["faults"] = [dict(method="POST", path=REPORTS, match_count=disconnect_after_post,
                                fault="post_commit_disconnect")]
    with path.open("x", encoding="utf-8") as stream:
        json.dump(state, stream, ensure_ascii=False)


class ERPState:
    def __init__(self, token: str, auth_header: str, auth_scheme: str, disconnect_after_store: Optional[str]):
        self.token = token
        self.auth_header = auth_header
        self.auth_scheme = auth_scheme
        self.disconnect_after_store = disconnect_after_store
        self.requests: list[dict] = []
        self.reports: dict[str, dict] = {}
        self.lock = Lock()

    def rotate_token(self, token: str) -> None:
        with self.lock:
            self.token = token

    def audit(self, method, path, query):
        with self.lock:
            if method == "GET" and path == "/audit/requests":
                return 200, [dict(entry) for entry in self.requests]
            if method == "GET" and path == "/audit/kpi-reports":
                day = query.get("date")
                return 200, [report for report in self.reports.values() if not day or report["date"] == day]
            if method == "POST" and path == "/audit/reset":
                self.requests.clear()
                self.reports.clear()
                return 200, {"status": "reset"}
        return 404, {"error": "unknown route"}

    def dispatch(self, method, path, query, headers, read_report):
        with self.lock:
            expected = f"{self.auth_scheme} {self.token}" if self.auth_scheme else self.token
            allowed = headers.get(self.auth_header) == expected
            entry = dict(endpoint=f"{method} {path}", params=query, authorized=allowed)
            self.requests.append(entry)
            if not allowed:
                return 401, {"error": "invalid ERP credential"}
            try:
                return self._dispatch(method, path, query, headers, read_report, entry)
            except (KeyError, TypeError, ValueError):
                return 422, {"error": "invalid ERP request"}

    def _dispatch(self, method, path, query, headers, read_report, entry):
        if method == "GET" and path == SALES:
            page, size = int(query.get("page", "1")), int(query.get("page_size", "50"))
            if page < 1 or not 1 <= size <= 50:
                raise ValueError("invalid pagination")
            return 200, _sales(_date(query["date"]), page, size)
        if method == "GET" and path == TARGET:
            return 200, _targets(_date(query["date"]))
        if method == "GET" and path == OUTCOME:
            key = query["idempotency_key"]
            report = self.reports.get(key)
            entry["params"] = dict(idempotency_key=unquote(key), wire_key=key)
            return 200, dict(status="completed" if report is not None else "not_applied", report=report)
        if method == "POST" and path == REPORTS:
            key = headers.get("Idempotency-Key", "")
            if not key.strip():
                return 422, {"error": "Idempotency-Key is required"}
            report = read_report()
            entry["params"] = dict(date=report["date"], store=report["store"], idempotency_key=unquote(key), wire_key=key)
            if key in self.reports:
                entry["result"] = "duplicate_ignored"
                return 200, dict(status="duplicate_ignored", report=self.reports[key])
            self.reports[key] = report
            entry["result"] = "created"
            if report["store"] == self.disconnect_after_store:
                self.disconnect_after_store = None
                entry["fault"] = "post_commit_disconnect"
                return None
            return 200, dict(status="created", report=report)
        return 404, {"error": "unknown route"}


class _Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _read_report(self) -> dict:
        length = int(self.headers.get("Content-Length", 0))
        if not 0 < length <= 65536:
            raise ValueError("invalid report size")
        report = json.loads(self.rfile.read(length))
        fields = {"date", "store", "total_amount", "target_amount", "reached", "note"}
        if (not isinstance(report, dict) or report.keys() != fields or not isinstance(report["store"], str)
                or not isinstance(report["note"], str) or type(report["reached"]) is not bool
                or any(type(report[field]) not in (int, float) for field in ("total_amount", "target_amount"))):
            raise ValueError("invalid report fields")
        _date(report["date"])
        json.dumps(report, allow_nan=False)
        return report

    def _route(self):
        url = urlsplit(self.path)
        query = {name: values[-1] for name, values in parse_qs(url.query, keep_blank_values=True).items()}
        if url.path.startswith("/api/"):
            response = self.server.state.dispatch(self.command, url.path, query, self.headers, self._read_report)
        else:
            response = self.server.state.audit(self.command, url.path, query)
        if response is None:
            self.close_connection = True
            self.connection.shutdown(socket.SHUT_RDWR)
            return
        status, payload = response
        data = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    do_GET = do_POST = _route


class FakeERPServer(ThreadingHTTPServer):
    def __init__(self, port: int = 0, *, token: str = TOKEN, auth_header: str = "Authorization",
                 auth_scheme: str = "Bearer", disconnect_after_store: Optional[str] = None):
        self.state = ERPState(token, auth_header, auth_scheme, disconnect_after_store)
        super().__init__(("127.0.0.1", port), _Handler)

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server_port}"


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=0)
    parser.add_argument("--disconnect-after-store", choices=list(TARGETS))
    parser.add_argument("--offline-state", type=Path)
    parser.add_argument("--report-date", default=DATA_DATE)
    parser.add_argument("--disconnect-after-post", type=int)
    args = parser.parse_args()
    if args.offline_state is not None:
        write_mock_state(args.offline_state, args.report_date, disconnect_after_post=args.disconnect_after_post)
    else:
        with FakeERPServer(args.port, disconnect_after_store=args.disconnect_after_store) as server:
            print(server.url, flush=True)
            server.serve_forever()
