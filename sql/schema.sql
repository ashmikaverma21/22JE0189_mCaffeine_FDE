-- PEP Brands PO tool — database schema (PostgreSQL / Supabase).
-- Run once in the Supabase SQL editor. Safe to re-run (IF NOT EXISTS).

CREATE TABLE IF NOT EXISTS users (
    id            SERIAL PRIMARY KEY,
    username      TEXT NOT NULL UNIQUE,
    full_name     TEXT NOT NULL,
    password_hash TEXT NOT NULL,              -- bcrypt hash, never the password
    is_creator    BOOLEAN NOT NULL DEFAULT FALSE,
    is_approver   BOOLEAN NOT NULL DEFAULT FALSE,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS purchase_orders (
    id                SERIAL PRIMARY KEY,
    -- UNIQUE in the database itself: the duplicate check can't be bypassed by the app.
    -- NULL is allowed for a draft not yet filled in (Postgres allows many NULLs).
    po_number         TEXT UNIQUE,
    po_date           DATE,                    -- stored ISO, shown DD-MM-YYYY
    vendor_name       TEXT,
    document_total    NUMERIC(14,2),           -- money is NUMERIC, never float
    status            TEXT NOT NULL DEFAULT 'DRAFT'
                      CHECK (status IN ('DRAFT','SUBMITTED','APPROVED','REJECTED')),
    created_by        INTEGER NOT NULL REFERENCES users(id),
    pdf_path          TEXT,                    -- object key in the private storage bucket
    pdf_filename      TEXT,
    extraction_method TEXT NOT NULL DEFAULT 'manual'
                      CHECK (extraction_method IN ('text_layer','manual','ocr')),
    extraction_note   TEXT,
    rejection_reason  TEXT,
    decided_by        INTEGER REFERENCES users(id),
    decided_at        TIMESTAMPTZ,
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS idx_po_created_by ON purchase_orders(created_by);
CREATE INDEX IF NOT EXISTS idx_po_status ON purchase_orders(status);

CREATE TABLE IF NOT EXISTS line_items (
    id          SERIAL PRIMARY KEY,
    po_id       INTEGER NOT NULL REFERENCES purchase_orders(id) ON DELETE CASCADE,
    line_no     INTEGER NOT NULL,
    sku         TEXT,
    description TEXT,
    quantity    NUMERIC(14,3),
    unit_price  NUMERIC(14,2),
    line_total  NUMERIC(14,2)
);
CREATE INDEX IF NOT EXISTS idx_line_items_po ON line_items(po_id);

-- Append-only action history.
CREATE TABLE IF NOT EXISTS po_history (
    id          BIGSERIAL PRIMARY KEY,
    po_id       INTEGER NOT NULL REFERENCES purchase_orders(id),
    actor_id    INTEGER NOT NULL REFERENCES users(id),
    action      TEXT NOT NULL,         -- CREATE, SUBMIT, RESUBMIT, APPROVE, REJECT
    from_status TEXT,
    to_status   TEXT,
    remark      TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()   -- server time, not the browser's
);
CREATE INDEX IF NOT EXISTS idx_history_po ON po_history(po_id);

-- Belt and braces: the API has no edit/delete for history, and the DB refuses it too.
CREATE OR REPLACE FUNCTION po_history_append_only() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION 'po_history is append-only';
END;
$$ LANGUAGE plpgsql;

DROP TRIGGER IF EXISTS trg_po_history_no_update ON po_history;
CREATE TRIGGER trg_po_history_no_update
    BEFORE UPDATE OR DELETE ON po_history
    FOR EACH ROW EXECUTE FUNCTION po_history_append_only();

-- The app talks to Postgres directly from the server, never via Supabase's public REST API.
-- Turning on RLS with no policies means the anon/public API key can read nothing.
ALTER TABLE users           ENABLE ROW LEVEL SECURITY;
ALTER TABLE purchase_orders ENABLE ROW LEVEL SECURITY;
ALTER TABLE line_items      ENABLE ROW LEVEL SECURITY;
ALTER TABLE po_history      ENABLE ROW LEVEL SECURITY;
