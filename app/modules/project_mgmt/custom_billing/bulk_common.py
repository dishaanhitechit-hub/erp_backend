"""
Shared helpers for the customer-billing bulk uploads
(Sale Claim, Sale Certified, Uncertified Statement).

All three documents hang off a parent (Sale Order / Claim Bill / Certified
Bill) whose lines are already fixed, so an Excel row never creates a new line:
it *points at* a parent line (by SL No, Item Code or Item Name, optionally
narrowed by Item Type) and fills only the columns the user can edit in the
form. `match_line` does that pointing, the rest are plain normalisers shared
with the other bulk uploads.
"""

import re
from datetime import datetime, date
from decimal import Decimal, InvalidOperation

_DATE_FORMATS = (
    "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y/%m/%d",
    "%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y", "%d-%b-%y", "%d/%m/%y", "%d-%m-%y",
)

# Item Type as typed in Excel → "boq" / "non-boq" (the form's own values)
_TYPE_ALIASES = {
    "boq": "boq", "boqitem": "boq", "b": "boq",
    "nonboq": "non-boq", "non": "non-boq", "nboq": "non-boq", "normal": "non-boq",
    "item": "non-boq", "items": "non-boq", "regular": "non-boq", "nb": "non-boq",
}


def s(v):
    return "" if v is None else str(v).strip()


def key(v):
    """Loose compare key: case, spaces and _-./ do not matter."""
    return re.sub(r"[\s_\-./]", "", s(v).lower())


def ref(v):
    """A ref / code as typed: '1', '1.0' (Excel numbers) and ' 1 ' are the same."""
    raw = s(v)
    if re.fullmatch(r"\d+\.0+", raw):
        raw = raw.split(".")[0]
    return raw


def parse_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    raw = s(v)
    if not raw:
        return None
    raw = raw.split("T")[0].split(" 00:00")[0].strip()
    for fmt in _DATE_FORMATS:
        try:
            d = datetime.strptime(raw, fmt).date()
            if 1900 <= d.year <= 9999:
                return d
        except ValueError:
            continue
    return None


def fmt_date(d):
    return d.strftime("%Y-%m-%d") if d else None


def num(v, label, *, required=True, allow_negative=False, max_value=None):
    """Returns (Decimal|None, error|None). Blank + not required → (None, None)."""
    raw = s(v).replace(",", "").replace("₹", "").replace("%", "").strip()
    if raw in ("", "-"):
        return (None, f"{label} is required") if required else (None, None)
    try:
        n = Decimal(raw)
    except InvalidOperation:
        return None, f"{label} '{s(v)}' is not a valid number"
    if not n.is_finite():
        return None, f"{label} '{s(v)}' is not a valid number"
    if n < 0 and not allow_negative:
        return None, f"{label} cannot be negative"
    if max_value is not None and n > max_value:
        return None, f"{label} cannot be more than {max_value}"
    return n, None


def item_type(v):
    """Returns (normalised type|None, error|None). Blank → (None, None)."""
    raw = s(v)
    if not raw:
        return None, None
    t = _TYPE_ALIASES.get(key(raw))
    if not t:
        return None, f"Item Type '{raw}' must be BOQ or Non-BOQ"
    return t, None


def _int_ref(v):
    r = ref(v)
    try:
        return int(r) if r else None
    except ValueError:
        return "bad"


def match_line(row, lines, label="line"):
    """
    Find the parent line an Excel row points at.

    row:   {"itemType", "slNo", "itemCode", "itemName"} as typed
    lines: [{"type": "boq"|"non-boq", "slNo": int, "itemCode", "itemDisplayCode", "itemName", ...}]
    Returns (index|None, error|None, error_field|None).

    Order: Item Type narrows the candidates, then SL No, then Item Code
    (plain code or the CC+code display code), then Item Name. When several
    still match the user is asked for the column that tells them apart.
    """
    t, err = item_type(row.get("itemType"))
    if err:
        return None, err, "itemType"
    cands = [i for i, ln in enumerate(lines) if t is None or ln["type"] == t]

    sl = _int_ref(row.get("slNo"))
    if sl == "bad":
        return None, f"SL No '{s(row.get('slNo'))}' is not a whole number", "slNo"
    code = key(row.get("itemCode"))
    name = key(row.get("itemName"))
    if sl is None and not code and not name:
        return None, "Give SL No, Item Code or Item Name to say which line this row is for", "itemCode"

    if sl is not None:
        cands = [i for i in cands if lines[i]["slNo"] == sl]
        if not cands:
            return None, f"SL No {sl} is not on this {label}" + (f" ({'BOQ' if t == 'boq' else 'Non-BOQ'})" if t else ""), "slNo"
    if code:
        by_code = [i for i in cands
                   if code in (key(lines[i].get("itemCode")), key(lines[i].get("itemDisplayCode")))]
        if not by_code:
            return None, f"Item Code '{s(row.get('itemCode'))}' is not on this {label}" + \
                (f" at SL No {sl}" if sl is not None else ""), "itemCode"
        cands = by_code
    if name and (len(cands) > 1 or (sl is None and not code)):
        by_name = [i for i in cands if key(lines[i].get("itemName")) == name]
        if not by_name and sl is None and not code:
            return None, f"Item Name '{s(row.get('itemName'))}' is not on this {label}", "itemName"
        cands = by_name or cands

    if len(cands) > 1:
        hint = "Item Type (BOQ / Non-BOQ)" if t is None and len({lines[i]["type"] for i in cands}) > 1 else "SL No"
        return None, f"Matches {len(cands)} lines on this {label} — add {hint} to pick one", \
            "itemType" if hint.startswith("Item Type") else "slNo"
    return cands[0], None, None
