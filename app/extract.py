"""Read a digital PO PDF from its text layer (L1 header + total, L2 line items).

Pipeline:
  1. pdfplumber gives every word with its (x, y) position.
  2. Readability gate: is there text at all, and does it look like real text? (sample 4's layer is
     symbol junk like '×¸÷ ¿«°×¦¶' -> unreadable, so we return nothing rather than garbage).
  3. Group words into visual lines by their y position, and split each line into "segments" where
     there's a wide horizontal gap (so "Vendor : ABC Industries" and "Delivery : Bhiwandi" stay apart).
  4. Header: regexes over the segments, with several label spellings.
  5. Line items: rows between the table header (Qty / Price / Amount) and the total line. The last
     three numbers on a row are qty, unit price and amount; a row with no numbers is the wrapped
     second line of the previous description.

The output only *pre-fills* the review form. Every value is checked again on the server (checks.py).
"""
import io
import logging
import re
from dataclasses import dataclass, field
from decimal import Decimal

import pdfplumber

from app.parsing import normalise_po_number, parse_date, parse_decimal, parse_money

log = logging.getLogger("extract")

MAX_BYTES = 5 * 1024 * 1024
_OK_CHARS = re.compile(r"[A-Za-z0-9\s.,:;₹\-/()#&%@'\"+*_|]")
_KEYWORDS = ("PURCHASE", "ORDER", "TOTAL", "DATE", "QTY", "VENDOR", "PRICE", "AMOUNT", "PO")

_PO_LABEL = r"(?:P\.?\s?O\.?\s*(?:Number|No\.?|#)|Purchase\s+Order\s+(?:Number|No\.?|#)|Order\s+(?:Number|No\.?|#))"
_PO_RE = re.compile(_PO_LABEL + r"\s*[:#\-]?\s*([A-Z0-9][A-Z0-9\-/_.]{2,})", re.IGNORECASE)
_DATE_VAL = r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}[ \-][A-Za-z]{3,9},?[ \-]\d{4}|\d{4}-\d{2}-\d{2})"
_DATE_RE = re.compile(r"(?:P\.?O\.?\s*Date|Order\s+Date|Date)\s*[:\-]?\s*" + _DATE_VAL, re.IGNORECASE)
_VENDOR_RE = re.compile(r"^(?:Vendor|Supplier)(?:\s+Name)?\s*[:\-]\s*(.+)$", re.IGNORECASE)
_TOTAL_RE = re.compile(r"(PO\s+TOTAL|GRAND\s+TOTAL|TOTAL\s+AMOUNT|NET\s+TOTAL|TOTAL)", re.IGNORECASE)
_MONEY_TOKEN = re.compile(r"^(?:₹|Rs\.?|INR)?\s*-?\d[\d,]*(?:\.\d+)?(?:/-)?$", re.IGNORECASE)
_CURRENCY_ONLY = re.compile(r"^(₹|Rs\.?|INR)$", re.IGNORECASE)
_MONEY_IN_TEXT = re.compile(r"(?:₹|Rs\.?|INR)?\s*\d[\d,]*\.\d{2}|(?:₹|Rs\.?|INR)\s*\d[\d,]*", re.IGNORECASE)


@dataclass
class Extraction:
    readable: bool
    method: str                       # "text_layer" or "manual"
    reason: str                       # shown to the user
    fields: dict = field(default_factory=dict)
    line_items: list = field(default_factory=list)
    warnings: list = field(default_factory=list)


# ---------- readability ----------

def text_quality(text: str) -> tuple[float, int]:
    """(share of 'normal' characters, number of PO keywords found)."""
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return 0.0, 0
    ok = sum(1 for c in chars if _OK_CHARS.match(c))
    upper = text.upper()
    hits = sum(1 for k in _KEYWORDS if re.search(rf"\b{k}\b", upper))
    return ok / len(chars), hits


# ---------- layout helpers ----------

def _lines(words: list[dict], y_tol: float = 3.0) -> list[list[dict]]:
    rows: list[list[dict]] = []
    for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        if rows and abs(rows[-1][0]["top"] - w["top"]) <= y_tol:
            rows[-1].append(w)
        else:
            rows.append([w])
    return [sorted(r, key=lambda w: w["x0"]) for r in rows]


def _segments(row: list[dict], gap: float = 25.0) -> list[str]:
    segs, cur = [], [row[0]]
    for prev, w in zip(row, row[1:]):
        if w["x0"] - prev["x1"] > gap:
            segs.append(cur)
            cur = []
        cur.append(w)
    segs.append(cur)
    return [" ".join(w["text"] for w in s) for s in segs]


def _is_number_token(t: str) -> bool:
    return bool(_MONEY_TOKEN.match(t))


# ---------- main ----------

