"""
GST amount of each selected GST row (IGST, or CGST + SGST) of a bill / note.

The stored percent has two decimals. On a bill with mixed rates the effective
rate is not a round figure (18% and 5% rows give e.g. 11.5123%), so
basic × stored percent drifts from the vendor's invoice. The amounts therefore
come from the rows themselves (notes) or from the amount shown on the screen
(purchase bill), checked against the percent.
"""
from decimal import Decimal, ROUND_HALF_UP

TWO = Decimal("0.01")


def _d(v):
    return Decimal(str(v or 0))


def _r(v):
    return v.quantize(TWO, rounding=ROUND_HALF_UP)


def bill_gst(basic_total, gst_lines):
    """[amount per gst_lines row] — the amount sent, when it agrees with
    basic × percent apart from the rounding of the percent; else the computed one."""
    basic = _d(basic_total)
    out = []
    for g in gst_lines:
        if not g.get("isSelected"):
            out.append(Decimal("0"))
            continue
        computed = _r(basic * _d(g.get("percent")) / 100)
        sent = _r(_d(g.get("gstAmount")))
        tolerance = max(Decimal("1"), basic * Decimal("0.0001"))
        out.append(sent if sent > 0 and abs(sent - computed) <= tolerance else computed)
    return out


def note_gst(basic_total, gst_lines, items):
    """[amount per gst_lines row] of a debit / credit note: Σ item basic × item
    GST %, whole on IGST or halved on CGST + SGST. Notes whose items carry no
    rate use the rate of the GST rows."""
    total = sum((_r(_d(i.get("basicAmount")) * _d(i.get("gstPercent")) / 100) for i in items), Decimal("0"))
    picked = [n for n, g in enumerate(gst_lines) if g.get("isSelected")]
    if total <= 0 or not picked:
        return bill_gst(basic_total, gst_lines)
    out = [Decimal("0")] * len(gst_lines)
    left = total
    for k, n in enumerate(picked):
        part = left if k == len(picked) - 1 else _r(total / len(picked))
        out[n] = part
        left -= part
    return out
