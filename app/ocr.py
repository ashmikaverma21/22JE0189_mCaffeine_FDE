"""Run OCR in a child process (app/ocr_worker.py) with a time limit and one-at-a-time lock.

Returns words in the same shape pdfplumber gives, or None with a reason. Any failure (library not installed,
out of memory, timeout) means "no OCR" and the user enters the PO by hand, exactly as before OCR existed.
"""
import json
import logging
import os
import subprocess
import sys
import threading
import time

log = logging.getLogger("ocr")
_lock = threading.Lock()          # one OCR at a time: two ~330 MB children would exceed the 512 MB free tier
TIMEOUT_SECONDS = 90


def enabled() -> bool:
    # Off unless asked for: on Render's free 512 MB instance the OCR child pushed the instance over its memory
    # limit (Render restarted it), so the live site uses manual entry for unreadable PDFs. Turn on where the
    # machine has >= 1 GB of RAM.
    return os.environ.get("OCR_ENABLED", "false").lower() in ("1", "true", "yes")


def run_ocr(data: bytes) -> tuple[list[dict] | None, str]:
    if not enabled():
        return None, "OCR is turned off"
    if not _lock.acquire(timeout=60):
        return None, "OCR is busy with another file"
    try:
        start = time.perf_counter()
        proc = subprocess.run([sys.executable, "-m", "app.ocr_worker"], input=data, capture_output=True,
                              timeout=TIMEOUT_SECONDS, cwd=os.path.dirname(os.path.dirname(__file__)))
        secs = time.perf_counter() - start
        if proc.returncode != 0:
            err = proc.stderr.decode(errors="replace").strip().splitlines()[-1:] or ["killed"]
            log.error("ocr worker failed rc=%s after %.1fs: %s", proc.returncode, secs, err[0][:300])
            return None, "OCR failed on the server"
        words = json.loads(proc.stdout)["words"]
        log.info("ocr ok words=%d secs=%.1f", len(words), secs)
        return words, ""
    except subprocess.TimeoutExpired:
        log.error("ocr worker timed out after %ss", TIMEOUT_SECONDS)
        return None, "OCR took too long"
    except Exception as e:  # noqa: BLE001 - OCR must never break an upload
        log.exception("ocr error: %s", e)
        return None, "OCR failed on the server"
    finally:
        _lock.release()
