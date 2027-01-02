"""
Comparing what was read with what the ERP has. Plain Python: no AI, no network, no database, no cost.

    match_existing_records(text, rows, name_of)   the rows whose name is most like the text
    match_lines(lines, rows)                      which row each document line belongs to
    convert(qty, from_unit, to_unit)              1500 KG -> 1.5 MT, None when the units do not fit together
    analyse_price_variation(rate, earlier, limit) how far a rate is from the earlier ones
"""
import re
from difflib import SequenceMatcher
from statistics import median

_COMPANY_WORDS = {"pvt", "private", "ltd", "limited", "llp", "co", "company", "and", "the", "ms", "m", "s", "messrs", "india", "enterprise", "enterprises"}
_EMPTY_WORDS = {"of", "for", "with", "and", "the", "x", "no", "nos", "size", "grade", "make", "type", "item", "material", "mm", "kg", "mtr", "supply"}

# unit: (kind, how many of the base unit)
_UNITS = {name: (kind, size) for kind, size, names in (
    ("mass", 1, "kg kgs kilogram kilograms"), ("mass", 1000, "mt mts ton tons tonne tonnes metricton metrictonne"), ("mass", 100, "qtl quintal quintals"),
    ("length", 1, "m mtr mtrs meter meters metre metres rmt rm runningmeter runningmetre"), ("length", 0.3048, "ft feet foot rft"),
    ("area", 1, "sqm sqmt sqmtr sqmeter m2 squaremeter squaremetre"), ("area", 0.09290304, "sqft sft squarefeet squarefoot"),
    ("volume", 1, "cum cumt cbm m3 cubicmeter cubicmetre"), ("volume", 0.028316847, "cft cubicfeet cubicfoot"),
    ("liquid", 1, "l lt ltr ltrs litre litres liter liters"), ("liquid", 1000, "kl kilolitre kiloliter"),
    ("piece", 1, "no nos number numbers pc pcs piece pieces each ea unit units"), ("bag", 1, "bag bags"), ("box", 1, "box boxes"),
    ("set", 1, "set sets"), ("roll", 1, "roll rolls"), ("packet", 1, "pkt pkts packet packets"), ("bundle", 1, "bdl bundle bundles"),
) for name in names.split()}


# ── units ────────────────────────────────────────────────────────

def _unit(name):
    key = re.sub(r"[^a-z0-9]", "", (name or "").lower())
    return _UNITS.get(key) or ((key, 1) if key else None)


def convert(qty, from_unit, to_unit):
    a, b = _unit(from_unit), _unit(to_unit)
    if qty is None or not a or not b or a[0] != b[0]:
        return None
    return qty if a[1] == b[1] else round(qty * a[1] / b[1], 4)


# ── names ────────────────────────────────────────────────────────

def _words(text, leave_out):
    """"TMT Bar 12MM Fe500D" -> {tmt, bar, 12, fe, 500, d}: letters and numbers apart, as suppliers write them in every way."""
    return [w for w in re.findall(r"[a-z]+|\d+(?:\.\d+)?", (text or "").lower()) if w not in leave_out]


def similarity(a, b, leave_out=frozenset(_EMPTY_WORDS)):
    """0 to 1. Sizes count most: a 12 mm bar is never a 16 mm bar, also when both are of grade 500. A number that only
    one side names (a grade the order leaves out) is no contradiction."""
    one, two = _words(a, leave_out), _words(b, leave_out)
    if not one or not two:
        return 0.0
    if one == two:
        return 1.0
    shared, shorter = set(one) & set(two), min(len(set(one)), len(set(two)))
    score = 0.65 * len(shared) / shorter + 0.35 * SequenceMatcher(None, " ".join(sorted(one)), " ".join(sorted(two))).ratio()
    numbers = {w for w in one if w[0].isdigit()}, {w for w in two if w[0].isdigit()}
    if numbers[0] - numbers[1] and numbers[1] - numbers[0]:
        score *= 0.4
    return round(min(score, 0.99), 3)


def match_existing_records(text, rows, name_of, least=0.6, most=5):
    """[(score, row)], the best first."""
    found = [(similarity(text, name_of(r), _COMPANY_WORDS), r) for r in rows]
    return sorted((f for f in found if f[0] >= least), key=lambda f: -f[0])[:most]


def match_lines(lines, rows, known=None):
    """
    lines  [{"description", "unit", "hsn"}]            of the document
    rows   [{"id", "code", "name", "note", "unit", "hsn"}]   of the order
    known  {words of a description: item code}          pairs that people confirmed before
    -> for each line (row id, score, why) or None. The surest pairs are taken first, each row once; a row is used again only
       for a line that is clearly the same item (two lots of one material).
    """
    pairs = []
    for n, line in enumerate(lines):
        remembered = (known or {}).get(line_key(line["description"]))
        for row in rows:
            fits = convert(1, line.get("unit"), row["unit"]) is not None
            if remembered and remembered == row["code"]:
                score, why = 1.01, "Matched this way before"      # before any name, however alike
            else:
                score = max(similarity(line["description"], row["name"]), 0.95 * similarity(line["description"], f"{row['name']} {row['note'] or ''}"))
                why = "Similar name"
                if line.get("hsn") and row["hsn"] and line["hsn"][:4] == row["hsn"][:4] and score >= 0.5:
                    score, why = min(score + 0.12, 0.99), "Similar name, same HSN"
                if not fits and line.get("unit") and row["unit"]:
                    score *= 0.8
            pairs.append((score, n, row["id"], why))
    if len(lines) == len(rows) == 1 and pairs[0][0] < 0.6:
        only = pairs[0]
        pairs = [(0.6, only[1], only[2], "The only line on both sides; the names differ")]
    out, used = [None] * len(lines), set()
    for again in (False, True):
        for score, n, row_id, why in sorted(pairs, key=lambda p: (-p[0], p[1])):
            if out[n] is None and score >= (0.85 if again else 0.5) and (again or row_id not in used):
                out[n] = (row_id, min(round(score * 100), 99), why)
                used.add(row_id)
    return out


def line_key(description):
    return " ".join(sorted(_words(description, _EMPTY_WORDS)))


# ── prices ───────────────────────────────────────────────────────

def analyse_price_variation(rate, earlier, limit_percent):
    """None, or {"usual", "percent", "unusual"}: the rate against the median of the earlier ones."""
    earlier = [float(e) for e in earlier if e]
    if not rate or not earlier:
        return None
    usual = median(earlier)
    percent = round((rate - usual) / usual * 100, 1)
    return {"usual": round(usual, 2), "percent": percent, "unusual": abs(percent) >= limit_percent}
