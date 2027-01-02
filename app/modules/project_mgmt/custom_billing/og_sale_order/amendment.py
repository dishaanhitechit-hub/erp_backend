"""
Sale Order amendments — add extra items to an Approved Sale Order, or change the
qty, rate or details of the items it has.

Flow
  Approved Sale Order → [Amend] → amendment (Draft) with new lines
  → Submit → same approvers as the Sale Order → final approval
  → the new lines are appended to the order (next Sl. No. of each table,
    tagged with amendment_id = "AMD-n"), changed lines get their new values
    in the same place, and the order totals follow.

The form's arranged sequence (new items, and existing ones too, can be dragged to any place) is
stored as it is and written on the order at approval. A deleted line stays
as a crossed-out row (qty and amount 0) with its number; a new item right under it takes
the number, so the other lines keep theirs.

Order lines are never really removed or renumbered (sl_no), because claim / certified bills
match them by Sl. No. and budgets / uncertain allocations by line id. Those
documents keep their own copy of qty and rate, so the ones already raised stay
exactly as they were; the next claim bill picks up the new lines and figures.

Rules
  * only an Approved, Active order can be amended
  * one open (Draft / Pending / Reback) amendment per order at a time
  * an existing line keeps its type and CC, and its place unless it was dragged. Its qty cannot go below what is
    already billed (Draft and pending bills count); once billed its Item Code and Unit
    are fixed too (certification matches by code). New values are for the next bills
  * a billed line cannot be deleted
  * qty may be 0 (an item kept for its rate only, or put on hold), unless the line is billed
  * an amendment lists changed lines in the order's sequence, then the new ones as entered
  * only a Sale Order creator of the project may raise / edit / submit / delete
  * approvers = the Sale Order's approvers (module "sale_order")
  * history is kept under module "sale_order_amendment"

Editing an Approved amendment (no new AMD number)
  The edit is a record of its own (revises_id) with the changes to the order as it is now. The order
  and the amendment stay as they are until the edit is approved by the same approvers; then the
  order is updated like for any amendment and the edit is merged into its amendment, which reads
  (and can be sent back) as if it had been raised that way. All rules above hold for an edit too.
  Lines that a later amendment added or changed can only be changed through that one.
"""

import json
from datetime import datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError

from app.extensions import db
from app.response import res
from app.models.user import User
from app.models.cc_code import CCCode
from app.models.ogSaleOrder import (
    OgSaleOrderMaster, OgSaleOrderItem, OgSaleOrderBoqItem,
    OgSaleOrderAmendment, OgSaleOrderAmendmentItem,
)
from app.modules.work_flow import (
    is_creator, is_current_approver, get_first_approver, get_next_approver,
    get_gap_level, create_history, get_history, get_approval_steps, get_my_approval_status,
)
from app.utils.row_lock import locked
from app.modules.project_mgmt.custom_billing.signed_qty import within

_APPROVAL = "sale_order"             # creators / approvers come from the Sale Order path
_HISTORY = "sale_order_amendment"    # approval_history.module_code for amendments
OPEN_STATUSES = ("Draft", "Reback")  # + any Pending_Lx
MAX_LINES = 1000
_TWO = Decimal("0.01")
_FOUR = Decimal("0.0001")
_MAX_QTY = Decimal("9999999999999")          # Numeric(17, 4)
_MAX_AMOUNT = Decimal("999999999999")        # Numeric(14, 2)
_ORDER_MODELS = {"non-boq": OgSaleOrderItem, "boq": OgSaleOrderBoqItem}
_DEAD_BILL = ("Rejected", "Cancelled", "Deleted")


def amd_label(seq):
    return f"AMD-{seq}" if seq else None


def _label(a):
    """AMD-1, or for an edit of it: AMD-1 edit"""
    return amd_label(a.amendment_seq) + (" edit" if a.revises_id else "")


def _is_open(status):
    return (status or "") in OPEN_STATUSES or (status or "").startswith("Pending")


def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _parse_date(val):
    if not val:
        return None
    for fmt in ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(str(val).strip(), fmt).date()
        except (ValueError, TypeError):
            continue
    return None


def _user(uid):
    try:
        return int(uid)
    except (TypeError, ValueError):
        return uid


def _name(u):
    return u.username if u else None


# ── serialisation ────────────────────────────────────────────────

def _item_payload(i, cc_map=None, serials=None, planned=None):
    change = i.change_sl_no is not None
    return {
        "remove":          bool(i.remove_line),
        "moved":           bool(i.moved),
        "oldSerial":       i.old_serial,
        "changeSlNo":      i.change_sl_no,
        "oldQty":          float(i.old_qty or 0) if change else None,
        "oldRate":         float(i.old_rate or 0) if change else None,
        "oldDetails":      i.old_details if change else None,
        # number in the order; while the amendment is open, the one it will have
        "orderSerial":     (planned or {}).get(_key(i.item_type, i.change_sl_no) if change else f"new|{i.sl_no}")
                           or (serials or {}).get((i.item_type, i.change_sl_no if change else i.so_item_sl_no)),
        # what this row adds to (or takes off) the order, with GST
        "addsBasic":       float((i.amount or 0) - (i.old_amount or 0 if change else 0)),
        "addsGst":         float((i.gst_amount or 0) - (i.old_gst_amount or 0 if change else 0)),
        "addsAmount":      float((i.amount or 0) + (i.gst_amount or 0)
                                 - ((i.old_amount or 0) + (i.old_gst_amount or 0) if change else 0)),
        "id":              i.id,
        "slNo":            i.sl_no,
        "type":            i.item_type,
        "itemCode":        i.item_code,
        "itemName":        i.item_name,
        "itemDescription": i.item_description,
        "unit":            i.unit,
        "orderQty":        float(i.order_qty or 0),
        "rate":            float(i.rate or 0),
        "amount":          float(i.amount or 0),
        "gstPercent":      float(i.gst_percent or 0),
        "gstAmount":       float(i.gst_amount or 0),
        "ccCode":          i.cc_code,
        "ccName":          (cc_map or {}).get(i.cc_code) if i.cc_code else None,
        "orderSlNo":       i.so_item_sl_no or i.change_sl_no,
    }


def amendment_payload(a, with_items=True, serials=None):
    so = a.og_sale_order
    out = {
        "id":               a.id,
        "seq":              a.amendment_seq,
        "label":            amd_label(a.amendment_seq),
        "editOf":           a.revises_id,
        "editNo":           a.revision_no or None,
        "amendmentNo":      a.amendment_no,
        "amendmentDate":    _fmt_date(a.amendment_date),
        "reason":           a.reason,
        "customerRef":      a.customer_ref,
        "attachment":       a.attachment,
        "ogSaleOrderId":    a.og_sale_order_id,
        "ogSaleOrderNo":    so.erp_no if so else None,
        "orderTitle":       so.order_title if so else None,
        "projectCode":      a.project_code,
        "basicAmount":      float(a.basic_amount or 0),
        "gstAmount":        float(a.gst_amount or 0),
        "totalAmount":      float(a.total_amount or 0),
        "orderTotalBefore": float(a.order_total_before) if a.order_total_before is not None else None,
        "orderTotalAfter":  float(a.order_total_after) if a.order_total_after is not None else None,
        "workflowStatus":   a.workflow_status,
        "currentLevel":     a.current_level,
        "locked":           a.locked,
        "itemCount":        len(a.items),
        "changeCount":      sum(1 for i in a.items if i.change_sl_no is not None and not i.remove_line),
        "removeCount":      sum(1 for i in a.items if i.remove_line),
        "createdBy":        _name(a.creator),
        "createdAt":        _fmt_date(a.created_at),
        "submittedBy":      _name(a.submitter),
        "submittedAt":      _fmt_date(a.submitted_at),
        "approvedBy":       _name(a.approver),
        "finalApprovedAt":  _fmt_date(a.final_approved_at),
        "rejectedBy":       _name(a.rejector),
        "rejectedAt":       _fmt_date(a.rejected_at),
    }
    if with_items:
        cc_codes = list({i.cc_code for i in a.items if i.cc_code})
        cc_map = {cc.cc_code: cc.cc_name for cc in CCCode.query.filter(CCCode.cc_code.in_(cc_codes)).all()} if cc_codes else {}
        serials = serials if serials is not None else _serials(so) if so else {}
        planned = _planned_serials(a) if so and _is_open(a.workflow_status) else {}
        out["items"] = [_item_payload(i, cc_map, serials, planned) for i in a.items]
        if planned:
            rows = _lines_by_key(so)
            out["sequence"] = [k for k in _sequence_of(a) if not _is_hidden_key(rows, k)]
    return out


