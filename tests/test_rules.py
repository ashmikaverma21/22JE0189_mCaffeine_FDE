"""End-to-end checks of every server rule, over plain HTTP (as curl/Postman would).

Run against a fresh database with the 4 seeded users:
    BASE_URL=http://localhost:8000 SAMPLES=/path/to/samples pytest -q tests/test_rules.py
"""
import os
import time
import uuid

import httpx
import pytest

BASE = os.environ.get("BASE_URL", "http://localhost:8000")
SAMPLES = os.environ.get("SAMPLES", "samples")
PW = "{}@Pep26"


def login(username: str) -> httpx.Client:
    c = httpx.Client(base_url=BASE, timeout=30)
    r = c.post("/api/auth/login", json={"username": username, "password": PW.format(username)})
    assert r.status_code == 200, r.text
    c.headers["Authorization"] = "Bearer " + r.json()["token"]
    c.cookies.clear()          # prove the Bearer token alone is enough
    return c


def good_po(number: str | None = None) -> dict:
    return {"po_number": number or f"PO-T-{uuid.uuid4().hex[:6]}", "po_date": "15/11/2026",
            "vendor_name": "ABC Industries", "document_total": "₹1,24,500.00",
            "line_items": [
                {"sku": "MC-001", "description": "Body Wash 200ml", "quantity": "500", "unit_price": "120", "line_total": "60,000"},
                {"sku": "MC-014", "description": "Coffee Face Scrub", "quantity": "300", "unit_price": "Rs. 95", "line_total": "INR 28,500"},
                {"sku": "HY-203", "description": "Sunscreen", "quantity": "200", "unit_price": "180.00", "line_total": "36000"}]}


def new_draft(c: httpx.Client, payload: dict | None = None) -> int:
    r = c.post("/api/pos", json={})
    assert r.status_code == 201, r.text
    po_id = r.json()["id"]
    r = c.put(f"/api/pos/{po_id}", json=payload or good_po())
    assert r.status_code == 200, r.text
    return po_id


@pytest.fixture(scope="module")
def users():
    return {u: login(u) for u in ("creator1", "creator2", "approver1", "lead1")}


def test_health():
    assert httpx.get(BASE + "/health").json() == {"status": "ok", "database": "ok"}


def test_wrong_password_is_401():
    r = httpx.post(BASE + "/api/auth/login", json={"username": "creator1", "password": "nope"})
    assert r.status_code == 401


def test_no_login_is_401():
    for method, path in (("GET", "/api/pos"), ("POST", "/api/pos"), ("POST", "/api/pos/1/approve"), ("GET", "/api/pos/1")):
        assert httpx.request(method, BASE + path).status_code == 401


def test_bad_token_is_401():
    assert httpx.get(BASE + "/api/pos", headers={"Authorization": "Bearer forged.token.here"}).status_code == 401


def test_full_flow_and_rules(users):
    c1, c2, ap, lead = users["creator1"], users["creator2"], users["approver1"], users["lead1"]
    po = new_draft(c1)

    # Rule 4: other creators can't see / edit / submit it (404 so they can't probe ids)
    assert c2.get(f"/api/pos/{po}").status_code == 404
    assert c2.put(f"/api/pos/{po}", json=good_po()).status_code == 404
    assert c2.post(f"/api/pos/{po}/submit").status_code == 404
    assert po not in [p["id"] for p in c2.get("/api/pos").json()]
    # Approvers don't see other people's drafts
    assert ap.get(f"/api/pos/{po}").status_code == 404

    # Rule 2: only Approvers decide (creator gets 403), even on a submitted PO
    assert c1.post(f"/api/pos/{po}/submit").status_code == 200
    assert c2.post(f"/api/pos/{po}/approve").status_code == 403
    # Locked after submit
    assert c1.put(f"/api/pos/{po}", json=good_po()).status_code == 409
    # Rule 7: approver sees it and can't edit it
    assert ap.get(f"/api/pos/{po}").status_code == 200
    assert ap.put(f"/api/pos/{po}", json=good_po()).status_code == 403

    # Rule 6: rejection needs a reason
    assert ap.post(f"/api/pos/{po}/reject", json={"reason": "   "}).status_code == 400
    assert ap.post(f"/api/pos/{po}/reject", json={}).status_code == 400
    r = ap.post(f"/api/pos/{po}/reject", json={"reason": "Rate for MC-014 is wrong"})
    assert r.status_code == 200
    # Can't decide twice
    assert ap.post(f"/api/pos/{po}/approve").status_code == 409

    # Resubmit the same PO after fixing it
    assert c1.put(f"/api/pos/{po}", json=good_po()).status_code == 200
    assert c1.post(f"/api/pos/{po}/submit").status_code == 200
    # Rule 5: approve once; the second approve is refused
    assert ap.post(f"/api/pos/{po}/approve", json={"remark": "ok"}).status_code == 200
    assert ap.post(f"/api/pos/{po}/approve").status_code == 409
    assert ap.post(f"/api/pos/{po}/reject", json={"reason": "x"}).status_code == 409
    assert c1.put(f"/api/pos/{po}", json=good_po()).status_code == 409        # APPROVED is final

    hist = [h["action"] for h in c1.get(f"/api/pos/{po}/history").json()]
    assert hist == ["CREATE", "SUBMIT", "REJECT", "RESUBMIT", "APPROVE"]
    # History has no edit/delete endpoints
    assert c1.delete(f"/api/pos/{po}/history").status_code in (404, 405)


