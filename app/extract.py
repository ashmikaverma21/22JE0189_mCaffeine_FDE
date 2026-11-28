"""Read a PO PDF: text layer first (L1 header + total, L2 line items), OCR as a fallback for unreadable PDFs.

Pipeline:
  1. pdfplumber gives every word with its (x, y) position.
  2. Readability gate: is there text at all, and does it look like real text? (sample 4's layer is
     symbol junk like '×¸÷ ¿«°×¦¶'). If not -> OCR the page image (child process, app/ocr.py); OCR words
     come back with positions in the same units, and must pass the same readability gate.
  3. Group words into visual lines by y, and split each line into "segments" at wide horizontal gaps
     (so "Vendor : ABC Industries" and "Delivery : Bhiwandi" stay apart).
  4. Header: label regexes with several spellings. If a label stands alone (boxed templates put the value
     *under* the label), take the words directly below it in the same column.
  5. Line items: rows between the table header (Qty / Price / Amount) and the total line. The last three
     numbers on a row are qty, unit price and amount; a row with no numbers continues the previous description.

The output only *pre-fills* the review form. Every value is checked again on the server (checks.py).
"""
import io
import logging
import re
from dataclasses import dataclass, field

import pdfplumber

from app import ocr
from app.parsing import normalise_po_number, parse_date, parse_decimal, parse_money

log = logging.getLogger("extract")

MAX_BYTES = 5 * 1024 * 1024
LOW_CONFIDENCE = 0.90
_OK_CHARS = re.compile(r"[A-Za-z0-9\s.,:;₹\-/()#&%@'\"+*_|]")
_KEYWORDS = ("PURCHASE", "ORDER", "TOTAL", "DATE", "QTY", "VENDOR", "SUPPLIER", "PRICE", "RATE", "AMOUNT", "PO")

_PO_LABEL = r"(?:P\.?\s*O\.?\s*(?:Number|No\.?|#)|Purchase\s*Order\s*(?:Number|No\.?|#)|Order\s*(?:Number|No\.?|#))"
# The value must contain a digit, so "Purchase Order No. on every invoice" in the notes is never a PO number.
_PO_RE = re.compile(_PO_LABEL + r"\s*[:#\-]?\s*((?=[A-Z/_.\-]*\d)[A-Z0-9][A-Z0-9\-/_.]{2,})", re.IGNORECASE)
_PO_LABEL_ONLY = re.compile(_PO_LABEL + r"\s*[:#\-]?\s*$", re.IGNORECASE)
_DATE_VAL = r"(\d{1,2}[-/.]\d{1,2}[-/.]\d{2,4}|\d{1,2}[ \-]?[A-Za-z]{3,9},?[ \-]?\d{4}|\d{4}-\d{2}-\d{2})"
_DATE_LABEL = r"(?:P\.?\s*O\.?\s*Date|Order\s*Date|Date)"
_DATE_RE = re.compile(_DATE_LABEL + r"\s*[:\-]?\s*" + _DATE_VAL, re.IGNORECASE)
_DATE_LABEL_ONLY = re.compile(r"^" + _DATE_LABEL + r"\s*:?\s*$", re.IGNORECASE)
_VENDOR_RE = re.compile(r"^(?:Vendor|Supplier)(?:\s*Name)?\s*[:\-]\s*(.+)$", re.IGNORECASE)
_VENDOR_LABEL_ONLY = re.compile(r"^(?:Vendor|Supplier)(?:\s*Name)?\s*:?\s*$", re.IGNORECASE)
_TOTAL_RE = re.compile(r"(PO\s*TOTAL|GRAND\s*TOTAL|TOTAL\s*AMOUNT|NET\s*TOTAL|TOTAL)", re.IGNORECASE)
_STRONG_TOTAL = re.compile(r"PO\s*TOTAL|GRAND\s*TOTAL|TOTAL\s*AMOUNT|NET\s*TOTAL", re.IGNORECASE)
_MONEY_TOKEN = re.compile(r"^(?:₹|Rs\.?|INR)?\s*-?\d[\d,]*(?:\.\d+)?(?:/-)?$", re.IGNORECASE)
_CURRENCY_ONLY = re.compile(r"^(₹|Rs\.?|INR)$", re.IGNORECASE)
_MONEY_IN_TEXT = re.compile(r"(?:₹|Rs\.?|INR)?\s*\d[\d,]*\.\d{2}|(?:₹|Rs\.?|INR)\s*\d[\d,]*", re.IGNORECASE)


