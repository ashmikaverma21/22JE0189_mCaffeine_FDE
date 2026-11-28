"""Offline tests for parsing, checks and PDF extraction (no server or DB needed):  pytest -q tests/test_extract.py"""
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from app.checks import clean_payload, run_checks
from app.extract import extract_po, to_raw_payload
from app.parsing import fmt_inr, parse_date, parse_money

SAMPLES = Path(__file__).resolve().parent.parent / "samples"


@pytest.mark.parametrize("raw", ["₹1,24,500.00", "Rs. 124500", "INR 1,24,500", "124,500", "1,24,500/-", "124500"])
def test_money_formats_parse_to_same_value(raw):
    assert parse_money(raw) == Decimal("124500.00")


@pytest.mark.parametrize("raw", ["abc", "12..5", "1,2a"])
def test_bad_money_raises(raw):
    with pytest.raises(ValueError):
        parse_money(raw)


@pytest.mark.parametrize("raw", ["15-11-2026", "15/11/2026", "15.11.2026", "15 Nov 2026", "15-Nov-2026", "2026-11-15"])
def test_dates_day_month_year(raw):
    assert parse_date(raw) == date(2026, 11, 15)


def test_indian_grouping():
    assert fmt_inr(Decimal("12345678.9")) == "₹1,23,45,678.90"


def _read(name):
    ex = extract_po((SAMPLES / name).read_bytes())
    clean, fmt = clean_payload(to_raw_payload(ex))
    return ex, clean, fmt, run_checks(clean)


def test_sample_1():
    ex, clean, fmt, rep = _read("sample_1_digital.pdf")
    assert ex.readable and not fmt and rep["ok"]
    assert clean["po_number"] == "PO-2026-001" and clean["po_date"] == date(2026, 11, 15)
    assert clean["vendor_name"] == "ABC Industries" and clean["document_total"] == Decimal("254200.00")
    assert len(clean["line_items"]) == 5
    assert clean["line_items"][3]["description"].endswith("and Walnut Shell 250g")


def test_sample_2_total_mismatch_flagged():
    ex, clean, fmt, rep = _read("sample_2_mismatch.pdf")
    assert clean["po_number"] == "PO-2026-003" and clean["po_date"] == date(2026, 11, 20)
    assert not rep["ok"] and rep["calculated_total"] == Decimal("124500.00")
    assert "document_total" in rep["field_errors"]


def test_sample_3_same_number_as_sample_1():
    _, clean, _, _ = _read("sample_3_resent.pdf")
    assert clean["po_number"] == "PO-2026-001" and clean["po_date"] == date(2026, 11, 15)


def test_sample_4_text_layer_is_rejected_as_garbled():
    ex = extract_po((SAMPLES / "sample_4_garbled.pdf").read_bytes(), allow_ocr=False)
    assert not ex.readable and ex.method == "manual" and ex.fields == {} and ex.line_items == []


try:
    import rapidocr_onnxruntime  # noqa: F401
    HAS_OCR = True
except Exception:  # noqa: BLE001
    HAS_OCR = False
needs_ocr = pytest.mark.skipif(not HAS_OCR, reason="OCR engine not installed")


@pytest.fixture(autouse=True)
def _ocr_on(monkeypatch):
    monkeypatch.setenv("OCR_ENABLED", "true")       # OCR is opt-in (off on the 512 MB free tier)


@needs_ocr
def test_sample_4_read_with_ocr():
    ex, clean, fmt, rep = _read("sample_4_garbled.pdf")
    assert ex.method == "ocr" and rep["ok"], rep
    assert clean["po_number"] == "PO-2026-005" and clean["po_date"] == date(2026, 11, 22)
    assert clean["vendor_name"] == "Green Leaf Naturals" and clean["document_total"] == Decimal("191400.00")
    assert [ln["sku"] for ln in clean["line_items"]] == ["HY-305", "HY-311", "MC-042", "HY-320"]


@needs_ocr
def test_tilted_image_only_scan_read_with_ocr():
    ex, clean, fmt, rep = _read("test_scanned_sample1.pdf")
    assert ex.method == "ocr" and rep["ok"]
    assert clean["po_number"] == "PO-2026-001" and len(clean["line_items"]) == 5


def test_other_template_with_sr_column_and_grand_total():
    ex, clean, fmt, rep = _read("test_boxed_template.pdf")
    assert clean["po_number"] == "HY/PO/2026/0457" and clean["vendor_name"] == "Sunrise Packaging Pvt Ltd"
    assert [ln["sku"] for ln in clean["line_items"]] == ["PK-100", "PK-220", "LB-031"]
    assert clean["line_items"][1]["description"] == "Flip Top Cap 24mm (white, food grade)"
    assert rep["ok"]


def test_no_lines_is_not_silently_passed():
    rep = run_checks(clean_payload({"po_number": "X-1", "po_date": "1/1/2026", "vendor_name": "V",
                                    "document_total": "100"})[0])
    assert {c["name"]: c["status"] for c in rep["checks"]}["PO total"] == "skipped"


def test_line_maths_within_one_rupee():
    base = {"po_number": "X-2", "po_date": "1/1/2026", "vendor_name": "V", "document_total": "1000.50",
            "line_items": [{"sku": "A", "quantity": "3", "unit_price": "333.33", "line_total": "1000.50"}]}
    assert run_checks(clean_payload(base)[0])["ok"]                   # 999.99 vs 1000.50: within ₹1
    base["line_items"][0]["line_total"] = base["document_total"] = "1001.50"
    assert not run_checks(clean_payload(base)[0])["ok"]               # off by 1.51
