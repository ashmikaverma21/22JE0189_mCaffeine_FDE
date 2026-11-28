"""Every PO rule lives here. Routes (API and pages) only call these functions, so the rules hold
for the browser, curl and Postman alike.

Status flow:
    DRAFT --submit--> SUBMITTED --approve--> APPROVED (final)
                          |
                          +--reject(reason)--> REJECTED --creator edits + resubmits--> SUBMITTED

Status codes:
    401  not logged in                                (auth.current_user)
    403  logged in but the role/ownership forbids it  (not an Approver; deciding your own PO; editing as non-owner)
    404  PO doesn't exist OR you aren't allowed to see it (a Creator opening someone else's PO). We return 404,
         not 403, so a creator can't learn which PO ids/numbers exist by probing.
    409  the PO isn't in a state that allows the action (second approve, edit after submit, duplicate PO number)
    400  bad input (empty rejection reason, invalid number/date, checks failing on submit)
"""
import logging

from psycopg import errors as pg_errors

from app import db, storage
from app.auth import User, require_approver, require_creator
from app.checks import clean_payload, run_checks
from app.errors import AppError, bad_request, conflict, forbidden, not_found

log = logging.getLogger("po")
EDITABLE = ("DRAFT", "REJECTED")


# ---------- visibility ----------

def _can_see(user: User, po: dict) -> bool:
    if po["created_by"] == user.id:
        return True                       # your own PO, any status
    if user.is_approver and po["status"] != "DRAFT":
        return True                       # approvers see others' POs once submitted (never their drafts)
    return False


def can_edit(user: User, po: dict) -> bool:
    return user.is_creator and po["created_by"] == user.id and po["status"] in EDITABLE


def can_decide(user: User, po: dict) -> bool:
    return user.is_approver and po["created_by"] != user.id and po["status"] == "SUBMITTED"


def can_submit(user: User, po: dict) -> bool:
    return can_edit(user, po)


# ---------- reads ----------

_PO_SELECT = """
    SELECT p.*, c.username AS creator_username, c.full_name AS creator_name,
           d.username AS decided_by_username
    FROM purchase_orders p
    JOIN users c ON c.id = p.created_by
    LEFT JOIN users d ON d.id = p.decided_by
"""


def list_pos(user: User) -> list[dict]:
    """Creators: only their own POs. Approvers: their own + every non-draft PO from anyone."""
    with db.get_conn() as conn:
        if user.is_approver:
            sql = _PO_SELECT + " WHERE p.created_by = %s OR p.status <> 'DRAFT' ORDER BY p.updated_at DESC"
        else:
            sql = _PO_SELECT + " WHERE p.created_by = %s ORDER BY p.updated_at DESC"
        return conn.execute(sql, (user.id,)).fetchall()


def get_po(user: User, po_id: int, conn=None) -> dict:
    """The PO with its lines and history, or 404 if it doesn't exist or the user may not see it."""
    def _load(c):
        po = c.execute(_PO_SELECT + " WHERE p.id = %s", (po_id,)).fetchone()
        if po is None or not _can_see(user, po):
            raise not_found()
        po["line_items"] = c.execute(
            "SELECT sku, description, quantity, unit_price, line_total FROM line_items "
            "WHERE po_id = %s ORDER BY line_no", (po_id,)).fetchall()
        po["history"] = c.execute(
            "SELECT h.*, u.username, u.full_name FROM po_history h JOIN users u ON u.id = h.actor_id "
            "WHERE h.po_id = %s ORDER BY h.created_at, h.id", (po_id,)).fetchall()
        return po

    if conn is not None:
        return _load(conn)
    with db.get_conn() as c:
        return _load(c)


def check_report(po: dict) -> dict:
    return run_checks(po)


# ---------- writes ----------

def _history(conn, po_id: int, user: User, action: str, frm: str | None, to: str | None, remark: str | None = None):
    conn.execute(
        "INSERT INTO po_history (po_id, actor_id, action, from_status, to_status, remark) VALUES (%s,%s,%s,%s,%s,%s)",
        (po_id, user.id, action, frm, to, remark))
    log.info("history po=%s user=%s action=%s %s->%s", po_id, user.username, action, frm, to)


def _duplicate_error(po_number: str | None) -> AppError:
    # Says the number exists — never whose PO it is or what's in it.
    return conflict(f"PO number {po_number} already exists. Check whether this PO was already entered.",
                    {"field_errors": {"po_number": "This PO number already exists."}})


def _write_lines(conn, po_id: int, lines: list[dict]):
    conn.execute("DELETE FROM line_items WHERE po_id = %s", (po_id,))
    for i, ln in enumerate(lines, start=1):
        conn.execute(
            "INSERT INTO line_items (po_id, line_no, sku, description, quantity, unit_price, line_total) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s)",
            (po_id, i, ln.get("sku"), ln.get("description"), ln.get("quantity"), ln.get("unit_price"),
             ln.get("line_total")))


