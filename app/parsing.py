"""Parse the messy money/date/number formats POs use. Money is Decimal, never float."""
import re
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

_CURRENCY = re.compile(r"(₹|\bINR\b|\bRs\.?|\bRS\.?)", re.IGNORECASE)
_PLAIN_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")
TWO_PLACES = Decimal("0.01")


def parse_money(value) -> Decimal | None:
    """'₹1,24,500.00', 'Rs. 124500', 'INR 1,24,500', '124,500' -> Decimal('124500.00').

    Returns None for empty input. Raises ValueError for anything that isn't a number.
    """
    num = parse_decimal(value)
    return None if num is None else num.quantize(TWO_PLACES, rounding=ROUND_HALF_UP)


def parse_decimal(value) -> Decimal | None:
    if value is None:
        return None
    if isinstance(value, Decimal):
        return value
    if isinstance(value, (int, float)):
        return Decimal(str(value))
    s = _CURRENCY.sub("", str(value))
    s = s.replace(",", "").replace(" ", "").replace(" ", "").strip()
    if s.startswith("/-") or s.endswith("/-"):          # "1,24,500/-" style
        s = s.replace("/-", "")
    if s == "":
        return None
    if not _PLAIN_NUMBER.match(s):
        raise ValueError(f"'{value}' is not a valid number")
    try:
        return Decimal(s)
    except InvalidOperation:
        raise ValueError(f"'{value}' is not a valid number")


_DATE_FORMATS = ["%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y",
                 "%d %b %Y", "%d %B %Y", "%d-%b-%Y", "%d-%B-%Y", "%d %b, %Y", "%d/%m/%y", "%d-%m-%y"]


def parse_date(value) -> date | None:
    """Day-month-year in any common form (15-11-2026, 15/11/2026, 15.11.2026, 15 Nov 2026) or ISO."""
    if value is None:
        return None
    if isinstance(value, date):
        return value
    s = re.sub(r"\s+", " ", str(value)).strip()
    if s == "":
        return None
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    raise ValueError(f"'{value}' is not a valid date (use DD-MM-YYYY)")


def normalise_po_number(value) -> str | None:
    if value is None:
        return None
    s = re.sub(r"\s+", "", str(value)).upper()
    return s or None


def fmt_date(d: date | None) -> str:
    return d.strftime("%d-%m-%Y") if d else ""


def fmt_inr(amount: Decimal | None) -> str:
    """Indian digit grouping: 124500 -> '₹1,24,500.00'."""
    if amount is None:
        return ""
    amount = Decimal(amount).quantize(TWO_PLACES)
    sign = "-" if amount < 0 else ""
    whole, frac = f"{abs(amount):.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        head = ",".join(re.findall(r"\d{1,2}", head[::-1]))[::-1]
        whole = f"{head},{tail}"
    return f"{sign}₹{whole}.{frac}"


def fmt_plain(amount: Decimal | None) -> str:
    """For editable inputs: '124500.00' (no symbol/commas)."""
    if amount is None:
        return ""
    return f"{Decimal(amount).quantize(TWO_PLACES)}"


def fmt_qty(q: Decimal | None) -> str:
    if q is None:
        return ""
    q = Decimal(q)
    return f"{q.normalize():f}" if q == q.to_integral() else f"{q.normalize():f}"
