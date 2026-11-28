import logging
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.exceptions import HTTPException as StarletteHTTPException

from app import db
from app.config import get_settings
from app.errors import AppError
from app.logging_setup import setup_logging

setup_logging(get_settings().log_level)
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.open_pool()
    yield
    db.close_pool()


app = FastAPI(title="PEP Brands PO Tool", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

from app import api, pages  # noqa: E402  (after app exists)

app.include_router(api.router)
app.include_router(pages.router)


def _is_api(request: Request) -> bool:
    return request.url.path.startswith("/api/")


def _error_response(request: Request, status: int, message: str, extra: dict | None = None):
    """JSON for the API; a simple page for the browser. Never a stack trace."""
    if _is_api(request):
        return JSONResponse({"detail": message, **(extra or {})}, status_code=status)
    if status == 401:
        return RedirectResponse("/login", status_code=303)
    return pages.templates.TemplateResponse(request, "error.html",
                                            {"status": status, "message": message}, status_code=status)


@app.exception_handler(AppError)
async def app_error_handler(request: Request, exc: AppError):
    log.info("rid=%s refused %s %s -> %s: %s", getattr(request.state, "request_id", "-"),
             request.method, request.url.path, exc.status, exc.message)
    return _error_response(request, exc.status, exc.message, exc.extra)


@app.exception_handler(RequestValidationError)
async def validation_handler(request: Request, exc: RequestValidationError):
    log.info("bad request %s %s: %s", request.method, request.url.path, exc.errors()[:3])
    return _error_response(request, 400, "Some of the information sent was missing or in the wrong format.")


@app.exception_handler(StarletteHTTPException)
async def http_handler(request: Request, exc: StarletteHTTPException):
    msg = {404: "Page not found.", 405: "That action isn't allowed here."}.get(exc.status_code, str(exc.detail))
    return _error_response(request, exc.status_code, msg)


@app.exception_handler(Exception)
async def unhandled_handler(request: Request, exc: Exception):
    rid = getattr(request.state, "request_id", "-")
    log.exception("unhandled error rid=%s %s %s", rid, request.method, request.url.path)
    return _error_response(request, 500, f"Something went wrong on our side. Please try again (ref {rid}).")


@app.middleware("http")
async def request_log(request: Request, call_next):
    """One log line per request + a request id, so a user's error can be found in the logs."""
    rid = uuid.uuid4().hex[:8]
    request.state.request_id = rid
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        log.exception("unhandled error rid=%s %s %s", rid, request.method, request.url.path)
        return JSONResponse({"detail": f"Something went wrong on our side. Please try again (ref {rid})."},
                            status_code=500)
    ms = (time.perf_counter() - start) * 1000
    quiet = request.url.path.startswith("/static/") or (request.url.path == "/health" and response.status_code == 200)
    if not quiet:   # Render polls /health every few seconds; only failed checks are worth a log line
        log.info("rid=%s %s %s -> %s (%.0f ms)", rid, request.method, request.url.path, response.status_code, ms)
    response.headers["X-Request-ID"] = rid
    return response


@app.api_route("/health", methods=["GET", "HEAD"])
def health():
    """OK only when the app is up AND the database answers. 503 otherwise."""
    try:
        db.ping()
        return {"status": "ok", "database": "ok"}
    except Exception as e:
        log.error("health check failed: database unreachable: %s | cause: %s", e, db.diagnose())
        return JSONResponse({"status": "error", "database": "unreachable"}, status_code=503)
