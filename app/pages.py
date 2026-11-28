"""Server-rendered pages. They read through the same po_service functions as the API, so a page can never
show more than the API would. All changes are made by the page's JavaScript calling the JSON API."""
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.templating import Jinja2Templates

from app import po_service
from app.api import set_login_cookie
from app.auth import COOKIE_NAME, authenticate, create_token, user_from_request
from app.parsing import fmt_date, fmt_inr, fmt_plain, fmt_qty

router = APIRouter()
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.filters.update(inr=fmt_inr, ddmmyyyy=fmt_date, plain=fmt_plain, qty=fmt_qty)
IST = ZoneInfo("Asia/Kolkata")
templates.env.filters["dt"] = lambda d: d.astimezone(IST).strftime("%d-%m-%Y %H:%M IST") if d else ""


def _login_redirect():
    return RedirectResponse("/login", status_code=303)


@router.get("/", include_in_schema=False)
def home(request: Request):
    return RedirectResponse("/pos" if user_from_request(request) else "/login", status_code=303)


@router.get("/login", response_class=HTMLResponse, include_in_schema=False)
def login_page(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@router.post("/login", include_in_schema=False)
def login_form(request: Request, username: str = Form(""), password: str = Form("")):
    user = authenticate(username, password)
    if user is None:
        return templates.TemplateResponse(request, "login.html",
                                          {"error": "Wrong username or password.", "username": username},
                                          status_code=401)
    resp = RedirectResponse("/pos", status_code=303)
    set_login_cookie(resp, create_token(user))
    return resp


@router.get("/logout", include_in_schema=False)
def logout():
    resp = _login_redirect()
    resp.delete_cookie(COOKIE_NAME, path="/")
    return resp


@router.get("/pos", response_class=HTMLResponse, include_in_schema=False)
def po_list(request: Request):
    user = user_from_request(request)
    if not user:
        return _login_redirect()
    pos = po_service.list_pos(user)
    waiting = [p for p in pos if p["status"] == "SUBMITTED" and p["created_by"] != user.id] if user.is_approver else []
    mine = [p for p in pos if p["created_by"] == user.id]
    others = [p for p in pos if p["created_by"] != user.id and p not in waiting]
    return templates.TemplateResponse(request, "list.html",
                                      {"user": user, "waiting": waiting, "mine": mine, "others": others})


@router.get("/pos/new", response_class=HTMLResponse, include_in_schema=False)
def po_new(request: Request):
    user = user_from_request(request)
    if not user:
        return _login_redirect()
    return templates.TemplateResponse(request, "new.html", {"user": user})


@router.get("/pos/{po_id}", response_class=HTMLResponse, include_in_schema=False)
def po_detail(request: Request, po_id: int):
    user = user_from_request(request)
    if not user:
        return _login_redirect()
    po = po_service.get_po(user, po_id)          # 404 page if not visible
    report = po_service.check_report(po)
    return templates.TemplateResponse(request, "po.html", {
        "user": user, "po": po, "report": report, "fe": report["field_errors"],
        "can_edit": po_service.can_edit(user, po), "can_decide": po_service.can_decide(user, po),
        "own_submitted": po["created_by"] == user.id and po["status"] == "SUBMITTED" and user.is_approver,
        "ocr_pending": po["extraction_note"] == po_service.OCR_PENDING and po["status"] == "DRAFT",
    })
