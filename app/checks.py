"""Server-side checks on a PO. Run on every save and again on submit, whatever the browser sent.

Two stages:
  1. clean_payload(): turn raw form/JSON values into typed values. A value that isn't a valid
     number/date is a *format error* -> the save is refused with that field highlighted.
  2. run_checks(): business checks on the typed PO -> they *block submit* until fixed:
       required fields, positive numbers, line maths (qty x price = line total, within Rs 1),
       PO maths (sum of lines = PO total, within Rs 1), "Line items not checked" when no lines.
  Duplicates are enforced by the UNIQUE constraint on po_number in the database (see po_service).
"""
from decimal import Decimal

from app.parsing import fmt_inr, normalise_po_number, parse_date, parse_decimal, parse_money

TOLERANCE = Decimal("1.00")
HEADER_FIELDS = ("po_number", "po_date", "vendor_name", "document_total")
LINE_FIELDS = ("sku", "description", "quantity", "unit_price", "line_total")


def _blank(v) -> bool:
    return v is None or (isinstance(v, str) and v.strip() == "")


def clean_payload(raw: dict) -> tuple[dict, dict]:
    """Return (clean_po, format_errors). format_errors = {"po_date": "...", "lines.0.quantity": "..."}."""
    errors: dict[str, str] = {}
    clean: dict = {}

    clean["po_number"] = normalise_po_number(raw.get("po_number"))
    if clean["po_number"] and len(clean["po_number"]) > 50:
        errors["po_number"] = "PO number is too long."
    vendor = (raw.get("vendor_name") or "").strip()
    clean["vendor_name"] = vendor or None

    try:
        clean["po_date"] = parse_date(raw.get("po_date"))
    except ValueError as e:
        clean["po_date"] = None
        errors["po_date"] = str(e)
    try:
        clean["document_total"] = parse_money(raw.get("document_total"))
    except ValueError as e:
        clean["document_total"] = None
        errors["document_total"] = str(e)

    lines = []
    for i, row in enumerate(raw.get("line_items") or []):
        if all(_blank(row.get(f)) for f in LINE_FIELDS):
            continue  # ignore completely empty rows from the form
        idx = len(lines)
        line = {"sku": (row.get("sku") or "").strip() or None,
                "description": " ".join((row.get("description") or "").split()) or None}
        for f, parser in (("quantity", parse_decimal), ("unit_price", parse_money), ("line_total", parse_money)):
            try:
                line[f] = parser(row.get(f))
            except ValueError as e:
                line[f] = None
                errors[f"lines.{idx}.{f}"] = str(e)
        lines.append(line)
    clean["line_items"] = lines
    return clean, errors


def run_checks(po: dict) -> dict:
    """Business checks. Returns a report the UI uses to highlight fields.

    {"ok": bool, "field_errors": {...}, "checks": [{"name","status","message"}], "calculated_total": Decimal|None}
    status is "pass" | "fail" | "skipped".
    """
    fe: dict[str, str] = {}
    checks = []

    # 1. Required fields
    labels = {"po_number": "PO number", "po_date": "PO date", "vendor_name": "Vendor", "document_total": "PO total"}
    missing = [k for k in HEADER_FIELDS if po.get(k) in (None, "")]
    for k in missing:
        fe[k] = f"{labels[k]} is required."
    checks.append({"name": "Required fields",
                   "status": "fail" if missing else "pass",
                   "message": ("Missing: " + ", ".join(labels[k] for k in missing)) if missing
                   else "PO number, date, vendor and total are present."})

    # 2. Valid numbers
    bad_numbers = []
    if po.get("document_total") is not None and po["document_total"] <= 0:
        fe["document_total"] = "PO total must be more than zero."
        bad_numbers.append("PO total")
    lines = po.get("line_items") or []
    for i, ln in enumerate(lines):
        for f, label in (("quantity", "Quantity"), ("unit_price", "Unit price"), ("line_total", "Line total")):
            v = ln.get(f)
            if v is None:
                fe[f"lines.{i}.{f}"] = f"{label} is required."
                bad_numbers.append(f"line {i + 1} {label.lower()}")
            elif v <= 0:
                fe[f"lines.{i}.{f}"] = f"{label} must be more than zero."
                bad_numbers.append(f"line {i + 1} {label.lower()}")
        if not ln.get("description") and not ln.get("sku"):
            fe[f"lines.{i}.description"] = "Give a SKU or description."
            bad_numbers.append(f"line {i + 1} description")
    checks.append({"name": "Valid numbers",
                   "status": "fail" if bad_numbers else "pass",
                   "message": ("Fix: " + ", ".join(bad_numbers)) if bad_numbers
                   else "All quantities and prices are positive numbers."})

    # 3. Line maths
    calculated_total = None
    if not lines:
        checks.append({"name": "Line maths", "status": "skipped", "message": "Line items not checked (no line items)."})
    else:
        wrong = []
        for i, ln in enumerate(lines):
            q, p, t = ln.get("quantity"), ln.get("unit_price"), ln.get("line_total")
            if None in (q, p, t):
                continue
            expected = (q * p).quantize(Decimal("0.01"))
            if abs(expected - t) > TOLERANCE:
                fe[f"lines.{i}.line_total"] = f"{q.normalize():f} × {p} = {expected}, but line total says {t}."
                wrong.append(str(i + 1))
        checks.append({"name": "Line maths", "status": "fail" if wrong else "pass",
                       "message": f"Quantity × unit price doesn't match the line total on line(s) {', '.join(wrong)}."
                       if wrong else "Every line: quantity × unit price = line total (within ₹1)."})
        totals = [ln["line_total"] for ln in lines if ln.get("line_total") is not None]
        calculated_total = sum(totals, Decimal("0.00"))

    # 4. PO maths
    doc_total = po.get("document_total")
    if not lines:
        checks.append({"name": "PO total", "status": "skipped",
                       "message": "Line items not checked: the PO total can't be verified without line items."})
    elif doc_total is None:
        checks.append({"name": "PO total", "status": "fail", "message": "Enter the PO total to compare with the lines."})
    elif abs(calculated_total - doc_total) > TOLERANCE:
        fe["document_total"] = f"Lines add up to {fmt_inr(calculated_total)}, but the PO total says {fmt_inr(doc_total)}."
        checks.append({"name": "PO total", "status": "fail",
                       "message": f"Lines add up to {fmt_inr(calculated_total)} but the printed PO total is {fmt_inr(doc_total)}."})
    else:
        checks.append({"name": "PO total", "status": "pass",
                       "message": "Sum of line totals matches the PO total (within ₹1)."})

    ok = not any(c["status"] == "fail" for c in checks)
    return {"ok": ok, "field_errors": fe, "checks": checks, "calculated_total": calculated_total}
