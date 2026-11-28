"""JSON API. Every route needs a logged-in user (current_user -> 401) and delegates the rules to po_service."""
import logging
from datetime import date, datetime
from decimal import Decimal

from fastapi import APIRouter, Depends, File, Request, Response, UploadFile
from fastapi.responses import RedirectResponse
from pydantic import BaseModel

from app import ocr, po_service
from app.auth import COOKIE_NAME, User, authenticate, create_token, current_user
from app.config import get_settings
from app.errors import AppError, bad_request, unauthorized
from app.extract import MAX_BYTES, extract_po, to_raw_payload

log = logging.getLogger("api")
router = APIRouter(prefix="/api")


def jsonable(obj):
    if isinstance(obj, Decimal):
        return str(obj)
    if isinstance(obj, (date, datetime)):
        return obj.isoformat()
    if isinstance(obj, dict):
        return {k: jsonable(v) for k, v in obj.items() if k != "password_hash"}
    if isinstance(obj, list):
        return [jsonable(v) for v in obj]
    return obj


def set_login_cookie(response: Response, token: str) -> None:
    s = get_settings()
    response.set_cookie(COOKIE_NAME, token, httponly=True, secure=s.cookie_secure, samesite="lax",
                        max_age=s.jwt_expiry_minutes * 60, path="/")


# ---------- auth ----------

class LoginIn(BaseModel):
    username: str
    password: str


@router.post("/auth/login")
def login(body: LoginIn, response: Response):
    user = authenticate(body.username, body.password)
    if user is None:
        log.info("login failed username=%s", body.username[:50])
        raise unauthorized("Wrong username or password.")
    token = create_token(user)
    set_login_cookie(response, token)
    log.info("login ok username=%s", user.username)
    return {"token": token, "user": user.__dict__ | {"roles": user.roles}}


@router.post("/auth/logout")
def logout(response: Response):
    response.delete_cookie(COOKIE_NAME, path="/")
    return {"ok": True}


@router.get("/me")
def me(user: User = Depends(current_user)):
    return user.__dict__ | {"roles": user.roles}


# ---------- POs ----------

@router.get("/pos")
def list_pos(user: User = Depends(current_user)):
    return jsonable(po_service.list_pos(user))


@router.get("/pos/{po_id}")
def get_po(po_id: int, user: User = Depends(current_user)):
    po = po_service.get_po(user, po_id)
    return jsonable(po | {"checks": po_service.check_report(po),
                          "can_edit": po_service.can_edit(user, po),
                          "can_decide": po_service.can_decide(user, po)})


@router.post("/pos", status_code=201)
async def create_manual(request: Request, user: User = Depends(current_user)):
    """Create a DRAFT from typed-in values (manual entry / sample data)."""
    raw = await _json_body(request)
    po_id = po_service.create_po(user, raw)
    return {"id": po_id}


@router.post("/pos/upload", status_code=201)
async def upload(file: UploadFile = File(...), user: User = Depends(current_user)):
    """Upload a PO PDF (max 5 MB): read it, store the original in the private bucket, create a DRAFT."""
    data = await file.read(MAX_BYTES + 1)
    if len(data) > MAX_BYTES:
        raise bad_request("That file is larger than 5 MB. Please upload a smaller PDF.")
    if not data.startswith(b"%PDF-"):
        raise bad_request("That file isn't a PDF. Please upload the PO as a PDF.")
    ex = extract_po(data, allow_ocr=False)          # text layer only: fast
    log.info("upload user=%s file=%s bytes=%d readable=%s lines=%d", user.username, file.filename, len(data),
             ex.readable, len(ex.line_items))
    ocr_later = not ex.readable and ocr.enabled()
    note = po_service.OCR_PENDING if ocr_later else " ".join([ex.reason] + ex.warnings)
    po_id = po_service.create_po(user, to_raw_payload(ex) if ex.readable else {},
                                 pdf_bytes=data, pdf_filename=(file.filename or "po.pdf")[:200],
                                 extraction_method=ex.method, extraction_note=note)
    if ocr_later:
        # The draft and the original PDF are saved; OCR fills the form in the background (see po_service).
        po_service.start_background_ocr(po_id, data, ex.why or "The PDF has no usable text")
    return {"id": po_id, "readable": ex.readable, "ocr_pending": ocr_later, "extraction_method": ex.method,
            "message": note, "warnings": ex.warnings}


@router.put("/pos/{po_id}")
async def update(po_id: int, request: Request, user: User = Depends(current_user)):
    raw = await _json_body(request)
    report = po_service.update_po(user, po_id, raw)
    return jsonable({"ok": True, "checks": report})


@router.post("/pos/{po_id}/submit")
def submit(po_id: int, user: User = Depends(current_user)):
    po_service.submit_po(user, po_id)
    return {"ok": True, "status": "SUBMITTED"}


class DecisionIn(BaseModel):
    reason: str | None = None
    remark: str | None = None


@router.post("/pos/{po_id}/approve")
def approve(po_id: int, body: DecisionIn | None = None, user: User = Depends(current_user)):
    po_service.approve_po(user, po_id, body.remark if body else None)
    return {"ok": True, "status": "APPROVED"}


@router.post("/pos/{po_id}/reject")
def reject(po_id: int, body: DecisionIn | None = None, user: User = Depends(current_user)):
    po_service.reject_po(user, po_id, body.reason if body else None)
    return {"ok": True, "status": "REJECTED"}


@router.get("/pos/{po_id}/history")
def history(po_id: int, user: User = Depends(current_user)):
    return jsonable(po_service.get_po(user, po_id)["history"])


@router.get("/pos/{po_id}/pdf")
def pdf(po_id: int, user: User = Depends(current_user)):
    """Redirect to a 5-minute signed link for the original PDF (private bucket)."""
    return RedirectResponse(po_service.pdf_link(user, po_id), status_code=302)


async def _json_body(request: Request) -> dict:
    try:
        body = await request.json()
    except Exception:
        raise bad_request("Send the PO as JSON.")
    if not isinstance(body, dict):
        raise bad_request("Send the PO as a JSON object.")
    return body


__all__ = ["router", "jsonable", "set_login_cookie", "AppError"]