def extract_po(data: bytes) -> Extraction:
    try:
        with pdfplumber.open(io.BytesIO(data)) as pdf:
            if not pdf.pages:
                return Extraction(False, "manual", "The PDF has no pages.")
            words, text = [], ""
            for page_no, page in enumerate(pdf.pages[:3]):       # POs are 1-2 pages
                pw = page.extract_words(keep_blank_chars=False, use_text_flow=False)
                for w in pw:
                    w["top"] += page_no * 10000                 # keep pages in order
                words += pw
                text += (page.extract_text() or "") + "\n"
    except Exception as e:  # noqa: BLE001 - any parser failure means "can't read automatically"
        log.warning("pdf could not be opened: %s", e)
        return Extraction(False, "manual", "This file couldn't be opened as a PDF. Please enter the details by hand.")

    if len(text.strip()) < 30:
        return Extraction(False, "manual",
                          "This PDF has no text layer (it looks like a scan or photo), so it can't be read "
                          "automatically. Please enter the details by hand.")
    ratio, hits = text_quality(text)
    log.info("text layer: chars=%d ok_ratio=%.2f keyword_hits=%d", len(text), ratio, hits)
    if ratio < 0.90 or hits < 3:
        return Extraction(False, "manual",
                          "This PDF's text can't be read automatically (the text inside the file is garbled, "
                          "which happens with some scanned or re-printed PDFs). Please enter the details by hand.")

    rows = _lines(words)
    ex = Extraction(True, "text_layer", "Read from the PDF's text layer. Please review every value before submitting.")
    _header(rows, ex)
    _line_items(rows, ex)
    return ex


def _header(rows: list[list[dict]], ex: Extraction) -> None:
    segs = [s for r in rows for s in _segments(r)]
    joined = [" ".join(w["text"] for w in r) for r in rows]

    for s in segs + joined:
        m = _PO_RE.search(s)
        if m:
            ex.fields["po_number"] = normalise_po_number(m.group(1))
            break
    for s in segs + joined:
        m = _DATE_RE.search(s)
        if m:
            try:
                ex.fields["po_date"] = parse_date(m.group(1)).isoformat()
            except ValueError:
                ex.warnings.append(f"Couldn't understand the date '{m.group(1)}'.")
            break
    for s in segs:
        m = _VENDOR_RE.match(s.strip())
        if m and m.group(1).strip():
            ex.fields["vendor_name"] = m.group(1).strip()
            break

    # PO total: prefer an explicit "PO TOTAL"/"GRAND TOTAL" line; ignore "Sub Total".
    best = None
    for line in joined:
        if re.search(r"\bSUB\s*-?\s*TOTAL\b", line, re.IGNORECASE):
            continue
        m = _TOTAL_RE.search(line)
        if not m:
            continue
        amounts = _MONEY_IN_TEXT.findall(line[m.end():])
        if amounts:
            strong = bool(re.search(r"PO\s+TOTAL|GRAND\s+TOTAL|TOTAL\s+AMOUNT|NET\s+TOTAL", m.group(1), re.I))
            if best is None or strong:
                best = amounts[-1]
                if strong:
                    break
    if best:
        try:
            ex.fields["document_total"] = str(parse_money(best))
        except ValueError:
            ex.warnings.append(f"Couldn't understand the total '{best}'.")

    for k, label in (("po_number", "PO number"), ("po_date", "PO date"), ("vendor_name", "vendor"),
                     ("document_total", "PO total")):
        if not ex.fields.get(k):
            ex.warnings.append(f"Couldn't find the {label}; please fill it in.")


def _line_items(rows: list[list[dict]], ex: Extraction) -> None:
    # Find the table header row: has Qty and (Price or Rate) and (Amount or Total)
    start = None
    for i, r in enumerate(rows):
        t = " ".join(w["text"] for w in r).upper()
        if re.search(r"\bQTY\b|\bQUANTITY\b", t) and re.search(r"PRICE|RATE", t) and re.search(r"AMOUNT|TOTAL|VALUE", t):
            start = i + 1
            break
    if start is None:
        ex.warnings.append("Couldn't find the line-item table; add the lines by hand.")
        return

    items: list[dict] = []
    for r in rows[start:]:
        tokens = [w["text"] for w in r if not _CURRENCY_ONLY.match(w["text"])]
        line_text = " ".join(tokens)
        if _TOTAL_RE.search(line_text) and not items == [] and not re.match(r"^[A-Z]{1,4}-?\d", tokens[0], re.I):
            break                                            # reached the total line
        if re.match(r"^(terms|authori[sz]ed|note)", line_text, re.IGNORECASE):
            break
        nums = []
        while tokens and _is_number_token(tokens[-1]) and len(nums) < 3:
            nums.insert(0, tokens.pop())
        if len(nums) == 3:
            # Optional "Sr." column: a small integer before the SKU
            if len(tokens) >= 2 and re.fullmatch(r"\d{1,3}\.?", tokens[0]):
                tokens = tokens[1:]
            sku = tokens[0] if tokens and re.search(r"\d", tokens[0]) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9\-/_.]*", tokens[0]) else None
            desc_tokens = tokens[1:] if sku else tokens
            try:
                items.append({
                    "sku": sku,
                    "description": " ".join(desc_tokens) or None,
                    "quantity": str(parse_decimal(nums[0])),
                    "unit_price": str(parse_money(nums[1])),
                    "line_total": str(parse_money(nums[2])),
                })
            except ValueError:
                ex.warnings.append(f"Couldn't read the row: {line_text}")
        elif not nums and items and tokens:
            # Wrapped description: a row with only words, directly under an item row
            items[-1]["description"] = ((items[-1]["description"] or "") + " " + " ".join(tokens)).strip()
        elif tokens or nums:
            if items:  # something after the table we don't understand: stop rather than invent a line
                break
    ex.line_items = items
    if not items:
        ex.warnings.append("No line items found; add them by hand.")


def to_raw_payload(ex: Extraction) -> dict:
    """Shape the extraction like the form payload so it goes through the same clean/check path."""
    return {**{k: ex.fields.get(k) for k in ("po_number", "po_date", "vendor_name", "document_total")},
            "line_items": ex.line_items}