# ── input ────────────────────────────────────────────────────────

def _num(v, label, *, max_value=None, required=True, negative=False):
    raw = str(v if v is not None else "").replace(",", "").strip()
    if raw == "":
        return (None, f"{label} is required") if required else (Decimal("0"), None)
    try:
        n = Decimal(raw)
    except InvalidOperation:
        return None, f"{label} '{v}' is not a number"
    if not n.is_finite() or (n < 0 and not negative):
        return None, f"{label} cannot be negative"
    if max_value is not None and abs(n) > max_value:
        return None, f"{label} cannot be more than {max_value}"
    return n, None


def _below_billed(qty, old, done):
    """The new qty is a cut that no longer covers what is billed (towards 0, for a negative line too)."""
    return (qty < old and qty < done) if done > 0 else (qty > old and qty > done) if done < 0 else False


def _q4(v):
    return Decimal(str(v or 0)).quantize(_FOUR, rounding=ROUND_HALF_UP)


def _trim(v):
    """1000.0000 → '1000' for messages."""
    return f"{_q4(v):f}".rstrip("0").rstrip(".")


def _type(v):
    t = str(v or "non-boq").strip().lower().replace("_", "-").replace(" ", "-")
    return "boq" if t == "boq" else "non-boq" if t in ("non-boq", "nonboq", "item") else None


def _serials(so):
    from .service import order_serials
    return order_serials(so)


# details of an existing line an amendment may change: key in the form → (column, label, max length)
_DETAILS = {
    "itemCode":        ("item_code", "Item Code", 50),
    "itemName":        ("item_name", "Item Name", 2000),
    "itemDescription": ("item_description", "Item Description", None),
    "unit":            ("unit", "Unit", 30),
}


def _squash(v):
    """Compare key of a text: Excel may change line breaks and double spaces, that is not an edit."""
    return " ".join(str(v or "").split())


def _details_of(o):
    return {**{k: getattr(o, col) for k, (col, _l, _n) in _DETAILS.items()},
            "gstPercent": float(o.gst_percent or 0)}


def _same_details(a, b):
    return all(_squash(a.get(k)) == _squash(b.get(k)) for k in _DETAILS) and \
        abs(float(a.get("gstPercent") or 0) - float(b.get("gstPercent") or 0)) < 0.005


def _set_details(o, d):
    for k, (col, _l, _n) in _DETAILS.items():
        setattr(o, col, d.get(k))
    o.gst_percent = Decimal(str(d.get("gstPercent") or 0))
    o.item_name_desc = d.get("itemName")


def _order_line_map(so):
    """{(type, sl_no): order line}"""
    return {(kind, r.sl_no): r for kind, rows in (("non-boq", so.items), ("boq", so.boq_items)) for r in rows}


def _removed_map(so):
    """{(type, sl_no): line} deleted by earlier amendments."""
    from .service import removed_lines
    return {(kind, r.sl_no): r for kind, r in removed_lines(so)}


def billed_qty(so):
    """{(type, sl_no): qty already billed} — the larger of claimed and certified (negative on a deduction line),
    every bill that is not rejected / cancelled (Draft and pending ones too)."""
    from app.models.billingMaster import BillingMaster, BillingItem, BillingBoqItem
    out = {}
    for kind, model in (("non-boq", BillingItem), ("boq", BillingBoqItem)):
        rows = (db.session.query(model.sl_no, BillingMaster.mode, func.sum(model.claim_qty))
                .join(BillingMaster, BillingMaster.id == model.billing_id)
                .filter(BillingMaster.og_sale_order_erp_no == so.erp_no,
                        BillingMaster.project_code == so.project_code,
                        func.coalesce(BillingMaster.workflow_status, "Draft").notin_(_DEAD_BILL))
                .group_by(model.sl_no, BillingMaster.mode).all())
        for sl, _mode, qty in rows:
            out[(kind, sl)] = max(out.get((kind, sl), Decimal("0")), Decimal(str(qty or 0)), key=abs)
    return out


def _not_editable(a):
    """{(type, sl_no): reason} — order lines an edit of the approved amendment `a` must leave alone."""
    so, out = a.og_sale_order, {}
    later = {x.id: amd_label(x.amendment_seq) for x in so.amendments
             if x.workflow_status == "Approved" and x.amendment_seq > a.amendment_seq}
    own = {(i.item_type, i.so_item_sl_no) for i in a.items if i.change_sl_no is None}
    for k, r in _order_line_map(so).items():
        if r.amendment_id in later:
            out[k] = f"was added by {later[r.amendment_id]}, edit that one"
        elif r.amendment_id == a.id and k not in own:
            out[k] = "was edited on the order itself after this amendment"
    for x in so.amendments:
        if x.id in later:
            out.update({(i.item_type, i.change_sl_no): f"was changed by {later[x.id]}, edit that one"
                        for i in x.items if i.change_sl_no is not None})
    return out


def _parse_change(r, order_lines, billed, seen, serials, can_move, fixed=None):
    """A row that changes an order line → (line, errors). Its type and CC stay the order's."""
    try:
        sl = int(str(r.get("changeSlNo")).strip())
    except ValueError:
        return None, [f"Order SL No '{r.get('changeSlNo')}' is not a whole number"]
    t = _type(r.get("type"))
    if t is None:
        return None, ["Type must be BOQ or Non-BOQ"]
    o = order_lines.get((t, sl))
    if o is None:
        return None, [f"{'BOQ' if t == 'boq' else 'Non-BOQ'} line {sl} is not on this order"]
    name = f"SL {serials[(t, sl)]}"
    if (t, sl) in seen:
        return None, [f"{name} is changed more than once"]
    seen.add((t, sl))
    if fixed and (t, sl) in fixed:
        return None, [f"{name} {fixed[(t, sl)]}"]
    if r.get("remove") in (True, "true", 1, "1"):
        done = billed.get((t, sl), Decimal("0"))
        if done:
            return None, [f"{name} cannot be deleted, {_trim(done)} is already billed"]
        old = _details_of(o)
        return {
            "type": t, "itemCode": o.item_code, "itemName": o.item_name, "itemDescription": o.item_description,
            "unit": o.unit, "serial": serials[(t, sl)], "remove": True, "ccCode": o.cc_code,
            "qty": Decimal("0"), "rate": _q4(o.rate), "gst": Decimal(str(o.gst_percent or 0)),
            "amount": Decimal("0"), "gstAmount": Decimal("0"),
            "oldDetails": old, "changeSlNo": sl, "oldQty": _q4(o.order_qty), "oldRate": _q4(o.rate),
            "oldAmount": Decimal(str(o.amount or 0)), "oldGstAmount": Decimal(str(o.gst_amount or 0)),
        }, []

    qty, e1 = _num(r.get("orderQty"), "Qty", max_value=_MAX_QTY, negative=True)
    rate, e2 = _num(r.get("rate"), "Rate", max_value=_MAX_QTY)
    errs = [e for e in (e1, e2) if e]
    if errs:
        return None, errs
    qty, rate, old_qty, old_rate = _q4(qty), _q4(rate), _q4(o.order_qty), _q4(o.rate)
    done = billed.get((t, sl), Decimal("0"))
    if _below_billed(qty, old_qty, done):
        errs.append(f"Qty cannot be {'less' if done > 0 else 'more'} than {_trim(done)}, already billed")

    old = _details_of(o)
    new = dict(old)
    for k, (_col, label, size) in _DETAILS.items():
        if k not in r or _squash(r.get(k)) == _squash(old[k]):
            continue
        new[k] = str(r.get(k) or "").strip() or None
        if size and len(new[k] or "") > size:
            errs.append(f"{label} is longer than {size} characters")
        if done and k in ("itemCode", "unit"):
            errs.append(f"{label} cannot change, the item is already billed")
    if not new["itemName"]:
        errs.append("Item Name is required")
    if str(r.get("gstPercent") if r.get("gstPercent") is not None else "").strip():
        g, e = _num(r.get("gstPercent"), "GST %", max_value=100)
        if e:
            errs.append(e)
        else:
            new["gstPercent"] = float(g.quantize(_TWO, rounding=ROUND_HALF_UP))
    unchanged = qty == old_qty and rate == old_rate and _same_details(old, new)
    moved = can_move and r.get("moved") in (True, "true", 1, "1")
    if unchanged and not moved:
        errs.append(f"Nothing is changed on {name}")
    gst = Decimal(str(new["gstPercent"]))
    amount = qty * rate
    if abs(amount) > _MAX_AMOUNT:
        errs.append("Amount is too large")
    if errs:
        return None, errs
    return {
        "type": t, "itemCode": new["itemCode"], "itemName": new["itemName"],
        "itemDescription": new["itemDescription"], "unit": new["unit"], "serial": serials[(t, sl)],
        "moved": moved, "onlyMoved": unchanged,
        "oldDetails": old, "qty": qty, "rate": rate, "gst": gst, "ccCode": o.cc_code,
        "amount": amount.quantize(_TWO, rounding=ROUND_HALF_UP),
        "gstAmount": (amount * gst / 100).quantize(_TWO, rounding=ROUND_HALF_UP),
        "changeSlNo": sl, "oldQty": old_qty, "oldRate": old_rate,
        "oldAmount": Decimal(str(o.amount or 0)), "oldGstAmount": Decimal(str(o.gst_amount or 0)),
    }, []


