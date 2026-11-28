# PEP Brands — Purchase Order Tool

**Name:** Ashmika Verma  **Admission number:** 22JE0189

A small internal web app that replaces the inbox-and-spreadsheet PO process: upload a PO PDF, the tool reads it
and checks the numbers, the creator fixes anything flagged and submits, and a Finance Approver (never the creator)
approves or rejects with a reason. Every action is recorded; the original PDF is kept in private storage.

## Live app and test logins

**URL:** https://pep-po-tool-cxrl.onrender.com  (health: [`/health`](https://pep-po-tool-cxrl.onrender.com/health))
Free tier: the first request after ~15 min idle takes 30–60 s while Render wakes the app.

| Username | Password | Role | Purpose |
|---|---|---|---|
| `creator1` | `creator1@Pep26` | Creator | Raises POs |
| `creator2` | `creator2@Pep26` | Creator | Can't see creator1's POs |
| `approver1` | `approver1@Pep26` | Approver | Decides POs |
| `lead1` | `lead1@Pep26` | Creator + Approver | Can approve others' POs, never their own |

## What works

- **Core A**: login (bcrypt), roles, DRAFT → SUBMITTED → APPROVED / REJECTED → resubmit, every rule enforced on the
  server, append-only action history shown on the PO page.
- **Core B**: live on Render, Supabase Postgres + Supabase Storage (private bucket, 5-minute signed links), `/health`
  checks the database, friendly errors with a reference id, request logs, secrets only in env vars.
- **Part 1 — L1 and L2 both work** on digital PDFs: PO number, date, vendor, total **and** every line item (SKU,
  description incl. wrapped lines, qty, unit price, line total) fill an editable form; the extraction method is saved
  and shown. Server checks: required fields, number formats, line maths, PO maths, duplicates.
  - `sample_1_digital.pdf` → all fields and 5 lines, all checks pass.
  - `sample_2_mismatch.pdf` → PO total highlighted: lines add up to ₹1,24,500.00, printed total ₹1,42,500.00; submit blocked.
  - `sample_3_resent.pdf` → refused: "PO number PO-2026-001 already exists" (no owner or contents revealed).
  - `sample_4_garbled.pdf` → text layer rejected as garbled → "can't be read automatically", empty form for
    manual entry, PDF stored. Never filled with garbage.
- **Optional OCR challenge: built and tested, switched off on the live site.** With `OCR_ENABLED=true` it reads
  sample 4 completely (PO-2026-005, 22-11-2026, Green Leaf Naturals, 4 lines, Rs. 1,91,400.00, all checks pass) and
  a tilted image-only scan of sample 1. It ran on Render once, then Render reported the 512 MB limit exceeded, so it
  is off there — see "Readable vs unreadable PDFs, and OCR".

No seeded sample data: start by uploading the four sample PDFs.

## Architecture and request journey

```mermaid
flowchart LR
    B[Browser<br/>Jinja pages + small JS] -- HTTPS, httpOnly cookie --> R
    C[curl / Postman] -- Bearer token --> R
    subgraph Render free web service
      R[FastAPI app<br/>auth.py → po_service.py<br/>extract.py · checks.py]
    end
    R -- SQL over TLS<br/>Session pooler :5432 --> DB[(Supabase Postgres<br/>users · purchase_orders<br/>line_items · po_history)]
    R -- REST + service key --> S[(Supabase Storage<br/>private bucket po-pdfs)]
    B -. 302 to 5-min signed URL .-> S
    R -- stdout logs --> L[Render log viewer]
```

**Upload journey** (`POST /api/pos/upload`, `app/api.py: upload`):

1. **Browser**: the creator picks a PDF; JS checks size ≤ 5 MB and sends `multipart/form-data` with the session cookie.
2. **Backend, auth**: `current_user` decodes the JWT and reloads the user from the DB → **401** if missing/invalid.
3. **Backend, validation**: reads at most 5 MB + 1 byte (→ 400 if larger) and checks the file starts with `%PDF-`.
4. **Backend, extraction** (`extract.py`): pdfplumber reads words with positions → readability gate → header regexes →
   line-item table. Unreadable → nothing is filled in, a clear message is saved instead (with `OCR_ENABLED=true`,
   OCR then fills the draft in a background thread after the response has gone back — step 7 never waits for it).
5. **Database** (one transaction, `po_service.create_po`): `require_creator` (403 for approver-only users) → INSERT the
   DRAFT (the UNIQUE constraint on `po_number` refuses a duplicate here, *before* anything is uploaded → **409**) →
   INSERT line items → INSERT `CREATE` history row.
6. **Storage**: still inside that transaction, the PDF is uploaded to `po-pdfs/user-<id>/<random>.pdf`. If the upload
   fails the transaction rolls back, so there is never a PO pointing at a missing file.
7. **Commit → response**: `201 {id, readable, message}`; the browser opens `/pos/<id>`, where the server runs the
   checks again and highlights failing fields. Each request logs one line: `rid=… POST /api/pos/upload -> 201 (840 ms)`.

## Permissions: 401 / 403 / 404 and where each check lives