@dataclass
class Extraction:
    readable: bool
    method: str                       # "text_layer", "ocr" or "manual"
    reason: str                       # shown to the user
    fields: dict = field(default_factory=dict)
    line_items: list = field(default_factory=list)
    warnings: list = field(default_factory=list)
    why: str = ""                     # for unreadable PDFs: why the text layer wasn't usable


# ---------- readability ----------

def text_quality(text: str) -> tuple[float, int]:
    """(share of 'normal' characters, number of PO keywords found)."""
    chars = [c for c in text if not c.isspace()]
    if not chars:
        return 0.0, 0
    ok = sum(1 for c in chars if _OK_CHARS.match(c))
    upper = text.upper()
    hits = sum(1 for k in _KEYWORDS if k in upper)
    return ok / len(chars), hits


def _is_readable(text: str) -> bool:
    ratio, hits = text_quality(text)
    return len(text.strip()) >= 30 and ratio >= 0.90 and hits >= 3


# ---------- layout helpers ----------

def _lines(words: list[dict], y_tol: float = 3.0) -> list[list[dict]]:
    rows: list[list[dict]] = []
    for w in sorted(words, key=lambda w: (round(w["top"]), w["x0"])):
        if rows and abs(rows[-1][0]["top"] - w["top"]) <= y_tol:
            rows[-1].append(w)
        else:
            rows.append([w])
    return [sorted(r, key=lambda w: w["x0"]) for r in rows]


def _segment_words(row: list[dict], gap: float = 25.0) -> list[list[dict]]:
    segs, cur = [], [row[0]]
    for prev, w in zip(row, row[1:]):
        if w["x0"] - prev["x1"] > gap:
            segs.append(cur)
            cur = []
        cur.append(w)
    segs.append(cur)
    return segs


def _text(ws: list[dict]) -> str:
    return " ".join(w["text"] for w in ws)


def _below(rows: list[list[dict]], i: int, x0: float, max_lines: int = 2) -> str | None:
    """Text in the same column on the next line(s): for templates that print the value under its label."""
    for r in rows[i + 1:i + 1 + max_lines]:
        for seg in _segment_words(r):
            if abs(seg[0]["x0"] - x0) <= 30:
                return _text(seg)
    return None


def _ocr_words_to_tokens(words: list[dict]) -> list[dict]:
    """OCR returns phrases; split them into word tokens spread across the phrase's width."""
    out = []
    for w in words:
        parts = w["text"].split()
        if not parts:
            continue
        width = (w["x1"] - w["x0"]) / max(len(w["text"]), 1)
        x = w["x0"]
        for p in parts:
            x1 = x + width * len(p)
            out.append({"text": p, "x0": x, "x1": x1, "top": w["top"], "conf": w.get("conf", 1.0)})
            x = x1 + width
    return out