def _is_change(r):
    return str(r.get("changeSlNo") if r.get("changeSlNo") is not None else "").strip() != ""


def _parse_lines(raw, so, sequence=None, edit_of=None):
    """edit_of: the approved amendment these lines edit.
    → (lines, errors, row_errors). Each line keeps the same maths as the Sale Order form.
    row_errors: [{"index": position in the rows sent, "errors": [...]}]"""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw or "[]")
        except ValueError:
            return [], ["Items are not valid JSON"], []
    raw = [r for r in (raw or []) if isinstance(r, dict)
           and (_is_change(r) or str(r.get("itemName") or "").strip() or str(r.get("itemCode") or "").strip())]
    if not raw:
        return [], [] if edit_of else ["Add at least one item"], []     # an edit may change only the date, reason …
    if len(raw) > MAX_LINES:
        return [], [f"Too many items (max {MAX_LINES})"], []

    lines, errors, row_errors = [], [], []

    def bad(n, errs):
        errors.append(f"Item {n}: " + "; ".join(errs))
        row_errors.append({"index": n - 1, "errors": errs})

    any_change = any(_is_change(r) or r.get("placeSlNo") for r in raw)
    gone = _removed_map(so) if any_change else {}
    order_lines = _order_line_map(so) if any_change else {}
    billed = billed_qty(so) if any_change else {}
    serials = _serials(so) if any_change else {}
    fixed = _not_editable(edit_of) if edit_of else None
    seen = set()
    codes = {str(r.get("ccCode") or "").strip() for r in raw if not _is_change(r)} - {""}
    known_cc = {c for (c,) in db.session.query(CCCode.cc_code).filter(CCCode.cc_code.in_(codes))} if codes else set()

    for n, r in enumerate(raw, start=1):
        if _is_change(r):
            line, errs = _parse_change(r, order_lines, billed, seen, serials, sequence is not None, fixed)
            if errs:
                bad(n, errs)
            else:
                lines.append(line)
            continue
        t = _type(r.get("type"))
        name = str(r.get("itemName") or "").strip()
        code = str(r.get("itemCode") or "").strip()
        unit = str(r.get("unit") or "").strip()
        cc = str(r.get("ccCode") or "").strip()
        qty, e1 = _num(r.get("orderQty"), "Qty", max_value=_MAX_QTY, negative=True)
        rate, e2 = _num(r.get("rate"), "Rate", max_value=_MAX_QTY)
        gst, e3 = _num(r.get("gstPercent"), "GST %", max_value=100, required=False)
        errs = [e for e in (e1, e2, e3) if e]
        if t is None:
            errs.append("Type must be BOQ or Non-BOQ")
        if not name:
            errs.append("Item Name is required")
        for label, val, size in (("Item Name", name, 2000), ("Item Code", code, 50), ("Unit", unit, 30)):
            if len(val) > size:
                errs.append(f"{label} is longer than {size} characters")
        place = None
        if r.get("placeSlNo"):
            try:
                place = (_type(r.get("placeType")), int(r["placeSlNo"]))
            except (TypeError, ValueError):
                place = (None, None)
            if place not in order_lines and place not in gone:
                errs.append("The place chosen for this item is not on the order")
        if cc and cc not in known_cc:
            errs.append(f"CC Code '{cc}' is not in the CC master")
        if not (e1 or e2) and abs(qty * rate) > _MAX_AMOUNT:
            errs.append("Amount is too large")
        if errs:
            bad(n, errs)
            continue
        amount = qty * rate
        lines.append({
            "type": t, "itemCode": code or None, "itemName": name,
            "itemDescription": (str(r.get("itemDescription") or "").strip() or None),
            "unit": unit or None,
            "qty": qty, "rate": rate, "gst": gst, "amount": amount, "gstAmount": amount * gst / 100,
            "ccCode": cc or None,
            **({"place": place} if place else {}),
        })
    if not errors and lines and all(ln.get("remove") for ln in lines) \
            and len(lines) == len(so.items) + len(so.boq_items):
        errors.append("An order needs at least one item, so all of them cannot be deleted")
    if not errors:
        if sequence is not None:
            arranged, err = _read_sequence(sequence, so, lines)
            if err:
                return [], [err], []
            for n, ln in enumerate(lines, start=1):
                if ln.get("onlyMoved") and not ln["moved"]:
                    bad(n, [f"Nothing is changed on SL {ln['serial']}"])
        else:
            arranged = _sequence_from_places(so, [
                (f"new|{n}", _key(*ln["place"]) if ln.get("place") else None)
                for n, ln in enumerate(lines) if not ln.get("changeSlNo")])
        at = {k: n for n, k in enumerate(arranged)}
        for n, ln in enumerate(lines):
            ln["key"] = _key(ln["type"], ln["changeSlNo"]) if ln.get("changeSlNo") else f"new|{n}"
            ln["at"] = at[ln["key"]]
        if lines:
            lines[0]["sequence"] = arranged
    return lines, errors, row_errors


def _set_lines(a, lines):
    a.items.clear()
    db.session.flush()
    basic = gst = Decimal("0")
    sequence = next((ln["sequence"] for ln in lines if ln.get("sequence")), None)
    lines = sorted(lines, key=lambda ln: ln["at"])             # listed as arranged
    named = {ln["key"]: f"new|{sl}" for sl, ln in enumerate(lines, start=1) if not ln.get("changeSlNo")}
    a.sequence = [named.get(k, k) for k in sequence] if sequence else None
    for sl, ln in enumerate(lines, start=1):
        a.items.append(OgSaleOrderAmendmentItem(
            sl_no=sl, item_type=ln["type"], item_code=ln["itemCode"], item_name=ln["itemName"],
            item_description=ln["itemDescription"], unit=ln["unit"], order_qty=ln["qty"],
            rate=ln["rate"], amount=ln["amount"], gst_percent=ln["gst"], gst_amount=ln["gstAmount"],
            cc_code=ln.get("ccCode"), change_sl_no=ln.get("changeSlNo"),
            old_qty=ln.get("oldQty"), old_rate=ln.get("oldRate"),
            old_amount=ln.get("oldAmount"), old_gst_amount=ln.get("oldGstAmount"), old_details=ln.get("oldDetails"),
            remove_line=bool(ln.get("remove")), moved=bool(ln.get("moved")), old_serial=ln.get("serial"),
        ))
        basic += ln["amount"] - ln.get("oldAmount", 0)
        gst += ln["gstAmount"] - ln.get("oldGstAmount", 0)
    a.basic_amount = basic.quantize(_TWO, rounding=ROUND_HALF_UP)
    a.gst_amount = gst.quantize(_TWO, rounding=ROUND_HALF_UP)
    a.total_amount = a.basic_amount + a.gst_amount


def _upload(file, a):
    if not file or not getattr(file, "filename", None):
        return None
    from app.cloudinary_uploader import upload_file_to_bunny
    return upload_file_to_bunny(file=file, mainFolder="og_sale_order",
                                subFolder=f"{a.og_sale_order.erp_no}/amendments",
                                fileName=f"AMD-{a.amendment_seq}")


def _open_amendment(so_id, exclude_id=None):
    q = OgSaleOrderAmendment.query.filter(OgSaleOrderAmendment.og_sale_order_id == so_id)
    if exclude_id:
        q = q.filter(OgSaleOrderAmendment.id != exclude_id)
    return next((a for a in q.all() if _is_open(a.workflow_status)), None)