All rules are in **`app/po_service.py`** (+ `app/auth.py`). API routes and pages both call these functions, so
hiding a button is never the protection.

| Situation | Code | Where |
|---|---|---|
| No / invalid / expired login | **401** | `auth.current_user` (dependency on every `/api` route) |
| Not an Approver tries approve/reject | **403** | `auth.require_approver` ← `po_service._decide` |
| Approver-only user tries to create/edit/submit | **403** | `auth.require_creator` |
| Anyone approves/rejects a PO **they created** (incl. `lead1`) | **403** | `po_service._decide`, plus `created_by <> me` in the UPDATE |
| Approver tries to edit a submitted PO | **403** | `po_service.update_po` (owner check) |
| Creator opens/edits/submits **someone else's** PO by id | **404** | `po_service._can_see` via `get_po` |
| Approve/reject a PO that isn't SUBMITTED (second approve) | **409** | `po_service._decide` |
| Edit a SUBMITTED/APPROVED PO | **409** | `po_service.update_po` |
| Duplicate PO number | **409** | DB `UNIQUE(po_number)` → `po_service._duplicate_error` |
| Reject with empty reason; invalid number/date; checks failing on submit | **400** | `reject_po`, `checks.clean_payload`, `submit_po` |

**Why 404 for another creator's PO:** a 403 would confirm that PO id exists; 404 tells a creator nothing about other
people's POs. Approvers see others' POs only once submitted — never their drafts.

**Atomic approve:** `UPDATE purchase_orders SET status='APPROVED' … WHERE id=%s AND status='SUBMITTED' AND created_by <> %s RETURNING id`.
Two clicks at once: only one row update matches; the other gets 409. The history insert is in the same transaction.

**Append-only history:** no update/delete endpoint exists, and a Postgres trigger raises an error on any `UPDATE` or
`DELETE` of `po_history` (`sql/schema.sql`). Times are the DB server's `now()`, not the browser's.

## Readable vs unreadable PDFs, and OCR

`extract.extract_po` checks whether the text *makes sense*, not just how much there is:

1. **Is there a text layer?** Fewer than 30 characters → scan/photo.
2. **Is the text real?** Share of normal characters (letters, digits, ₹, punctuation) must be ≥ 90 % **and** at least
   3 PO keywords (PURCHASE, ORDER, TOTAL, DATE, QTY, VENDOR/SUPPLIER, PRICE/RATE, AMOUNT) must appear. Sample 4 has
   plenty of text, but it's `×¸÷ ¿«°×¦¶…` (a font with a broken character map) → far below 90 %, no keywords.

If the text layer passes, it's parsed directly (`extraction_method = text_layer`). If not, the user gets the
manual-entry message — or, with `OCR_ENABLED=true`, **OCR** (`app/ocr.py`, `app/ocr_worker.py`):