def _respace(s: str | None) -> str | None:
    """OCR often drops spaces: 'NiacinamideFaceToner150ml' -> 'Niacinamide Face Toner 150ml'."""
    if not s:
        return s
    s = re.sub(r"(?<=[a-z])(?=[A-Z])", " ", s)
    s = re.sub(r"(?<=[A-Z])(?=[A-Z][a-z])", " ", s)      # 'ABCIndustries' -> 'ABC Industries'
    s = re.sub(r"(?<=[a-z])(?=\d)", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _is_number_token(t: str) -> bool:
    return bool(_MONEY_TOKEN.match(t))


# ---------- main ----------

def extract_po(data: bytes, allow_ocr: bool = True) -> Extraction:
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

    ratio, hits = text_quality(text)
    log.info("text layer: chars=%d ok_ratio=%.2f keyword_hits=%d", len(text), ratio, hits)
    if _is_readable(text):
        ex = Extraction(True, "text_layer", "Read from the PDF's text layer. Please review every value before submitting.")
        _parse(_lines(words), ex, ocr_mode=False)
        return ex

    no_text = len(text.strip()) < 30
    why = ("This PDF has no text layer (it looks like a scan or photo)" if no_text
           else "The text inside this PDF is garbled (it happens with some scanned or re-printed PDFs)")
    if allow_ocr:
        ex = extract_with_ocr(data, why)
        if ex.readable:
            return ex
    return Extraction(False, "manual", f"{why}, so it can't be read automatically. Please enter the details by hand.",
                      why=why)


def extract_with_ocr(data: bytes, why: str = "The PDF has no usable text") -> Extraction:
    """Read the page image with OCR (slow on the free tier: ~25 s, so uploads run it in the background)."""
    ocr_words, fail = ocr.run_ocr(data)
    if ocr_words:
        tokens = _ocr_words_to_tokens(ocr_words)
        if _is_readable(" ".join(t["text"] for t in tokens)):
            ex = Extraction(True, "ocr", f"{why}, so it was read with OCR from the page image. OCR can misread "
                                         "characters: check every value against the PDF before submitting.")
            _parse(_lines(tokens), ex, ocr_mode=True)
            low = sorted({t["text"] for t in tokens if t.get("conf", 1) < LOW_CONFIDENCE})
            if low:
                ex.warnings.append("OCR was unsure about: " + ", ".join(low[:8]) + ".")
            return ex
        log.info("ocr text also unreadable")
        fail = "the OCR result didn't look like a PO either"
    log.info("ocr not used: %s", fail)
    return Extraction(False, "manual", f"{why}, and OCR couldn't read it ({fail}). Please enter the details by hand.")


def _parse(rows: list[list[dict]], ex: Extraction, ocr_mode: bool) -> None:
    _header(rows, ex)
    _line_items(rows, ex)
    if ocr_mode:
        if ex.fields.get("vendor_name"):
            ex.fields["vendor_name"] = _respace(ex.fields["vendor_name"])
        for ln in ex.line_items:
            ln["description"] = _respace(ln["description"])


def _header(rows: list[list[dict]], ex: Extraction) -> None:
    for i, r in enumerate(rows):
        for seg in _segment_words(r):
            s = _text(seg)
            if "po_number" not in ex.fields:
                m = _PO_RE.search(s)
                if m:
                    ex.fields["po_number"] = normalise_po_number(m.group(1))
                elif _PO_LABEL_ONLY.search(s):
                    v = _below(rows, i, seg[0]["x0"])
                    if v and re.search(r"\d", v):
                        ex.fields["po_number"] = normalise_po_number(v.split()[0])
            if "po_date" not in ex.fields:
                m = _DATE_RE.search(s)
                raw = m.group(1) if m else None
                if not raw and _DATE_LABEL_ONLY.match(s):
                    v = _below(rows, i, seg[0]["x0"])
                    mv = re.search(_DATE_VAL, v or "")
                    raw = mv.group(1) if mv else None
                if raw:
                    try:
                        ex.fields["po_date"] = parse_date(raw).isoformat()
                    except ValueError:
                        ex.warnings.append(f"Couldn't understand the date '{raw}'.")
                        ex.fields["po_date"] = None
            if "vendor_name" not in ex.fields:
                m = _VENDOR_RE.match(s.strip())
                if m and m.group(1).strip():
                    ex.fields["vendor_name"] = m.group(1).strip()
                elif _VENDOR_LABEL_ONLY.match(s.strip()):
                    v = _below(rows, i, seg[0]["x0"], max_lines=1)
                    if v:
                        ex.fields["vendor_name"] = v.strip()

    # PO total: prefer an explicit "PO TOTAL"/"GRAND TOTAL" line; ignore "Sub Total".
    best = None
    for r in rows:
        line = _text(r)
        if re.search(r"\bSUB\s*-?\s*TOTAL\b", line, re.IGNORECASE):
            continue
        m = _TOTAL_RE.search(line)
        if not m:
            continue
        amounts = _MONEY_IN_TEXT.findall(line[m.end():])
        if amounts:
            strong = bool(_STRONG_TOTAL.search(m.group(1)))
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
        t = _text(r).upper()
        if re.search(r"\bQTY\b|\bQUANTITY\b", t) and re.search(r"PRICE|RATE", t) and re.search(r"AMOUNT|TOTAL|VALUE", t):
            start = i + 1
            break
    if start is None:
        ex.warnings.append("Couldn't find the line-item table; add the lines by hand.")
        return

    items: list[dict] = []
    for r in rows[start:]:
        tokens = [w["text"] for w in r if not _CURRENCY_ONLY.match(w["text"])]
        if not tokens:
            continue
        line_text = " ".join(tokens)
        if _TOTAL_RE.search(line_text) and items and not re.match(r"^[A-Z]{1,4}-?\d", tokens[0], re.I):
            break                                            # reached the total line
        if re.match(r"^(terms|authori[sz]ed|note|amount\s*in\s*words)", line_text, re.IGNORECASE):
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