def create_po(user: User, raw: dict, *, pdf_bytes: bytes | None = None, pdf_filename: str | None = None,
              extraction_method: str = "manual", extraction_note: str | None = None) -> int:
    """Create a DRAFT owned by `user`. If a PDF is given it goes to the private bucket in the same unit of work:
    the DB insert happens first (so a duplicate PO number is refused before anything is uploaded), then the
    upload; if the upload fails the transaction rolls back and no PO row is left behind."""
    require_creator(user)
    clean, fmt_errors = clean_payload(raw)
    if fmt_errors:
        # Extracted values that don't parse are dropped instead of failing the upload; the form shows them empty.
        for key in fmt_errors:
            if "." not in key:
                clean[key] = None
    key = storage.new_key(user.id) if pdf_bytes else None
    try:
        with db.get_conn() as conn:
            row = conn.execute(
                "INSERT INTO purchase_orders (po_number, po_date, vendor_name, document_total, created_by, "
                "pdf_path, pdf_filename, extraction_method, extraction_note) "
                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (clean["po_number"], clean["po_date"], clean["vendor_name"], clean["document_total"], user.id,
                 key, pdf_filename, extraction_method, extraction_note)).fetchone()
            po_id = row["id"]
            _write_lines(conn, po_id, clean["line_items"])
            how = {"text_layer": "read from PDF text", "manual": "manual entry", "ocr": "read with OCR"}[extraction_method]
            _history(conn, po_id, user, "CREATE", None, "DRAFT", f"Created as draft ({how})")
            if pdf_bytes:
                storage.upload_pdf(key, pdf_bytes)   # inside the transaction: failure -> rollback
    except pg_errors.UniqueViolation:
        raise _duplicate_error(clean["po_number"])
    except storage.StorageError as e:
        raise AppError(502, f"{e} The PO was not saved; please try again.")
    return po_id


def update_po(user: User, po_id: int, raw: dict) -> dict:
    """Creator edits their own PO while DRAFT or REJECTED. Format errors refuse the save."""
    require_creator(user)
    clean, fmt_errors = clean_payload(raw)
    if fmt_errors:
        raise bad_request("Some values aren't valid. Fix the highlighted fields.", {"field_errors": fmt_errors})
    try:
        with db.get_conn() as conn:
            po = get_po(user, po_id, conn)                       # 404 if not visible
            if po["created_by"] != user.id:
                raise forbidden("Only the PO's creator can edit it.")
            if po["status"] not in EDITABLE:
                raise conflict(f"This PO is {po['status']} and locked. It can only be edited while DRAFT or REJECTED.")
            # Conditional update: protects against a submit happening between our read and this write.
            row = conn.execute(
                "UPDATE purchase_orders SET po_number=%s, po_date=%s, vendor_name=%s, document_total=%s, "
                # A save while OCR is still running wins: the pending OCR result is then discarded.
                "extraction_note = CASE WHEN extraction_note=%s THEN %s ELSE extraction_note END, "
                "updated_at=now() WHERE id=%s AND created_by=%s AND status IN ('DRAFT','REJECTED') RETURNING id",
                (clean["po_number"], clean["po_date"], clean["vendor_name"], clean["document_total"],
                 OCR_PENDING, "Entered by hand (saved before OCR finished).", po_id, user.id)).fetchone()
            if row is None:
                raise conflict("This PO changed while you were editing. Reload the page.")
            _write_lines(conn, po_id, clean["line_items"])
    except pg_errors.UniqueViolation:
        raise _duplicate_error(clean["po_number"])
    return run_checks(clean)


def submit_po(user: User, po_id: int) -> None:
    """DRAFT -> SUBMITTED, or REJECTED -> SUBMITTED (resubmit). Checks run again here, on the stored data."""
    require_creator(user)
    with db.get_conn() as conn:
        po = get_po(user, po_id, conn)
        if po["created_by"] != user.id:
            raise forbidden("Only the PO's creator can submit it.")
        if po["status"] not in EDITABLE:
            raise conflict(f"This PO is already {po['status']}.")
        report = run_checks(po)
        if not report["ok"]:
            raise bad_request("This PO can't be submitted until the highlighted problems are fixed.",
                              {"field_errors": report["field_errors"], "checks": report["checks"]})
        action = "RESUBMIT" if po["status"] == "REJECTED" else "SUBMIT"
        row = conn.execute(
            "UPDATE purchase_orders SET status='SUBMITTED', rejection_reason=NULL, decided_by=NULL, decided_at=NULL, "
            "updated_at=now() WHERE id=%s AND created_by=%s AND status IN ('DRAFT','REJECTED') RETURNING id",
            (po_id, user.id)).fetchone()
        if row is None:
            raise conflict("This PO was already submitted.")
        _history(conn, po_id, user, action, po["status"], "SUBMITTED")