def test_cannot_approve_own_po(users):
    lead, ap = users["lead1"], users["approver1"]
    po = new_draft(lead)
    assert lead.post(f"/api/pos/{po}/submit").status_code == 200
    # Rule 3: lead1 is an Approver but created this PO
    r = lead.post(f"/api/pos/{po}/approve")
    assert r.status_code == 403
    assert lead.post(f"/api/pos/{po}/reject", json={"reason": "self"}).status_code == 403
    # Another approver can
    assert ap.post(f"/api/pos/{po}/approve").status_code == 200


def test_lead_can_decide_others(users):
    c1, lead = users["creator1"], users["lead1"]
    po = new_draft(c1)
    c1.post(f"/api/pos/{po}/submit")
    assert lead.post(f"/api/pos/{po}/approve").status_code == 200


def test_approver_only_cannot_create(users):
    assert users["approver1"].post("/api/pos", json={}).status_code == 403


def test_submit_blocked_by_checks(users):
    c1 = users["creator1"]
    bad = good_po()
    bad["document_total"] = "1,42,500"                      # sample 2: lines = 1,24,500
    po = new_draft(c1, bad)
    r = c1.post(f"/api/pos/{po}/submit")
    assert r.status_code == 400
    assert "document_total" in r.json()["field_errors"]
    bad["document_total"] = "124500"
    bad["line_items"][0]["line_total"] = "6000"              # 500 x 120 != 6000
    c1.put(f"/api/pos/{po}", json=bad)
    r = c1.post(f"/api/pos/{po}/submit")
    assert r.status_code == 400 and "lines.0.line_total" in r.json()["field_errors"]
    # Missing required fields
    empty = c1.post("/api/pos", json={}).json()["id"]
    r = c1.post(f"/api/pos/{empty}/submit")
    assert r.status_code == 400 and {"po_number", "po_date", "vendor_name", "document_total"} <= set(r.json()["field_errors"])


def test_invalid_number_refused_on_save(users):
    c1 = users["creator1"]
    po = c1.post("/api/pos", json={}).json()["id"]
    p = good_po()
    p["line_items"][1]["quantity"] = "three hundred"
    r = c1.put(f"/api/pos/{po}", json=p)
    assert r.status_code == 400 and "lines.1.quantity" in r.json()["field_errors"]


def test_duplicate_po_number(users):
    c1, c2 = users["creator1"], users["creator2"]
    num = f"PO-DUP-{uuid.uuid4().hex[:5]}"
    new_draft(c1, good_po(num))
    other = c2.post("/api/pos", json={}).json()["id"]
    r = c2.put(f"/api/pos/{other}", json=good_po(num.lower()))     # different case, same number
    assert r.status_code == 409
    assert "already exists" in r.json()["detail"] and "creator1" not in r.json()["detail"]


def _upload(c, name):
    with open(os.path.join(SAMPLES, name), "rb") as f:
        return c.post("/api/pos/upload", files={"file": (name, f, "application/pdf")})


def test_samples_upload(users):
    c1, c2 = users["creator1"], users["creator2"]
    r = _upload(c1, "sample_1_digital.pdf")
    assert r.status_code == 201 and r.json()["readable"], r.text
    po = c1.get(f"/api/pos/{r.json()['id']}").json()
    assert po["po_number"] == "PO-2026-001" and po["po_date"] == "2026-11-15" and po["vendor_name"] == "ABC Industries"
    assert po["document_total"] == "254200.00" and len(po["line_items"]) == 5
    assert po["extraction_method"] == "text_layer" and po["checks"]["ok"]
    assert "Walnut Shell 250g" in po["line_items"][3]["description"]
    # Original PDF reopens through a signed link, and only for people who can see the PO
    assert c1.get(f"/api/pos/{po['id']}/pdf", follow_redirects=False).status_code == 302
    assert c2.get(f"/api/pos/{po['id']}/pdf", follow_redirects=False).status_code == 404

    r2 = _upload(c2, "sample_2_mismatch.pdf")
    po2 = c2.get(f"/api/pos/{r2.json()['id']}").json()
    assert not po2["checks"]["ok"] and "document_total" in po2["checks"]["field_errors"]

    r3 = _upload(c2, "sample_3_resent.pdf")                 # same PO-2026-001, other creator
    assert r3.status_code == 409 and "already exists" in r3.json()["detail"]

    t0 = time.time()
    r4 = _upload(c1, "sample_4_garbled.pdf")
    assert r4.status_code == 201 and time.time() - t0 < 10          # upload never waits for OCR
    po4 = c1.get(f"/api/pos/{r4.json()['id']}").json()
    assert po4["po_number"] is None and po4["line_items"] == []      # never filled with the garbled text
    if r4.json()["ocr_pending"]:       # OCR fills the draft in the background
        for _ in range(60):
            po4 = c1.get(f"/api/pos/{r4.json()['id']}").json()
            if po4["extraction_method"] == "ocr":
                break
            time.sleep(1)
        assert po4["po_number"] == "PO-2026-005" and len(po4["line_items"]) == 4 and po4["checks"]["ok"]


def test_user_save_wins_over_late_ocr(users):
    c1 = users["creator1"]
    r = _upload(c1, "test_scanned_sample1.pdf")                    # image-only scan of PO-2026-001
    if not r.json().get("ocr_pending"):
        pytest.skip("OCR not enabled")
    po_id = r.json()["id"]
    mine = good_po(f"PO-MINE-{uuid.uuid4().hex[:5]}")
    assert c1.put(f"/api/pos/{po_id}", json=mine).status_code == 200   # typed before OCR finished
    time.sleep(8)
    po = c1.get(f"/api/pos/{po_id}").json()
    assert po["po_number"] == mine["po_number"].upper() and po["extraction_method"] == "manual"


def test_upload_rejects_non_pdf(users):
    r = users["creator1"].post("/api/pos/upload", files={"file": ("x.pdf", b"hello", "application/pdf")})
    assert r.status_code == 400