- **How:** render the page to a grayscale image (pypdfium2, 100 DPI) → **RapidOCR** (PP-OCRv4 detection +
  recognition on onnxruntime, pip-installable, runs on our own server — supplier documents never leave it) → text
  boxes with positions and confidence → **deskew** (median slope of the boxes is removed; a 1.2° tilt shifts a row
  ~10 pt, enough to break the table) → the **same parser and the same server checks** as the text layer. Labels
  tolerate OCR's missing spaces (`Purchase OrderNo.`), names are re-spaced (`GreenLeafNaturals`), and a label found
  alone takes the value printed under it (sample 4's boxed template). The user sees method "OCR", a warning to
  check every value, and the words OCR was unsure about (confidence < 0.90).
- **Safe by design:** a child process, one at a time, 90 s limit, started *after* the upload has returned; the page
  shows "Reading… " and refreshes itself. If the user saves first, their values win and the late result is
  discarded. Any failure → manual entry.
- **Why it's off live:** the first version ran OCR inside the request — on Render's shared CPU it took 23 s (the
  browser got a 502 from Render's proxy) and Render then emailed that the instance exceeded 512 MB (app ~95 MB +
  OCR child ~335 MB). I moved it to the background and made it opt-in: a restart during a review is worse than manual
  entry for scans. Measured since: OCR-ing the page in horizontal strips with the detector's upscaling disabled cuts
  the peak to ~190 MB (100 DPI) / ~220 MB (150 DPI) with the same result on sample 4 — the next step to turn it on
  for the free tier.

**Where OCR fails:** look-alikes (`0/O`, `1/l/I`, `5/S`, `8/B`), `₹` read as `2` (₹120 → 2120), lost decimal points
(245.50 → 24550), merged/split words, faint or handwritten text, stamps over numbers, tilts above 5° (deskew is
skipped rather than guessed), small print at 100 DPI. Nearly every numeric misread breaks qty × price = line total or
the PO total, so the checks highlight it for the human — OCR output is never trusted more than a text layer.

## Finding a failure: health check, logs, config

What I'd do for "Approve is failing and 12 POs are due by noon" — and what actually happened while deploying this:

1. **`/health`** — is the app up *and* the database reachable? A 503 logs the real cause on the same line
   (`| cause: password authentication failed / ECIRCUITBREAKER / timeout [host=… port=… user=…]`, never the password).
2. **Logs** (Render → Logs): every request has one line with a request id (`rid=…`), status and time; refusals log the
   rule (`refused POST /api/pos/7/approve -> 409: This PO is APPROVED…`), crashes log a stack trace under the same
   `rid` the user saw in the friendly message. Search the user's `ref` id, or `refused` / `ERROR`.
3. **Config** (Render → Environment): compare names with `.env.example`. Real incidents today: `DATABASE_URL` missing
   the password (health 503, then Supabase's pooler blocked us for repeated failed logins — the app now backs off);
   wrong storage key (`storage upload rejected … Invalid Compact JWS` → uploads refused cleanly, no half-saved PO).
4. If Approve itself returns 403/409 for everyone, it's a rule doing its job (wrong role, own PO, already decided) —
   the log line says which.

## Messy input handled

- Money: `₹1,24,500.00`, `Rs. 124500`, `INR 1,24,500`, `124,500`, `1,24,500/-` → the same `Decimal`. Money is
  `NUMERIC(14,2)` in the DB, never float.
- Dates (day-month-year): `15-11-2026`, `15/11/2026`, `15.11.2026`, `15 Nov 2026`, `15-Nov-2026`, ISO. Stored as ISO,
  shown as DD-MM-YYYY.
- Labels: `PO Number`, `PO No.`, `P.O. #`, `Purchase Order No.`, `Order No.`; `PO Date`, `Order Date`; `Vendor`,
  `Supplier`; `PO TOTAL`, `Grand Total`, `Total Amount` (a `Sub Total` line is ignored).
- Descriptions wrapping onto a second line; an optional `Sr.` column; currency written as a separate word.
- PO numbers are normalised (trimmed, upper-case) before the unique check, so `po-2026-001 ` is a duplicate too.

## Run locally

```bash
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # fill in DATABASE_URL, JWT_SECRET, SUPABASE_URL, SUPABASE_SERVICE_KEY (OCR_ENABLED optional)
# once, in the Supabase SQL editor (or psql): run sql/schema.sql, then sql/seed_users.sql
uvicorn app.main:app --reload
# tests (needs the app running against a fresh DB with the seed users):
pip install pytest && BASE_URL=http://localhost:8000 SAMPLES=path/to/samples pytest -q tests/
```

Deploy: Render web service from this repo, build `pip install -r requirements.txt`, start
`uvicorn app.main:app --host 0.0.0.0 --port $PORT`, health check path `/health`, env vars as in `.env.example`
(`render.yaml` describes the same). `DATABASE_URL` must be Supabase's **Session pooler** string: Render has no IPv6,
and Supabase's direct host is IPv6-only.

## Key decisions and libraries

- **FastAPI + Jinja2 templates + a little vanilla JS**, one service: no CORS, one deploy, nothing to build.
  No starter template or UI library.
- **psycopg 3 with plain parameterised SQL** (no ORM): every rule-bearing query is visible, e.g. the conditional
  approve. `psycopg_pool` for connections, `prepare_threshold=None` so a pgbouncer pooler is also safe.
- **bcrypt** directly (passlib is unmaintained). **PyJWT** session in an `httpOnly`, `SameSite=Lax`, `Secure` cookie;
  the same token works as `Authorization: Bearer` for API testing. The user is reloaded from the DB on every request,
  so role changes apply immediately.
- **pdfplumber** for word positions (needed for line items and wrapped descriptions); **RapidOCR** (onnxruntime) for
  the OCR fallback. No LLM / cloud OCR: supplier documents never leave our server, and the result is explainable.
- **Supabase Storage via its REST API** with the service key on the server only; RLS is enabled with no policies, so
  Supabase's public REST API can't read our tables.
- Duplicate check is the **database's UNIQUE constraint**, not an app-level lookup (no race between two uploads).
- Tests (39, all passing): `tests/test_rules.py` — 14 end-to-end tests over HTTP for every permission rule, the
  checks, all four samples and OCR-vs-user-edit; `tests/test_extract.py` — 25 offline tests for money/date parsing,
  the checks, every sample PDF, a second PO template and a simulated tilted scan (`scripts/make_test_pdfs.py`).

## Known limitations / next steps

- OCR is off on the live free instance (memory); scans are entered by hand there. Parser tuned on the given template
  families; a very different layout may need manual fixes — the checks still catch wrong numbers.
- If the DB commit fails *after* the storage upload succeeded, an orphan PDF can remain in the bucket (harmless;
  a nightly cleanup would remove it).
- Replacing the PDF on an existing draft isn't supported (create a new PO instead).
- No password reset / user admin UI (users are seeded by SQL). No rate limiting on login.
- Next: strip-based OCR (measured ~190 MB) switched on live, email notification to approvers, CSV export for Finance, vendor master data
  to catch misspelt vendor names.
- **Free-tier note:** Supabase pauses a project after ~7 days without activity — resume it from the Supabase
  dashboard (Project → Restore); Render sleeps after 15 min idle and wakes on the next request.

## AI usage

Built in one Claude (Claude Code) session; the unedited export is in [`/ai-session/`](ai-session/) and the share
link is below. No inline autocomplete was used.
Share link: _TO ADD_