def _decide(user: User, po_id: int, new_status: str, reason: str | None) -> None:
    require_approver(user)                                     # 403: not an Approver
    with db.get_conn() as conn:
        po = get_po(user, po_id, conn)                         # 404: not visible (e.g. someone's draft)
        if po["created_by"] == user.id:
            raise forbidden("You can't approve or reject a PO you created.")   # 403, whatever your roles
        if po["status"] != "SUBMITTED":
            raise conflict(f"This PO is {po['status']}. Only SUBMITTED POs can be approved or rejected.")
        # Atomic: only one of two simultaneous clicks can match status='SUBMITTED'.
        row = conn.execute(
            "UPDATE purchase_orders SET status=%s, rejection_reason=%s, decided_by=%s, decided_at=now(), "
            "updated_at=now() WHERE id=%s AND status='SUBMITTED' AND created_by <> %s RETURNING id",
            (new_status, reason if new_status == "REJECTED" else None, user.id, po_id, user.id)).fetchone()
        if row is None:
            raise conflict("This PO was already decided by someone else. Reload the page.")
        _history(conn, po_id, user, "APPROVE" if new_status == "APPROVED" else "REJECT",
                 "SUBMITTED", new_status, reason)


def approve_po(user: User, po_id: int, remark: str | None = None) -> None:
    _decide(user, po_id, "APPROVED", (remark or "").strip() or None)


def reject_po(user: User, po_id: int, reason: str | None) -> None:
    reason = (reason or "").strip()
    if not reason:
        raise bad_request("A rejection needs a reason, so the creator knows what to fix.",
                          {"field_errors": {"reason": "Reason is required."}})
    _decide(user, po_id, "REJECTED", reason[:1000])


def pdf_link(user: User, po_id: int) -> str:
    po = get_po(user, po_id)            # same visibility rule as the PO itself
    if not po["pdf_path"]:
        raise not_found("This PO has no PDF attached.")
    try:
        return storage.signed_url(po["pdf_path"])
    except storage.StorageError as e:
        raise AppError(502, str(e))


# ---------- background OCR ----------

OCR_PENDING = "Reading the scanned page with OCR… this takes up to a minute on the free server. The form fills in by itself."


def start_background_ocr(po_id: int, data: bytes, why: str) -> None:
    """OCR takes ~25 s on Render's free CPU, longer than its proxy waits, so the upload returns at once and this
    thread fills the draft in afterwards."""
    import threading
    threading.Thread(target=_fill_from_ocr, args=(po_id, data, why), daemon=True, name=f"ocr-po-{po_id}").start()


def _fill_from_ocr(po_id: int, data: bytes, why: str) -> None:
    from app.extract import extract_with_ocr, to_raw_payload

    try:
        ex = extract_with_ocr(data, why)
        with db.get_conn() as conn:
            if not ex.readable:
                conn.execute("UPDATE purchase_orders SET extraction_note=%s WHERE id=%s AND extraction_note=%s",
                             (ex.reason, po_id, OCR_PENDING))
                return
            clean, fmt = clean_payload(to_raw_payload(ex))
            for key in fmt:
                if "." not in key:
                    clean[key] = None
            note = ex.reason + ("" if not ex.warnings else " " + " ".join(ex.warnings))
            try:
                with conn.transaction():
                    # Only fill a draft nobody has touched yet: never overwrite what a user typed meanwhile.
                    row = conn.execute(
                        "UPDATE purchase_orders SET po_number=%s, po_date=%s, vendor_name=%s, document_total=%s, "
                        "extraction_method='ocr', extraction_note=%s, updated_at=now() "
                        "WHERE id=%s AND status='DRAFT' AND extraction_note=%s RETURNING id",
                        (clean["po_number"], clean["po_date"], clean["vendor_name"], clean["document_total"],
                         note, po_id, OCR_PENDING)).fetchone()
                    if row is None:
                        log.info("ocr result for po=%s discarded: draft already edited", po_id)
                        return
                    _write_lines(conn, po_id, clean["line_items"])
            except pg_errors.UniqueViolation:
                conn.execute(
                    "UPDATE purchase_orders SET extraction_note=%s WHERE id=%s AND extraction_note=%s",
                    (f"OCR read PO number {clean['po_number']}, which already exists. Check whether this PO was "
                     "already entered; if it's a different PO, enter the details by hand.", po_id, OCR_PENDING))
                return
        log.info("ocr filled po=%s number=%s lines=%d", po_id, clean["po_number"], len(clean["line_items"]))
    except Exception:  # noqa: BLE001 - background job: log, and leave the draft for manual entry
        log.exception("background ocr failed for po=%s", po_id)
        try:
            with db.get_conn() as conn:
                conn.execute("UPDATE purchase_orders SET extraction_note=%s WHERE id=%s AND extraction_note=%s",
                             ("OCR failed on the server. Please enter the details by hand.", po_id, OCR_PENDING))
        except Exception:  # noqa: BLE001
            pass