def amend_block_reason(so, user_id=None):
    """Why this order cannot be amended now (None = it can)."""
    if so.workflow_status != "Approved" or (so.status or "Active") != "Active":
        return "Only an Approved, Active Sale Order can be amended"
    open_a = _open_amendment(so.id)
    if open_a:
        return f"{_label(open_a)} is still {open_a.workflow_status} — finish it first"
    if user_id is not None and not is_creator(so.project_code, _APPROVAL, user_id):
        return "You are not a Sale Order creator for this project"
    return None


# ══════════════════════════════════════════════════════════════════
# LIST (per order) / DETAIL
# ══════════════════════════════════════════════════════════════════

def list_amendments(so_id, user_id):
    try:
        so = OgSaleOrderMaster.query.get(so_id)
        if not so:
            return res("Sale Order not found", [], 404)
        approved = [a for a in so.amendments if a.workflow_status == "Approved"]
        original_total = float(so.total_amount or 0) - sum(float(a.total_amount or 0) for a in approved)
        reason = amend_block_reason(so, user_id)
        serials = _serials(so)
        return res("Amendments fetched", {
            "ogSaleOrderId":   so.id,
            "ogSaleOrderNo":   so.erp_no,
            "workflowStatus":  so.workflow_status,
            "originalDate":    _fmt_date(so.og_sale_order_date),
            "originalTotal":   round(original_total, 2),
            "currentTotal":    float(so.total_amount or 0),
            "canAmend":        reason is None,
            "cannotAmendReason": reason,
            "isCreator":       is_creator(so.project_code, _APPROVAL, user_id),
            "amendments":      [{**amendment_payload(a, serials=serials),
                                 "edits": [amendment_payload(e, serials=serials) for e in so.amendments
                                           if e.revises_id == a.id]}
                                for a in so.amendments if not a.revises_id],
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def get_order_lines(so_id):
    """The order's lines as they are now, with the qty already billed — for the amend form and its Excel."""
    try:
        so = OgSaleOrderMaster.query.get(so_id)
        if not so:
            return res("Sale Order not found", [], 404)
        from .service import _order_lines, _removed_payload
        billed = billed_qty(so)
        items, boq = _order_lines(so)
        lines = [{**r, "type": kind, "billedQty": float(billed.get((kind, r["slNo"]), 0))}
                 for kind, rows in (("non-boq", items), ("boq", boq)) for r in rows]
        lines.sort(key=lambda r: r["serial"])
        return res("Order lines fetched", {
            "ogSaleOrderNo": so.erp_no,
            "totalAmount":   float(so.total_amount or 0),
            "lines":         lines,
            "removedLines":  _removed_payload(so),
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def get_amendment(amd_id):
    a = OgSaleOrderAmendment.query.get(amd_id)
    if not a:
        return res("Amendment not found", [], 404)
    return res("Amendment fetched", amendment_payload(a), 200)


# ══════════════════════════════════════════════════════════════════
# CREATE / EDIT / DELETE  (creator, Draft / Reback)
# ══════════════════════════════════════════════════════════════════

def create_amendment(so_id, form, files, user_id):
    try:
        so = (OgSaleOrderMaster.query.filter_by(id=so_id).with_for_update().first())
        if not so:
            return res("Sale Order not found", [], 404)
        reason = amend_block_reason(so, user_id)
        if reason:
            return res(reason, [], 403 if "creator" in reason else 400)

        amd_date = _parse_date(form.get("amendmentDate"))
        if not amd_date:
            return res("Amendment Date is required", [], 400)
        if so.og_sale_order_date and amd_date < so.og_sale_order_date:
            return res("Amendment Date cannot be before the Sale Order date", [], 400)
        why = (form.get("reason") or "").strip()
        if not why:
            return res("Reason is required", [], 400)
        lines, errors, row_errors = _parse_lines(form.get("items"), so, form.get("sequence"))
        if errors:
            return res(errors[0], {"errors": errors, "rowErrors": row_errors}, 400)

        seq = (db.session.query(func.max(OgSaleOrderAmendment.amendment_seq))
               .filter(OgSaleOrderAmendment.og_sale_order_id == so.id).scalar() or 0) + 1
        a = OgSaleOrderAmendment(
            og_sale_order_id=so.id, amendment_seq=seq, amendment_no=f"{so.erp_no}/AMD-{seq}",
            amendment_date=amd_date, reason=why, customer_ref=(form.get("customerRef") or "").strip()[:100] or None,
            project_code=so.project_code, workflow_status="Draft", current_level=0, locked=False,
            created_by=user_id, updated_by=user_id,
        )
        a.og_sale_order = so
        db.session.add(a)
        _set_lines(a, lines)
        a.attachment = _upload((files or {}).get("attachment"), a)
        db.session.commit()
        return res(f"{amd_label(seq)} created as Draft", amendment_payload(a), 201)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def _header_changed(e):
    a = e.revises
    return bool(e.attachment) or any(getattr(e, c) != getattr(a, c)
                                     for c in ("amendment_date", "reason", "customer_ref"))


def revise_amendment(amd_id, form, files, user_id):
    """Edit an Approved amendment: saved as a Draft edit beside it. The order changes on its approval."""
    try:
        a = locked(OgSaleOrderAmendment, amd_id)
        if not a:
            return res("Amendment not found", [], 404)
        so = OgSaleOrderMaster.query.filter_by(id=a.og_sale_order_id).with_for_update().first()
        db.session.refresh(a)
        if a.revises_id or a.workflow_status != "Approved":
            return res("Only an Approved amendment can be edited this way", [], 400)
        reason = amend_block_reason(so, user_id)
        if reason:
            return res(reason, [], 403 if "creator" in reason else 400)

        amd_date = _parse_date(form.get("amendmentDate"))
        if not amd_date:
            return res("Amendment Date is required", [], 400)
        if so.og_sale_order_date and amd_date < so.og_sale_order_date:
            return res("Amendment Date cannot be before the Sale Order date", [], 400)
        why = (form.get("reason") or "").strip()
        if not why:
            return res("Reason is required", [], 400)
        lines, errors, row_errors = _parse_lines(form.get("items"), so, form.get("sequence"), edit_of=a)
        if errors:
            return res(errors[0], {"errors": errors, "rowErrors": row_errors}, 400)

        n = (db.session.query(func.max(OgSaleOrderAmendment.revision_no))
             .filter(OgSaleOrderAmendment.og_sale_order_id == so.id,
                     OgSaleOrderAmendment.amendment_seq == a.amendment_seq).scalar() or 0) + 1
        e = OgSaleOrderAmendment(
            og_sale_order_id=so.id, amendment_seq=a.amendment_seq, revises_id=a.id, revision_no=n,
            amendment_no=f"{a.amendment_no} (edit {n})"[:60],
            amendment_date=amd_date, reason=why, customer_ref=(form.get("customerRef") or "").strip()[:100] or None,
            project_code=so.project_code, workflow_status="Draft", current_level=0, locked=False,
            created_by=user_id, updated_by=user_id,
        )
        e.og_sale_order, e.revises = so, a
        db.session.add(e)
        _set_lines(e, lines)
        e.attachment = _upload((files or {}).get("attachment"), e)
        if not lines and not _header_changed(e):
            db.session.rollback()
            return res("Nothing is changed", [], 400)
        db.session.commit()
        return res(f"Edit of {amd_label(a.amendment_seq)} saved as Draft", amendment_payload(e), 201)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def edit_amendment(amd_id, form, files, user_id):
    try:
        a = locked(OgSaleOrderAmendment, amd_id)
        if not a:
            return res("Amendment not found", [], 404)
        if a.workflow_status not in OPEN_STATUSES:
            return res("Only a Draft or Reback amendment can be edited", [], 400)
        if not is_creator(a.project_code, _APPROVAL, user_id):
            return res("You are not a Sale Order creator for this project", [], 403)

        if form.get("amendmentDate"):
            d = _parse_date(form.get("amendmentDate"))
            if not d:
                return res("Amendment Date is not valid", [], 400)
            if a.og_sale_order.og_sale_order_date and d < a.og_sale_order.og_sale_order_date:
                return res("Amendment Date cannot be before the Sale Order date", [], 400)
            a.amendment_date = d
        if form.get("reason") is not None:
            why = (form.get("reason") or "").strip()
            if not why:
                return res("Reason is required", [], 400)
            a.reason = why
        if form.get("customerRef") is not None:
            a.customer_ref = (form.get("customerRef") or "").strip()[:100] or None
        if form.get("items") is not None:
            lines, errors, row_errors = _parse_lines(form.get("items"), a.og_sale_order, form.get("sequence"),
                                                     edit_of=a.revises)
            if errors:
                return res(errors[0], {"errors": errors, "rowErrors": row_errors}, 400)
            _set_lines(a, lines)
        new_file = _upload((files or {}).get("attachment"), a)
        if new_file:
            a.attachment = new_file
        elif form.get("clearAttachment") == "true":
            a.attachment = None
        if a.revises_id and not a.items and not _header_changed(a):
            db.session.rollback()
            return res("Nothing is changed", [], 400)
        a.updated_by = user_id
        a.updated_at = datetime.utcnow()
        db.session.commit()
        return res("Amendment saved", amendment_payload(a), 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def delete_amendment(amd_id, user_id):
    try:
        a = locked(OgSaleOrderAmendment, amd_id)
        if not a:
            return res("Amendment not found", [], 404)
        if a.workflow_status not in OPEN_STATUSES:
            return res("Only a Draft or Reback amendment can be deleted", [], 400)
        if not is_creator(a.project_code, _APPROVAL, user_id):
            return res("You are not a Sale Order creator for this project", [], 403)
        label = _label(a)
        db.session.delete(a)
        db.session.commit()
        return res(f"{label} deleted", {"id": amd_id}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# APPLY / UNDO on the order
# ══════════════════════════════════════════════════════════════════

def _check_changes(a):
    """The changed lines must still be as they were when the amendment was saved, and the new
    qty must cover bills raised since. Raises ValueError. → {change_sl_no key: order line}"""
    changes = [i for i in a.items if i.change_sl_no is not None]
    if not changes:
        return {}
    so = a.og_sale_order
    order_lines, billed, serials = _order_line_map(so), billed_qty(so), _serials(so)
    for i in changes:
        k = (i.item_type, i.change_sl_no)
        name = f"SL {serials.get(k, i.change_sl_no)}"
        o = order_lines.get(k)
        if o is None or _q4(o.order_qty) != _q4(i.old_qty) or _q4(o.rate) != _q4(i.old_rate) \
                or (i.old_details and not _same_details(_details_of(o), i.old_details)):
            raise ValueError(f"{name} of the order has changed since this amendment was saved — "
                             "send it back, then save it again")
        done = billed.get(k, Decimal("0"))
        if i.remove_line and done:
            raise ValueError(f"{name} cannot be deleted, {_trim(done)} is already billed")
        if _below_billed(_q4(i.order_qty), _q4(i.old_qty), done):
            raise ValueError(f"{name}: qty cannot be changed to {_trim(i.order_qty)}, {_trim(done)} is already billed")
        if i.old_details and done:
            for col, label in (("item_code", "Item Code"), ("unit", "Unit")):
                if _squash(getattr(o, col)) != _squash(getattr(i, col)):
                    raise ValueError(f"{name}: {label} cannot change, the item is already billed")
    return order_lines


# ── sequence: where every line and new item goes ─────────────────

def _key(kind, sl):
    return f"{kind}|{sl}"


def _lines_by_key(so):
    """{'boq|1': line} of the whole order in its sequence, deleted lines too."""
    from .service import lines_in_sequence
    return {_key(k, r.sl_no): r for k, r in lines_in_sequence(so)}


def _is_hidden(r):
    """A deleted line whose number another item has: not shown anywhere."""
    return bool(r.removed_by_amendment_id and r.place_taken)


def _with_hidden(sequence, rows):
    """Puts the hidden lines back, each in front of the line that followed it."""
    out, order = list(sequence), list(rows)
    for n in range(len(order) - 1, -1, -1):
        if _is_hidden(rows[order[n]]):
            follower = order[n + 1] if n + 1 < len(order) else None
            out.insert(out.index(follower) if follower in out else len(out), order[n])
    return out


def _in_order(serials):
    return all(a < b for a, b in zip(serials, serials[1:]))


def _read_sequence(raw, so, lines):
    """The arranged sequence posted by the form → (sequence with 'new|<index in lines>', error).
    Lines that were not dragged must still be in the order's own sequence."""
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            raw = None
    rows = _lines_by_key(so)
    shown = [k for k, r in rows.items() if not _is_hidden(r)]
    new = {f"new|{n}" for n, ln in enumerate(lines) if not ln.get("changeSlNo")}
    if not isinstance(raw, list) or len(raw) != len(shown) + len(new) or set(raw) != set(shown) | new:
        return None, "The order's items changed meanwhile. Close this form and open it again."
    at = {k: n for n, k in enumerate(shown)}
    moved = {_key(ln["type"], ln["changeSlNo"]): ln for ln in lines if ln.get("moved")}
    still = [k for k in raw if k in at and k not in moved]
    if not _in_order([at[k] for k in still]):
        return None, "An item has another place than before but is not marked as moved. Close this form and open it again."
    for k, ln in moved.items():                                # dragged, but back where it was
        ln["moved"] = not _in_order([at[x] for x in raw if x in at and (x == k or x not in moved)])
    return _with_hidden(raw, rows), None


def _sequence_from_places(so, new):
    """For rows without an arranged sequence. new: [(key, place key or None)]"""
    out, last_under = list(_lines_by_key(so)), {}
    for key, place in new:
        if place in out:
            out.insert(out.index(last_under.get(place, place)) + 1, key)
            last_under[place] = key
        else:
            out.append(key)
    return out


def _sequence_of(a):
    """The amendment's sequence, checked against the order as it is now. Raises ValueError."""
    so = a.og_sale_order
    rows = _lines_by_key(so)
    if a.sequence:
        if set(k for k in a.sequence if not k.startswith("new|")) != set(rows):
            raise ValueError("The order's items have changed since this amendment was saved — "
                             "send it back, then save it again")
        return a.sequence
    return _sequence_from_places(so, [
        (f"new|{i.sl_no}", _key(i.place_type, i.place_sl_no) if i.place_sl_no else None)
        for i in a.items if i.change_sl_no is None])


def _planned_serials(a):
    """{key: number} the lines and new items will have once this open amendment is approved."""
    try:
        sequence = _sequence_of(a)
    except ValueError:
        return {}
    rows = _lines_by_key(a.og_sale_order)
    deleted = {k for k, r in rows.items() if r.removed_by_amendment_id}
    deleted |= {_key(i.item_type, i.change_sl_no) for i in a.items if i.remove_line}
    out, n = {}, 0
    for at, k in enumerate(sequence):
        follower = sequence[at + 1] if at + 1 < len(sequence) else ""
        if k in deleted and (follower.startswith("new|") or _is_hidden_key(rows, k)):
            out[k] = n + 1
            continue
        n += 1
        out[k] = n
    return out


def _is_hidden_key(rows, k):
    return k in rows and _is_hidden(rows[k])


def _place_lines(so, a, sequence, added):
    """Approval: writes the arranged sequence on the order. added: {'new|n': new line}"""
    rows = _lines_by_key(so)
    a.old_places = {k: [str(r.position) if r.position is not None else None, bool(r.place_taken)]
                    for k, r in rows.items() if k in set(sequence)}
    for n, k in enumerate(sequence, start=1):
        r = added.get(k) or rows[k]
        r.position = n
        if r.removed_by_amendment_id and n < len(sequence) and sequence[n] in added:
            r.place_taken = True                               # the new item right under it has its number
    db.session.flush()
    db.session.expire(so, ["items", "boq_items"])


def _restore_places(so, a):
    """Undo: every line back to the place it had before the approval."""
    db.session.flush()
    db.session.expire(so, ["items", "boq_items"])              # deleted lines are back in, added ones gone
    if a.old_places:
        for k, r in _lines_by_key(so).items():
            if k in a.old_places:
                position, r.place_taken = a.old_places[k]
                r.position = Decimal(position) if position is not None else None
        a.old_places = None
        db.session.flush()
        db.session.expire(so, ["items", "boq_items"])
        return
    # approved before places were kept: only which deleted lines have a successor can change
    db.session.flush()
    q = (db.session.query(OgSaleOrderAmendmentItem.place_type, OgSaleOrderAmendmentItem.place_sl_no)
         .join(OgSaleOrderAmendment, OgSaleOrderAmendment.id == OgSaleOrderAmendmentItem.amendment_id)
         .filter(OgSaleOrderAmendment.og_sale_order_id == so.id, OgSaleOrderAmendmentItem.place_sl_no.isnot(None)))
    q = q.filter(OgSaleOrderAmendment.workflow_status == "Approved", OgSaleOrderAmendment.id != a.id)
    taken = {(t, sl) for t, sl in q.all()}
    for k, r in _removed_map(so).items():
        r.place_taken = k in taken
    db.session.flush()
    db.session.expire(so, ["items", "boq_items"])


def _apply_to_order(a):
    """Final approval: add the new lines, change or delete the others and move the order's totals.
    Caller commits."""
    so = OgSaleOrderMaster.query.filter_by(id=a.og_sale_order_id).with_for_update().first()
    if so.workflow_status != "Approved":
        raise ValueError(f"Sale Order {so.erp_no} is {so.workflow_status}, not Approved — cannot add the items now")

    order_lines = _check_changes(a)
    sequence, added = _sequence_of(a), {}
    next_sl = {}
    for kind, model in _ORDER_MODELS.items():
        next_sl[kind] = (db.session.query(func.max(model.sl_no))
                         .filter(model.og_sale_order_id == so.id).scalar() or 0)
    for i in a.items:
        if i.change_sl_no is not None:
            line = order_lines[(i.item_type, i.change_sl_no)]
            line.order_qty, line.rate = i.order_qty, i.rate
            line.amount, line.gst_amount = i.amount, i.gst_amount
            if i.remove_line:
                line.removed_by_amendment_id = a.id
            elif i.old_details:
                _set_details(line, _details_of(i))
            i.so_item_id, i.so_item_sl_no = line.id, line.sl_no
            continue
        model = _ORDER_MODELS[i.item_type]
        next_sl[i.item_type] += 1
        line = model(
            og_sale_order_id=so.id, sl_no=next_sl[i.item_type], position=None, item_code=i.item_code,
            item_name=i.item_name, item_description=i.item_description, item_name_desc=i.item_name,
            unit=i.unit, order_qty=i.order_qty, rate=i.rate, amount=i.amount,
            gst_percent=i.gst_percent, gst_amount=i.gst_amount, cc_code=i.cc_code,
            amendment_id=a.id,
        )
        db.session.add(line)
        db.session.flush()
        added[f"new|{i.sl_no}"] = line
        i.so_item_id, i.so_item_sl_no = line.id, line.sl_no

    db.session.flush()
    db.session.expire(so, ["items", "boq_items"])
    _place_lines(so, a, sequence, added)
    a.order_total_before = so.total_amount or 0
    so.basic_amount = (so.basic_amount or 0) + (a.basic_amount or 0)
    so.gst_amount = (so.gst_amount or 0) + (a.gst_amount or 0)
    so.total_amount = so.basic_amount + so.gst_amount
    a.order_total_after = so.total_amount
    so.updated_at = datetime.utcnow()


_VALUES = ("item_code", "item_name", "item_description", "unit", "order_qty", "rate", "amount",
           "gst_percent", "gst_amount", "cc_code")
_KEPT = ("item_type", "change_sl_no", "old_qty", "old_rate", "old_amount", "old_gst_amount", "old_details",
         "remove_line", "moved", "old_serial", "so_item_id", "so_item_sl_no")


def _put_after(target, keys, order):
    """target with `keys` at the place they have in `order`: after the nearest item above that it knows."""
    out = [k for k in target if k not in keys]
    for n, k in enumerate(order):
        if k in keys:
            above = next((x for x in reversed(order[:n]) if x in out), None)
            out.insert(out.index(above) + 1 if above else 0, k)
    return out


def _merge_edit(e):
    """An approved edit, already applied to the order: its amendment takes over the edit's lines, so it
    can be sent back (or edited again) as if it had been raised this way. Caller commits."""
    a, so = e.revises, e.og_sale_order
    for model in _ORDER_MODELS.values():
        for r in model.query.filter(db.or_(model.amendment_id == e.id, model.removed_by_amendment_id == e.id)):
            if r.amendment_id == e.id:
                r.amendment_id = a.id
            if r.removed_by_amendment_id == e.id:
                r.removed_by_amendment_id = a.id
    db.session.flush()

    added = {(i.item_type, i.so_item_sl_no): i for i in a.items if i.change_sl_no is None}
    changed = {(i.item_type, i.change_sl_no): i for i in a.items if i.change_sl_no is not None}
    for i in e.items:
        k = (i.item_type, i.so_item_sl_no)
        mine = added.get(k) or changed.get(k)
        if i.change_sl_no is None or mine is None:
            a.items.append(OgSaleOrderAmendmentItem(sl_no=0, **{c: getattr(i, c) for c in _VALUES + _KEPT}))
            continue
        if k in added and i.remove_line:
            a.items.remove(mine)                               # the line stays on the order, crossed out
            continue
        for c in _VALUES:
            setattr(mine, c, getattr(i, c))
        if k in changed:
            mine.remove_line, mine.moved = i.remove_line, bool(mine.moved or i.moved)
            same = (_q4(i.order_qty) == _q4(mine.old_qty) and _q4(i.rate) == _q4(mine.old_rate)
                    and (not mine.old_details or _same_details(_details_of(i), mine.old_details)))
            if same and not mine.remove_line and not mine.moved:
                a.items.remove(mine)                           # back to what it was before the amendment

    rows = _lines_by_key(so)
    order = list(rows)
    at = {k: n for n, k in enumerate(order)}
    a.items.sort(key=lambda i: at.get(_key(i.item_type, i.so_item_sl_no), len(at)))
    for n, i in enumerate(a.items, start=1):
        i.sl_no = n

    a.basic_amount = (a.basic_amount or 0) + (e.basic_amount or 0)
    a.gst_amount = (a.gst_amount or 0) + (e.gst_amount or 0)
    a.total_amount = a.basic_amount + a.gst_amount
    if a.order_total_after is not None:
        a.order_total_after += e.total_amount or 0
    a.amendment_date, a.reason, a.customer_ref = e.amendment_date, e.reason, e.customer_ref
    a.attachment = e.attachment or a.attachment
    a.updated_by, a.updated_at = e.updated_by, datetime.utcnow()

    # its sequence, and the places to go back to, as they would be without the later amendments
    later = [x for x in so.amendments if x.workflow_status == "Approved" and not x.revises_id
             and x.amendment_seq > a.amendment_seq]
    later_ids = {x.id for x in later}
    new_names = {_key(i.item_type, i.so_item_sl_no): f"new|{i.sl_no}" for i in a.items if i.change_sl_no is None}
    mine = {k for k, r in rows.items() if r.amendment_id == a.id}
    a.sequence = [new_names.get(k, k) for k, r in rows.items()
                  if r.amendment_id not in later_ids and (k not in mine or k in new_names)]
    before = e.old_places or {}
    if a.old_places is None and before:                        # approved before places were kept
        a.old_places = {k: [p, bool(t) and rows[k].removed_by_amendment_id != a.id]
                        for k, (p, t) in before.items() if k in rows and k not in mine}

    touched = {k for k in rows if k not in before} if before else set()
    touched |= {_key(i.item_type, i.change_sl_no) for i in e.items if i.moved}
    taken = {k for k, r in rows.items() if r.place_taken and k in before and not before[k][1]}
    for x in later:
        x.order_total_before = (x.order_total_before or 0) + (e.total_amount or 0)
        x.order_total_after = (x.order_total_after or 0) + (e.total_amount or 0)
        if x.old_places and (touched or taken):
            was = x.old_places
            x.old_places = {k: [str(n), (k in was and bool(was[k][1]))
                                or (k in taken and rows[k].removed_by_amendment_id != x.id)]
                            for n, k in enumerate(_put_after(list(was), touched, order), start=1)}
        if x.sequence and touched:
            x.sequence = _put_after(x.sequence, touched, order)
    db.session.flush()
    db.session.expire(so, ["items", "boq_items"])


def amendment_usage(a):
    """Where the lines this amendment added or changed are already used (blocks undoing it)."""
    from app.models.billingMaster import BillingMaster, BillingItem, BillingBoqItem
    from app.models.budget import BudgetMaster, BudgetItem
    from app.models.uncertainAllocation import UncertainAllocationMaster, UncertainAllocationLine

    found = []
    later = (OgSaleOrderAmendment.query
             .filter(OgSaleOrderAmendment.og_sale_order_id == a.og_sale_order_id,
                     OgSaleOrderAmendment.amendment_seq > a.amendment_seq).all())
    for b in later:
        if b.workflow_status == "Approved" or _is_open(b.workflow_status):
            found.append(f"Later amendment {amd_label(b.amendment_seq)} ({b.workflow_status})")
    edits = OgSaleOrderAmendment.query.filter(OgSaleOrderAmendment.revises_id == a.id).all()
    found.extend(f"{_label(b)} ({b.workflow_status})" for b in edits if _is_open(b.workflow_status))

    items = OgSaleOrderItem.query.filter_by(amendment_id=a.id).all()
    boq = OgSaleOrderBoqItem.query.filter_by(amendment_id=a.id).all()
    live = lambda q, m: q.filter(~m.workflow_status.in_(("Rejected", "Cancelled")))  # noqa: E731

    for model, lines in ((BillingItem, items), (BillingBoqItem, boq)):
        if not lines:
            continue
        rows = live(db.session.query(BillingMaster.erp_no, BillingMaster.billing_no)
                    .join(model, model.billing_id == BillingMaster.id)
                    .filter(BillingMaster.og_sale_order_id == a.og_sale_order_id,
                            model.sl_no.in_([x.sl_no for x in lines]),
                            model.claim_qty != 0), BillingMaster).distinct().all()
        found.extend(f"Bill {bn or en}" for en, bn in rows)

    ids_i, ids_b = [x.id for x in items], [x.id for x in boq]
    if ids_i or ids_b:
        cond = []
        if ids_i:
            cond.append(BudgetItem.og_sale_order_item_id.in_(ids_i))
        if ids_b:
            cond.append(BudgetItem.og_sale_order_boq_item_id.in_(ids_b))
        rows = live(db.session.query(BudgetMaster.budget_no).join(BudgetItem, BudgetItem.budget_id == BudgetMaster.id)
                    .filter(db.or_(*cond)), BudgetMaster).distinct().all()
        found.extend(f"Budget {n}" for (n,) in rows)

        cond = []
        if ids_i:
            cond.append(db.and_(UncertainAllocationLine.item_type == "item",
                                UncertainAllocationLine.og_sale_order_item_id.in_(ids_i)))
        if ids_b:
            cond.append(db.and_(UncertainAllocationLine.item_type == "boq_item",
                                UncertainAllocationLine.og_sale_order_item_id.in_(ids_b)))
        rows = live(db.session.query(UncertainAllocationMaster.ua_no)
                    .join(UncertainAllocationLine, UncertainAllocationLine.ua_id == UncertainAllocationMaster.id)
                    .filter(db.or_(*cond)), UncertainAllocationMaster).distinct().all()
        found.extend(f"Uncertain Allocation {n}" for (n,) in rows)
    if a.workflow_status == "Approved":
        found.extend(_changed_line_usage(a))
    return list(dict.fromkeys(found))


def _changed_line_usage(a):
    """The same for the lines whose qty / rate it changed: documents made after its approval took
    the new figures, and the old qty must still cover what is billed."""
    from app.models.billingMaster import BillingMaster, BillingItem, BillingBoqItem
    from app.models.budget import BudgetMaster, BudgetItem
    from app.models.uncertainAllocation import UncertainAllocationMaster, UncertainAllocationLine

    changes = [i for i in a.items if i.change_sl_no is not None]
    if not changes:
        return []
    so, found = a.og_sale_order, []
    order_lines, billed, serials = _order_line_map(so), billed_qty(so), _serials(so)
    gone = _removed_map(so)
    since = a.final_approved_at or a.created_at
    live = lambda m: func.coalesce(m.workflow_status, "Draft").notin_(_DEAD_BILL)  # noqa: E731
    for kind, bill_model, budget_col, ua_type in (
            ("non-boq", BillingItem, BudgetItem.og_sale_order_item_id, "item"),
            ("boq", BillingBoqItem, BudgetItem.og_sale_order_boq_item_id, "boq_item")):
        ids, sls = [], []
        for i in (x for x in changes if x.item_type == kind):
            name = f"SL {serials.get((kind, i.change_sl_no), i.change_sl_no)}"
            o = order_lines.get((kind, i.change_sl_no))
            if i.remove_line:
                if getattr(gone.get((kind, i.change_sl_no)), "removed_by_amendment_id", None) != a.id:
                    found.append(f"{name} of the order was edited after this amendment")
                continue
            if o is None or _q4(o.order_qty) != _q4(i.order_qty) or _q4(o.rate) != _q4(i.rate) \
                    or (i.old_details and not _same_details(_details_of(o), _details_of(i))):
                found.append(f"{name} of the order was edited after this amendment")
                continue
            if not within(billed.get((kind, i.change_sl_no), Decimal("0")), _q4(i.old_qty)):
                found.append(f"{name}: more than its earlier qty {_trim(i.old_qty)} is billed")
            ids.append(o.id)
            sls.append(o.sl_no)
        if not ids:
            continue
        rows = (db.session.query(BillingMaster.erp_no, BillingMaster.billing_no)
                .join(bill_model, bill_model.billing_id == BillingMaster.id)
                .filter(BillingMaster.og_sale_order_erp_no == so.erp_no, BillingMaster.project_code == so.project_code,
                        BillingMaster.created_at > since, live(BillingMaster),
                        bill_model.sl_no.in_(sls), bill_model.claim_qty != 0).distinct().all())
        found.extend(f"Bill {bn or en}" for en, bn in rows)
        rows = (db.session.query(BudgetMaster.budget_no).join(BudgetItem, BudgetItem.budget_id == BudgetMaster.id)
                .filter(BudgetMaster.created_at > since, live(BudgetMaster), budget_col.in_(ids)).distinct().all())
        found.extend(f"Budget {n}" for (n,) in rows)
        rows = (db.session.query(UncertainAllocationMaster.ua_no)
                .join(UncertainAllocationLine, UncertainAllocationLine.ua_id == UncertainAllocationMaster.id)
                .filter(UncertainAllocationMaster.created_at > since, live(UncertainAllocationMaster),
                        UncertainAllocationLine.item_type == ua_type,
                        UncertainAllocationLine.og_sale_order_item_id.in_(ids)).distinct().all())
        found.extend(f"Uncertain Allocation {n}" for (n,) in rows)
    return found


def undo_from_order(a, user_id=None):
    """Reback after approval: remove the lines it added, put the changed ones back and move the
    order totals back. Caller commits."""
    so = OgSaleOrderMaster.query.filter_by(id=a.og_sale_order_id).with_for_update().first()
    order_lines = {**_removed_map(so), **_order_line_map(so)}
    for i in a.items:
        o = order_lines.get((i.item_type, i.change_sl_no)) if i.change_sl_no is not None else None
        if o is not None:
            if i.remove_line:
                o.removed_by_amendment_id, o.place_taken = None, False
            o.order_qty, o.rate = i.old_qty, i.old_rate
            o.amount, o.gst_amount = i.old_amount, i.old_gst_amount
            if i.old_details:
                _set_details(o, i.old_details)
    db.session.flush()
    for model in (OgSaleOrderItem, OgSaleOrderBoqItem):
        model.query.filter_by(amendment_id=a.id).delete(synchronize_session=False)
    so.basic_amount = (so.basic_amount or 0) - (a.basic_amount or 0)
    so.gst_amount = (so.gst_amount or 0) - (a.gst_amount or 0)
    so.total_amount = so.basic_amount + so.gst_amount
    so.updated_at = datetime.utcnow()
    for i in a.items:
        i.so_item_id = i.so_item_sl_no = None
    a.order_total_before = a.order_total_after = None
    _restore_places(so, a)


# ══════════════════════════════════════════════════════════════════
# WORKFLOW
# ══════════════════════════════════════════════════════════════════

def _hist(a, action, by, comments=None, level=None):
    create_history(project_code=a.project_code, module_code=_HISTORY, record_id=a.id,
                   level_no=a.current_level if level is None else level,
                   action=action, action_by=by, comments=comments)


def _final(a, by):
    if a.revises_id and (a.revises is None or a.revises.workflow_status != "Approved"):
        raise ValueError(f"{amd_label(a.amendment_seq)} is not Approved any more, so its edit cannot be approved")
    a.updated_by = by
    _apply_to_order(a)
    if a.revises_id:
        _merge_edit(a)
    a.workflow_status = "Merged" if a.revises_id else "Approved"
    a.locked = True
    a.approved_by = by
    a.final_approved_at = datetime.utcnow()


def _notify(kind, a, actor_id, **kw):
    try:
        from app.modules.communication import whatsapp_events as wa
        so = a.og_sale_order
        actor = User.query.get(actor_id)
        common = dict(module_code="og_sale_order", doc_no=a.amendment_no, uuid=str(so.og_sale_order_uuid),
                      project_code=a.project_code, record_id=so.id)
        if kind == "submit":
            wa.on_submit(submitter_name=_name(actor) or str(actor_id), **kw, **common)
        elif kind == "approve":
            wa.on_approve(approver_name=_name(actor) or str(actor_id), **kw, **common)
        elif kind == "final":
            wa.on_final_approve(approver_name=_name(actor) or str(actor_id),
                                creator_user=User.query.get(a.created_by), **common)
        elif kind in ("reback", "reject"):
            fn = wa.on_reback if kind == "reback" else wa.on_reject
            fn(approver_name=_name(actor) or str(actor_id), creator_user=User.query.get(a.created_by), **kw, **common)
    except Exception:
        pass


def submit_amendment(amd_id, user_id):
    try:
        a = OgSaleOrderAmendment.query.filter_by(id=amd_id).with_for_update().first()
        if not a:
            return res("Amendment not found", [], 404)
        if a.workflow_status not in OPEN_STATUSES:
            return res("Amendment already submitted", [], 400)
        if not is_creator(a.project_code, _APPROVAL, user_id):
            return res("You are not a Sale Order creator for this project", [], 403)
        if not a.items and not (a.revises_id and _header_changed(a)):
            return res("Amendment has no items", [], 400)
        so = a.og_sale_order
        if so.workflow_status != "Approved":
            return res(f"Sale Order {so.erp_no} is {so.workflow_status}, not Approved", [], 400)
        _check_changes(a)
        _sequence_of(a)

        a.current_level = 0
        first = get_first_approver(a.project_code, _APPROVAL)
        a.submitted_by, a.submitted_at = user_id, datetime.utcnow()
        _hist(a, "SUBMIT", user_id)
        if first:
            a.workflow_status = f"Pending_L{first.level_no}"
            a.current_level = first.level_no
            a.locked = True
        else:
            _final(a, user_id)
        a.updated_by, a.updated_at = user_id, datetime.utcnow()
        db.session.commit()
        if first:
            _notify("submit", a, user_id, approver_user=first.user, current_level=first.level_no)
        return res(f"{_label(a)} submitted", {
            "id": a.id, "workflowStatus": a.workflow_status, "currentLevel": a.current_level}, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def approve_amendment(amd_id, user_id, comments=None):
    try:
        a = OgSaleOrderAmendment.query.filter_by(id=amd_id).with_for_update().first()
        if not a:
            return res("Amendment not found", [], 404)
        if not (a.workflow_status or "").startswith("Pending"):
            return res("Amendment is not pending", [], 400)
        if not is_current_approver(a.project_code, _APPROVAL, a.current_level, user_id):
            return res("You are not the current approver", [], 403)
        gap = get_gap_level(a.project_code, _APPROVAL, a.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        nxt = get_next_approver(a.project_code, _APPROVAL, a.current_level)
        prev_level = a.current_level
        if nxt:
            _hist(a, "APPROVE", user_id, comments)
            a.current_level = nxt.level_no
            a.workflow_status = f"Pending_L{nxt.level_no}"
        else:
            _hist(a, "FINAL_APPROVE", user_id, comments)
            _final(a, user_id)
        a.updated_by, a.updated_at = user_id, datetime.utcnow()
        db.session.commit()
        if nxt:
            _notify("approve", a, user_id, prev_level=prev_level, next_approver_user=nxt.user,
                    next_level=nxt.level_no)
        else:
            _notify("final", a, user_id)
        return res(f"{_label(a)} approved" + ("" if nxt else " — Sale Order updated"), {
            "id": a.id, "workflowStatus": a.workflow_status, "currentLevel": a.current_level}, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def _send_back(amd_id, user_id, comments, action):
    try:
        a = OgSaleOrderAmendment.query.filter_by(id=amd_id).with_for_update().first()
        if not a:
            return res("Amendment not found", [], 404)
        if not (a.workflow_status or "").startswith("Pending"):
            return res("Amendment is not pending", [], 400)
        if not comments:
            return res(f"Comments required for {'reback' if action == 'REBACK' else 'rejection'}", [], 400)
        if not is_current_approver(a.project_code, _APPROVAL, a.current_level, user_id):
            return res("You are not the current approver", [], 403)
        _hist(a, action, user_id, comments)
        now = datetime.utcnow()
        if action == "REBACK":
            a.workflow_status, a.locked, a.correction_sent_at = "Reback", False, now
        else:
            a.workflow_status, a.locked, a.rejected_by, a.rejected_at = "Rejected", True, user_id, now
        a.updated_by, a.updated_at = user_id, now
        db.session.commit()
        _notify("reback" if action == "REBACK" else "reject", a, user_id, comments=comments)
        return res(f"{_label(a)} {'sent for correction' if action == 'REBACK' else 'rejected'}",
                   {"id": a.id, "workflowStatus": a.workflow_status}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def reback_amendment(amd_id, user_id, comments=None):
    return _send_back(amd_id, user_id, comments, "REBACK")


def reject_amendment(amd_id, user_id, comments=None):
    return _send_back(amd_id, user_id, comments, "REJECT")


def amendment_history(amd_id):
    try:
        a = OgSaleOrderAmendment.query.get(amd_id)
        if not a:
            return res("Amendment not found", [], 404)
        rows = get_history(_HISTORY, a.id)
        return res("History fetched", {
            "workflowStatus": a.workflow_status,
            "currentLevel":   a.current_level,
            "approvalSteps":  get_approval_steps(a.project_code, _APPROVAL, a, rows),
            "history": [{
                "id": r.id, "action": r.action, "level": r.level_no, "comments": r.comments,
                "actionBy": r.user.username if r.user else None,
                "createdAt": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else None,
            } for r in rows],
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def amendment_my_approval_status(amd_id, user_id):
    a = OgSaleOrderAmendment.query.get(amd_id)
    if not a:
        return res("Amendment not found", [], 404)
    return res("Approval status", get_my_approval_status(a.project_code, _APPROVAL, a, user_id), 200)


# ══════════════════════════════════════════════════════════════════
# helpers used by other modules (badges on Sale Order / bill lines)
# ══════════════════════════════════════════════════════════════════

def amendment_tags(og_sale_order_id):
    """{('non-boq'|'boq', sl_no): 'AMD-n'} for lines of an order that came from amendments."""
    if not og_sale_order_id:
        return {}
    out = {}
    for kind, model in (("non-boq", OgSaleOrderItem), ("boq", OgSaleOrderBoqItem)):
        rows = (db.session.query(model.sl_no, OgSaleOrderAmendment.amendment_seq)
                .join(OgSaleOrderAmendment, OgSaleOrderAmendment.id == model.amendment_id)
                .filter(model.og_sale_order_id == og_sale_order_id).all())
        out.update({(kind, sl): amd_label(seq) for sl, seq in rows})
    return out


def change_tags(so):
    """{('non-boq'|'boq', sl_no): ['AMD-n', …]} for lines an approved amendment changed."""
    out = {}
    rows = (db.session.query(OgSaleOrderAmendmentItem.item_type, OgSaleOrderAmendmentItem.change_sl_no,
                             OgSaleOrderAmendment.amendment_seq)
            .join(OgSaleOrderAmendment, OgSaleOrderAmendment.id == OgSaleOrderAmendmentItem.amendment_id)
            .filter(OgSaleOrderAmendment.og_sale_order_id == so.id,
                    OgSaleOrderAmendment.workflow_status == "Approved",
                    OgSaleOrderAmendmentItem.change_sl_no.isnot(None))
            .order_by(OgSaleOrderAmendment.amendment_seq).all())
    for kind, sl, seq in rows:
        out.setdefault((kind, sl), []).append(amd_label(seq))
    return out


def tag_rows(og_sale_order_id, items, boq_items):
    """Adds 'amendmentNo' to bill / lookup row dicts (matched by slNo, same as billing)."""
    tags = amendment_tags(og_sale_order_id)
    for kind, rows in (("non-boq", items), ("boq", boq_items)):
        for r in rows or []:
            if isinstance(r, dict):
                r["amendmentNo"] = tags.get((kind, r.get("slNo")))
    return items, boq_items
