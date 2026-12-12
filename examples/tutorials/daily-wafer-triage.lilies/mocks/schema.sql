PRAGMA journal_mode = WAL;

CREATE TABLE IF NOT EXISTS daily_forms (
    form_id TEXT PRIMARY KEY,
    batch_date TEXT NOT NULL,
    position INTEGER NOT NULL,
    form_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS daily_forms_by_batch ON daily_forms(batch_date, position, form_id);

CREATE TABLE IF NOT EXISTS prediction_writebacks (
    form_id TEXT PRIMARY KEY REFERENCES daily_forms(form_id),
    payload_json TEXT NOT NULL,
    write_count INTEGER NOT NULL CHECK (write_count > 0)
);
CREATE TABLE IF NOT EXISTS idempotency_receipts (
    idempotency_key TEXT PRIMARY KEY,
    payload_sha256 TEXT NOT NULL CHECK (length(payload_sha256) = 64),
    receipt_json TEXT NOT NULL
);
