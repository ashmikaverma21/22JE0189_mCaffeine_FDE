import logging
import time
import uuid
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from app import db
from app.config import get_settings
from app.logging_setup import setup_logging

setup_logging(get_settings().log_level)
log = logging.getLogger("app")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.open_pool()
    yield
    db.close_pool()


app = FastAPI(title="PEP Brands PO Tool", lifespan=lifespan)


@app.middleware("http")
async def request_log(request: Request, call_next):
    """One log line per request + a request id, so a user's error can be found in the logs."""
    rid = uuid.uuid4().hex[:8]
    request.state.request_id = rid
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        # Full stack trace goes to the logs only; the user gets a friendly message + ref id.
        log.exception("unhandled error rid=%s %s %s", rid, request.method, request.url.path)
        return JSONResponse(
            {"detail": f"Something went wrong on our side. Please try again (ref {rid})."},
            status_code=500,
        )
    ms = (time.perf_counter() - start) * 1000
    log.info("rid=%s %s %s -> %s (%.0f ms)", rid, request.method, request.url.path, response.status_code, ms)
    response.headers["X-Request-ID"] = rid
    return response


@app.get("/health")
def health():
    """OK only when the app is up AND the database answers. 503 otherwise."""
    try:
        db.ping()
        return {"status": "ok", "database": "ok"}
    except Exception as e:
        log.error("health check failed: database unreachable: %s", e)
        return JSONResponse({"status": "error", "database": "unreachable"}, status_code=503)


@app.get("/")
def root():
    return {"app": "PEP Brands PO Tool", "health": "/health"}
