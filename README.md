# PEP Brands — Purchase Order Tool

**Admission number:** 22JE0189  **Name:** _FULL NAME_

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
  - `sample_4_garbled.pdf` → text layer rejected as garbled → **on the live site:** "can't be read automatically",
    empty form for manual entry, PDF stored. **OCR (optional challenge) is built and tested** — with
    `OCR_ENABLED=true` it reads sample 4 fully (PO-2026-005, 22-11-2026, Green Leaf Naturals, 4 lines,
    Rs. 1,91,400.00, all checks pass) — but it is **switched off on the live free instance**: it worked there once,
    and Render then reported the instance had exceeded 512 MB. See "Readable vs unreadable PDFs, and OCR".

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
   line-item table. Unreadable → nothing is filled in, a clear message is saved instead.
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

If the text layer passes, it's parsed directly (`extraction_method = text_layer`). If not, **OCR** runs:

- **How:** the page is rendered to a grayscale image at 100 DPI (pypdfium2) and read by **RapidOCR** (PP-OCRv4
  detection + recognition models on onnxruntime, pip-installable, models bundled, runs on CPU on our own server —
  supplier documents never leave it). Each text box comes back with its position and a confidence score.
- **Deskew:** scans are tilted, so one printed row drifts in y. The median slope of the text boxes is measured and
  removed before rows are grouped (a 1.2° tilt shifts a row ~10 pt across the page — enough to break the table).
- **Same parser, same checks:** OCR words are converted to the same (text, x, y) shape as pdfplumber's, then go
  through the same header/table parser and the same server checks. The OCR text must also pass the readability gate.
  OCR drops spaces (`Purchase OrderNo.`, `GreenLeafNaturals`), so labels allow missing spaces and vendor/description
  are re-spaced. Sample 4's template prints values *under* their labels, so a label found alone takes the value
  directly below it in the same column.
- **Shown to the user:** method "OCR", a warning to check every value against the PDF, and the words OCR was
  unsure about (confidence < 0.90).
- **Runs off the request path:** OCR runs in a **child process** (`app/ocr_worker.py`), one at a time, with a 90 s
  limit, started in a background thread after the upload has already returned; the page shows "Reading the scanned
  page with OCR…" and refreshes itself when the draft is filled. If the user saves first, their values win and the
  late OCR result is discarded. Any failure → manual entry.
- **Why it's off on the live site (`OCR_ENABLED`, default `false`):** locally the child peaks at ~335 MB and the app
  at ~80 MB (2–3 s per page). On Render's free tier the first version ran OCR inside the upload request: it read
  sample 4 correctly but took 23 s on the shared CPU, the browser got a 502 from Render's proxy, and Render emailed
  that the instance exceeded its 512 MB memory limit. I moved OCR to the background (fixes the 502) and turned it off
  by default (fixes the memory risk): a restart during a review would be worse than manual entry for scans. On an
  instance with ≥ 1 GB RAM, set `OCR_ENABLED=true`.
- **Tested on:** sample 4 (garbled layer, different template) and `samples/test_scanned_sample1.pdf` — sample 1
  rasterised, tilted 1.2°, blurred and faded (no text layer at all). Both read completely and pass all checks.

**Where OCR fails / what it gets wrong:** look-alike characters (`0/O`, `1/l/I`, `5/S`, `8/B`), `₹` read as `2`
(₹120 → 2120), dropped decimal points (245.50 → 24550), merged or split words, faint or handwritten text, stamps over
numbers, tilts above 5° (deskew is skipped rather than guessed), 100 DPI is too low for small print on real scans
(the free tier's memory is the limit; 200 DPI needs ~640 MB). Almost every numeric misread breaks
qty × price = line total or the PO total, so the checks highlight it and the human fixes it — OCR output is never
trusted more than the text layer.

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
cp .env.example .env          # fill in DATABASE_URL, JWT_SECRET, SUPABASE_URL, SUPABASE_SERVICE_KEY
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
- Tests: `tests/test_rules.py` — 13 end-to-end tests over HTTP for every permission rule, the checks and all four
  samples; `tests/test_extract.py` — 25 offline tests for money/date parsing, the checks, every sample PDF, a second
  PO template and a simulated tilted scan (`scripts/make_test_pdfs.py` generates the extra PDFs).

## Known limitations / next steps

- OCR at 100 DPI (free-tier memory) and one page at a time; real phone photos with perspective or heavy shadows will
  often fall back to manual entry. Parser tuned on the given template families; a very different layout may need
  manual fixes — the checks still catch wrong numbers.
- If the DB commit fails *after* the storage upload succeeded, an orphan PDF can remain in the bucket (harmless;
  a nightly cleanup would remove it).
- Replacing the PDF on an existing draft isn't supported (create a new PO instead).
- No password reset / user admin UI (users are seeded by SQL). No rate limiting on login.
- Next: higher-DPI OCR on a paid instance, email notification to approvers, CSV export for Finance, vendor master data
  to catch misspelt vendor names.
- **Free-tier note:** Supabase pauses a project after ~7 days without activity — resume it from the Supabase
  dashboard (Project → Restore); Render sleeps after 15 min idle and wakes on the next request.

## AI usage

Built in one Claude (Claude Code) session; the unedited export is in [`/ai-session/`](ai-session/) and the share
link is below. No inline autocomplete was used.
Share link: _TO ADD_
