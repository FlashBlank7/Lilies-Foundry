"""Local tutorial fixture: HTTP form API with a persisted SQLite receipt ledger."""
from argparse import ArgumentParser
from contextlib import closing
from datetime import date
from hashlib import sha256
from hmac import compare_digest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import json
import os
import socket
import sqlite3
import time
import uuid

HERE = Path(__file__).resolve().parent


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def connect(path):
    db = sqlite3.connect(path, timeout=5)
    db.execute("PRAGMA foreign_keys = ON")
    return db


def seed(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(connect(path)) as db:
        db.executescript((HERE / "schema.sql").read_text(encoding="utf-8"))
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM daily_forms LIMIT 1").fetchone() is None:
                batches = json.loads((HERE / "seed_batches.json").read_text(encoding="utf-8"))["batches"]
                db.executemany("INSERT INTO daily_forms VALUES (?, ?, ?, ?)", [
                    (form["form_id"], day, position, canonical(form))
                    for day, forms in batches.items() for position, form in enumerate(forms)
                ])


class BusinessServer(HTTPServer):
    def __init__(self, address, path, secret, disconnect_after_commit):
        self.path = path
        self.authorization = ("Bearer " + secret).encode("utf-8")
        self.disconnect_after_commit = disconnect_after_commit
        self.commits = 0
        self.snapshots = {}
        seed(path)
        super().__init__(address, Handler)

    def batch(self, day):
        with closing(connect(self.path)) as db:
            return [json.loads(row[0]) for row in db.execute(
                "SELECT form_json FROM daily_forms WHERE batch_date = ? ORDER BY position, form_id", (day,)
            )]


class Handler(BaseHTTPRequestHandler):
    def reply(self, status, payload):
        raw = canonical(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def log_request(self, code="-", size="-"):
        # Don't record query parameters or request headers.
        self.log_message("%s %s %s", self.command, urlsplit(self.path).path, code)

    def authorized(self):
        supplied = self.headers.get("Authorization", "").encode("utf-8")
        if compare_digest(supplied, self.server.authorization):
            return True
        self.reply(401, {"error": "valid Bearer authorization required"})
        return False

    def get_forms(self, query):
        day = query.get("batch_date", [""])[0]
        if date.fromisoformat(day).isoformat() != day:
            raise ValueError("invalid date")
        if "page" not in query and "page_size" not in query and "snapshot" not in query:
            # Appliance uses a single SELECT snapshot per invocation.
            return self.reply(200, {"items": self.server.batch(day)})

        page = int(query.get("page", ["1"])[0])
        size = int(query.get("page_size", ["10"])[0])
        if page < 1 or not 1 <= size <= 100:
            raise ValueError("invalid pagination")
        now = time.monotonic()
        snapshots = self.server.snapshots
        for token, (expires, _, _, _) in list(snapshots.items()):
            if expires <= now:
                del snapshots[token]
        token = query.get("snapshot", [None])[0]
        if token is None and page == 1:
            if len(snapshots) >= 32:
                del snapshots[next(iter(snapshots))]
            token = uuid.uuid4().hex
            snapshots[token] = (now + 60, day, size, self.server.batch(day))
        saved = snapshots.get(token)
        if saved is None or saved[1:3] != (day, size):
            return self.reply(409, {"error": "start at page 1 and supply its snapshot on subsequent pages"})
        items = saved[3]
        return self.reply(200, {"items": items[(page - 1) * size:page * size],
                                "total_pages": (len(items) + size - 1) // size, "snapshot": token})

    def do_GET(self):
        if not self.authorized():
            return
        target = urlsplit(self.path)
        query = parse_qs(target.query)
        if target.path == "/api/v1/daily-forms":
            try:
                return self.get_forms(query)
            except ValueError:
                return self.reply(400, {"error": "invalid batch_date, page, or page_size"})
        if target.path == "/api/v1/predictions/outcome":
            key = query.get("idempotency_key", [""])[0]
            if not key:
                return self.reply(400, {"error": "idempotency_key is required"})
            with closing(connect(self.server.path)) as db:
                record = db.execute("SELECT receipt_json FROM idempotency_receipts WHERE idempotency_key = ?",
                                    (key,)).fetchone()
            if record is None:
                return self.reply(200, {"status": "not_applied"})
            return self.reply(200, {"status": "completed", "report": json.loads(record[0])})
        self.reply(404, {"error": "unknown path"})

    def do_POST(self):
        if not self.authorized():
            return
        if urlsplit(self.path).path != "/api/v1/predictions":
            return self.reply(404, {"error": "unknown path"})

        key = self.headers.get("Idempotency-Key")
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not key or len(key) > 240 or not 1 <= size <= 65536:
                raise ValueError()
            payload = json.loads(self.rfile.read(size))
            form = payload["form_id"]
            probability = payload["failure_probability"]
            if (not isinstance(form, str) or type(probability) not in (int, float) or not 0 <= probability <= 1
                    or not isinstance(payload["prediction_badge"], str) or not isinstance(payload["model_version"], str)):
                raise ValueError()
            serialized = canonical(payload)
        except (ValueError, TypeError, KeyError, OverflowError):
            return self.reply(400, {"error": "invalid payload or Idempotency-Key"})

        digest = sha256(serialized.encode("utf-8")).hexdigest()
        with closing(connect(self.server.path)) as db, db:
            db.execute("BEGIN IMMEDIATE")
            saved = db.execute("SELECT payload_sha256, receipt_json FROM idempotency_receipts WHERE idempotency_key = ?",
                               (key,)).fetchone()
            if saved:
                if saved[0] != digest:
                    status, response = 409, {"error": "different payload for the same Idempotency-Key"}
                else:
                    status, response = 200, {"status": "duplicate_ignored", "report": json.loads(saved[1])}
            elif db.execute("SELECT 1 FROM daily_forms WHERE form_id = ?", (form,)).fetchone() is None:
                status, response = 404, {"error": "unknown form_id"}
            else:
                receipt = {"form_id": form, "model_version": payload["model_version"], "idempotency_key": key}
                db.execute(
                    "INSERT INTO prediction_writebacks VALUES (?, ?, 1) ON CONFLICT(form_id) DO UPDATE "
                    "SET payload_json=excluded.payload_json, write_count=prediction_writebacks.write_count+1",
                    (form, serialized),
                )
                db.execute("INSERT INTO idempotency_receipts VALUES (?, ?, ?)", (key, digest, canonical(receipt)))
                status, response = 201, {"status": "created", "report": receipt}

        if status == 201:
            self.server.commits += 1
            if self.server.commits == self.server.disconnect_after_commit:
                self.log_request("post-commit disconnect")
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
        self.reply(status, response)


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--port", type=int, default=8765, help="0 lets the OS choose a free localhost port")
    parser.add_argument("--secret-env", default="WAFER_DEMO_TOKEN")
    parser.add_argument("--disconnect-after-commit", type=int, default=0,
                        help="drop the TCP response after the Nth new committed write, once")
    args = parser.parse_args()
    secret = os.environ.get(args.secret_env)
    if not secret:
        parser.error(f"set {args.secret_env} before starting the fixture")
    if args.disconnect_after_commit < 0:
        parser.error("--disconnect-after-commit must be nonnegative")
    with BusinessServer(("127.0.0.1", args.port), args.db, secret, args.disconnect_after_commit) as server:
        print(json.dumps({"port": server.server_port}), flush=True)
        server.serve_forever()
