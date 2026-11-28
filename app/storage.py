"""Supabase Storage (private bucket) over its REST API. Only the server holds the service key.

Upload: PUT the PDF under a random key. Download: create a short-lived signed URL and redirect to it.
"""
import logging
import uuid

import httpx

from app.config import get_settings

log = logging.getLogger("storage")
SIGNED_URL_SECONDS = 300


class StorageError(Exception):
    pass


def _base_and_headers():
    s = get_settings()
    if not (s.supabase_url and s.supabase_service_key):
        raise StorageError("Storage is not configured (SUPABASE_URL / SUPABASE_SERVICE_KEY missing).")
    key = s.supabase_service_key.strip().strip('"').strip("'")
    headers = {"apikey": key}
    if key.startswith("eyJ"):
        # Legacy service_role key is a JWT and also goes in the Authorization header.
        # New-style sb_secret_ keys are not JWTs and must only be sent as `apikey`.
        headers["Authorization"] = f"Bearer {key}"
    elif not key.startswith("sb_secret_"):
        log.warning("SUPABASE_SERVICE_KEY doesn't look like a service_role (eyJ...) or secret (sb_secret_...) key")
    return s.supabase_url.rstrip("/") + "/storage/v1", s.storage_bucket, headers


def new_key(user_id: int) -> str:
    # Random name: the original filename is kept in the DB, never trusted as a storage path.
    return f"user-{user_id}/{uuid.uuid4().hex}.pdf"


def upload_pdf(key: str, data: bytes) -> None:
    base, bucket, headers = _base_and_headers()
    try:
        r = httpx.post(f"{base}/object/{bucket}/{key}", content=data, timeout=20,
                       headers={**headers, "Content-Type": "application/pdf", "x-upsert": "false"})
    except httpx.HTTPError as e:
        log.error("storage upload failed key=%s: %s", key, e)
        raise StorageError("Could not reach file storage.") from e
    if r.status_code >= 300:
        log.error("storage upload rejected key=%s status=%s body=%s", key, r.status_code, r.text[:300])
        raise StorageError("File storage refused the upload.")
    log.info("stored pdf key=%s bytes=%d", key, len(data))


def signed_url(key: str) -> str:
    base, bucket, headers = _base_and_headers()
    try:
        r = httpx.post(f"{base}/object/sign/{bucket}/{key}", json={"expiresIn": SIGNED_URL_SECONDS},
                       headers=headers, timeout=10)
    except httpx.HTTPError as e:
        log.error("signed url failed key=%s: %s", key, e)
        raise StorageError("Could not reach file storage.") from e
    if r.status_code >= 300:
        log.error("signed url rejected key=%s status=%s body=%s", key, r.status_code, r.text[:300])
        raise StorageError("Could not open the stored PDF.")
    path = r.json().get("signedURL") or r.json().get("signedUrl")
    return base + path if path.startswith("/") else path


def delete_pdf(key: str) -> None:
    """Best-effort cleanup if the DB write fails after the upload."""
    try:
        base, bucket, headers = _base_and_headers()
        httpx.request("DELETE", f"{base}/object/{bucket}", json={"prefixes": [key]}, headers=headers, timeout=10)
    except Exception as e:  # noqa: BLE001 - cleanup must never mask the original error
        log.warning("could not delete orphan pdf key=%s: %s", key, e)
