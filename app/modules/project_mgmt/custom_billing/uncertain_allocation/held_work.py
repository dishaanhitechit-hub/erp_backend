"""
Uncertified Statement → new Claim Bill (claim held work again).

  Claim RA-01 (10) → Certified (5) → Uncertified Statement (5 held, with the reason)
  → work put right → Claim RA-02 made FROM the statement (5) → Certified → Invoice → Receipt

  GET  /project-mgmt/uncertain-allocation/<ua_id>/holds
       per statement line and reason: held, claimed again, still on hold
  POST /project-mgmt/uncertain-allocation/<ua_id>/claim-holds
       { billingDate, note, billingNos: {order no: bill no}, lines: [{ uaLineId, field, qty }] }
       → one DRAFT claim bill per sale order, with every line of the order like any claim
         (held qty filled, the rest 0). It then goes through the normal claim steps.

Every qty taken is a row of uncertified_hold_release (bill_id = the new claim):
  • a draft / pending claim only reserves it; a rejected / cancelled / deleted one frees it
  • on the claim's approval the hold leaves the books: Dr SAMD/SNBQ/SUSW/SFWN / Cr UHLD.
    From there it is a claim like any other — revenue again when the client certifies it.
  • the old claim keeps the qty locked (held_on_claims), so it can only be certified on the new one
  • it is the same work claimed twice, so totals of "claimed" take it off once (reclaimed_rows)

Before 31-12-2026 holds were certified straight away, without a claim. Those rows point at a
certified bill and still release the hold when that bill is approved.
"""

import uuid as _uuid
from collections import defaultdict
from datetime import datetime
from decimal import Decimal

from app.extensions import db
from app.response import res
from app.models.uncertainAllocation import (
    UncertainAllocationMaster, UncertainAllocationLine, UncertifiedHoldRelease,
)
from app.models.billingMaster import BillingMaster, BillingItem, BillingBoqItem
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.utils.date_utils import parse_entry_date
from app.modules.project_mgmt.custom_billing.signed_qty import clamp, rest, within

CLAIM, CERTIFIED = "sale_claim_bill", "sale_certified_bill"

# statement field → (label, revenue CC it is held on)
HOLD_FIELDS = [
    ("certified_hold_amendment_pending", "Certified hold – amendment pending", "SAMD"),
    ("non_boq_items_rate",               "Non-BOQ items – approval pending",   "SNBQ"),
    ("hold_work",                        "Hold – unsatisfactory work",         "SUSW"),
    ("hold_for_full_work_not_completed", "Hold – full work not completed",     "SFWN"),
]
_LABEL = {f: label for f, label, _ in HOLD_FIELDS}
_INACTIVE = ("Rejected", "Cancelled", "Deleted")
_ZERO, _PAISE = Decimal("0"), Decimal("0.01")


def _d(v):
    return Decimal(str(v or 0))


def _amt(qty, rate):
    return (_d(qty) * _d(rate)).quantize(_PAISE)


def _qty(q):
    return f"{q.normalize():f}"


def row_type(item_type):
    """Statement lines say 'boq_item', billing rows are matched as 'boq'."""
    return "boq" if item_type == "boq_item" else "item"


# ── what has been taken from the holds ───────────────────────────

def taken_by_hold(ua_ids, exclude_bill_id=None):
    """{(ua_line_id, field): qty} on claims (or old hold-certified bills) that are not rejected / cancelled."""
    out = defaultdict(Decimal)
    R = UncertifiedHoldRelease
    q = (db.session.query(R.ua_line_id, R.hold_field, R.qty)
         .join(BillingMaster, BillingMaster.id == R.bill_id)
         .filter(R.ua_id.in_(list(ua_ids)), BillingMaster.workflow_status.notin_(_INACTIVE)))
    if exclude_bill_id:
        q = q.filter(R.bill_id != exclude_bill_id)
    for line_id, field, qty in q:
        out[(line_id, field)] += _d(qty)
    return out


def bills_from_holds(ua_id, active_only=False):
    """Bills made from this statement: claims, and the certified bills of the old way."""
    q = (db.session.query(BillingMaster)
         .filter(BillingMaster.id.in_(db.session.query(UncertifiedHoldRelease.bill_id)
                                      .filter(UncertifiedHoldRelease.ua_id == ua_id))))
    if active_only:
        q = q.filter(BillingMaster.workflow_status.notin_(_INACTIVE))
    bills = q.order_by(BillingMaster.id).all()
    if not bills:
        return []
    held = defaultdict(Decimal)
    for r in UncertifiedHoldRelease.query.filter_by(ua_id=ua_id):
        held[r.bill_id] += _amt(r.qty, r.rate)
    return [{"id": b.id, "erpNo": b.erp_no, "billingNo": b.billing_no,
             "type": "claim" if b.mode == CLAIM else "certified",
             "billingDate": b.billing_date.isoformat() if b.billing_date else None,
             "workflowStatus": b.workflow_status, "amount": float(held[b.id])} for b in bills]


def statement_blockers(ua_id):
    """Delete / send-back checks: a statement whose holds are on a live bill stays."""
    return [{"doc_no": b["erpNo"], "module_code": "BILLING", "record_id": b["id"],
             "label": "Claim Bill" if b["type"] == "claim" else "Certified Bill"}
            for b in bills_from_holds(ua_id, active_only=True)]


def bill_in_statements(bill_id):
    """
    Delete / send-back checks: statements that rest on this claim, or on this certified bill of it.
    A bill certified after the statement was approved is not in its figures and stays free.
    """
    M, L = UncertainAllocationMaster, UncertainAllocationLine
    bill = BillingMaster.query.get(bill_id)
    named = L.billing_id == bill_id
    if bill and bill.claim_bill_id:
        named = db.or_(named, db.and_(L.billing_id == bill.claim_bill_id, db.or_(
            M.final_approved_at.is_(None), bill.final_approved_at is None,
            M.final_approved_at >= bill.final_approved_at)))
    rows = (db.session.query(M.id, M.ua_no).join(L, L.ua_id == M.id)
            .filter(named, M.workflow_status.notin_(_INACTIVE)).distinct().all())
    return [{"doc_no": no, "module_code": "UNCERTAIN_ALLOCATION", "record_id": i,
             "label": "Uncertified Statement"} for i, no in rows]


def reclaimed_rows(project_code=None, order_no=None, bill_id=None, order_ids=None):
    """
    Held work that is on a new claim, one dict per hold taken (rejected / cancelled claims left out).
    The same work is on its old claim (`fromClaimId`) and on the new one (`billId`): a total of
    what was claimed must take `amount` / `qty` off once.
    """
    R, L, B = UncertifiedHoldRelease, UncertainAllocationLine, BillingMaster
    Src, Old = db.aliased(BillingMaster), db.aliased(BillingMaster)
    q = (db.session.query(R, L, UncertainAllocationMaster.ua_no, B.workflow_status, B.billing_date,
                          B.og_sale_order_erp_no, B.og_sale_order_id, Old.id, Old.billing_no, Old.erp_no)
         .join(L, L.id == R.ua_line_id)
         .join(UncertainAllocationMaster, UncertainAllocationMaster.id == R.ua_id)
         .join(B, B.id == R.bill_id)
         .outerjoin(Src, Src.id == L.billing_id)
         .outerjoin(Old, Old.id == db.func.coalesce(Src.claim_bill_id, Src.id))
         .filter(B.mode == CLAIM, B.workflow_status.notin_(_INACTIVE), R.qty != 0))
    if project_code:
        q = q.filter(B.project_code == project_code)
    if order_no:
        q = q.filter(B.og_sale_order_erp_no == order_no)
    if bill_id:
        q = q.filter(B.id == bill_id)
    if order_ids is not None:
        q = q.filter(B.og_sale_order_id.in_(list(order_ids)))
    return [{
        "billId": r.bill_id, "status": status, "date": day, "orderNo": order, "orderId": order_id,
        "uaId": r.ua_id, "uaNo": ua_no, "row": (row_type(ln.item_type), ln.boq_sl_no),
        "itemCode": ln.item_code, "unit": ln.unit, "reason": _LABEL.get(r.hold_field, r.hold_field),
        "fromClaimId": old_id, "fromClaimNo": old_no or old_erp,
        "qty": _d(r.qty), "amount": _amt(r.qty, r.rate),
    } for r, ln, ua_no, status, day, order, order_id, old_id, old_no, old_erp in q.order_by(R.id)]


def reclaimed_by_bill(project_code):
    """{claim id: amount of it that was already claimed before}, read once for lists and month totals."""
    out = defaultdict(Decimal)
    for r in reclaimed_rows(project_code=project_code):
        out[r["billId"]] += r["amount"]
    return out


def held_on_claims(claim_ids):
    """
    {claim id: {('item'|'boq', sl no): (qty, {statement no})}} — claimed qty that a submitted /
    approved statement explains. The client can not certify it on this claim any more: held work
    comes back on a new claim, over-billing never does. (A qty certified straight from the hold,
    the old way, is already counted as certified.)
    """
    ids = [int(i) for i in claim_ids if i]
    if not ids:
        return {}
    M, L, B, R = UncertainAllocationMaster, UncertainAllocationLine, BillingMaster, UncertifiedHoldRelease
    claim_id = db.func.coalesce(B.claim_bill_id, B.id)
    rows = (db.session.query(claim_id, L, M.ua_no).join(M, M.id == L.ua_id).join(B, B.id == L.billing_id)
            .filter(claim_id.in_(ids), db.or_(M.workflow_status == "Approved",
                                              M.workflow_status.like("Pending%"))).all())
    if not rows:
        return {}
    old_way = defaultdict(Decimal)
    for line_id, qty in (db.session.query(R.ua_line_id, R.qty).join(B, B.id == R.bill_id)
                         .filter(R.ua_id.in_({ln.ua_id for _, ln, _ in rows}), B.mode == CERTIFIED,
                                 B.workflow_status.notin_(_INACTIVE))):
        old_way[line_id] += _d(qty)
    out = {}
    for cid, ln, ua_no in rows:
        over = _d(ln.over_billing_calculation_mistake)      # counts only in the direction of the claim
        qty = (over if over * _d(ln.boq_qty) > 0 else _ZERO) - old_way[ln.id]
        qty += sum((_d(getattr(ln, f)) for f, _, _ in HOLD_FIELDS), _ZERO)
        if qty:
            k, held = (row_type(ln.item_type), ln.boq_sl_no), out.setdefault(cid, {})
            before, nos = held.get(k, (_ZERO, set()))
            held[k] = (before + qty, nos | {ua_no})
    return out


def open_holds(order_id):
    """Approved statements of an order with held work nobody has claimed again: [{uaId, uaNo, amount}]."""
    M, L = UncertainAllocationMaster, UncertainAllocationLine
    rows = (db.session.query(L, M.ua_no).join(M, M.id == L.ua_id)
            .filter(L.og_sale_order_id == order_id, M.workflow_status == "Approved").all())
    taken = taken_by_hold({ln.ua_id for ln, _ in rows}) if rows else {}
    out = {}
    for ln, ua_no in rows:
        open_qty = [rest(_d(getattr(ln, f)), taken.get((ln.id, f), _ZERO)) for f, _, _ in HOLD_FIELDS]
        if any(open_qty):
            o = out.setdefault(ln.ua_id, {"uaId": ln.ua_id, "uaNo": ua_no, "amount": _ZERO})
            o["amount"] += _amt(sum(open_qty, _ZERO), ln.unit_rate)
    return [{**o, "amount": float(o["amount"])} for o in out.values()]


# ── the screen ───────────────────────────────────────────────────

def _order_rows(order):
    """{('item'|'boq', sl no): order line}"""
    return {**{("item", i.sl_no): i for i in order.items}, **{("boq", i.sl_no): i for i in order.boq_items}}


def get_holds(ua_id):
    try:
        ua = UncertainAllocationMaster.query.get(ua_id)
        if not ua:
            return res("Uncertified statement not found", [], 404)
        taken = taken_by_hold([ua.id])
        order_rows = {o.id: _order_rows(o) for o in OgSaleOrderMaster.query.filter(
            OgSaleOrderMaster.id.in_({ln.og_sale_order_id for ln in ua.lines if ln.og_sale_order_id}))}
        src = {b.id: b for b in BillingMaster.query.filter(
            BillingMaster.id.in_({ln.billing_id for ln in ua.lines if ln.billing_id}))}
        claims = {b.id: b for b in BillingMaster.query.filter(
            BillingMaster.id.in_({b.claim_bill_id or b.id for b in src.values()}))}
        lines = []
        for ln in ua.lines:
            bill = src.get(ln.billing_id)
            claim = claims.get(bill.claim_bill_id or bill.id) if bill else None
            order_row = order_rows.get(ln.og_sale_order_id, {}).get((row_type(ln.item_type), ln.boq_sl_no))
            for field, label, cc in HOLD_FIELDS:
                held = _d(getattr(ln, field))
                if not held:
                    continue
                again = taken.get((ln.id, field), _ZERO)
                left = rest(held, again)
                lines.append({
                    "uaLineId": ln.id, "field": field, "fieldLabel": label, "holdCc": cc,
                    "slNo": ln.boq_sl_no, "itemCode": ln.item_code, "itemName": ln.item_name, "unit": ln.unit,
                    "orderNo": ln.erp_no, "clientOrderNo": ln.order_no,
                    "sourceBillNo": ln.bill_erp_no,
                    "claimNo": (claim.billing_no or claim.erp_no) if claim else None,
                    "heldRate": float(ln.unit_rate or 0),
                    # a new claim takes today's order rate: an amendment may have changed it
                    "claimRate": float(order_row.rate if order_row is not None else ln.unit_rate or 0),
                    "heldQty": float(held), "claimedQty": float(again), "availableQty": float(left),
                })
        return res("Held work fetched", {
            "uaId": ua.id, "uaNo": ua.ua_no, "uaDate": ua.ua_date.isoformat(),
            "workflowStatus": ua.workflow_status, "lines": lines, "bills": bills_from_holds(ua.id),
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ── the new claim ────────────────────────────────────────────────

def _check_date(bill_date, statements):
    """The hold is booked on the statement date, so it can not leave the books before it."""
    for ua in statements:
        if bill_date < ua.ua_date:
            raise ValueError(f"Bill Date {bill_date:%d-%m-%Y} is before Uncertified Statement {ua.ua_no} "
                             f"({ua.ua_date:%d-%m-%Y}) that holds this work")


def create_claim_from_holds(ua_id, data, user_id):
    from app.modules.project_mgmt.custom_billing.billing import service as billing
    try:
        billing.generate_billing_no(CLAIM)          # locks the numbers first, then the statement: see utils/row_lock.py
        # locked: two people can not take the same hold at once
        ua = UncertainAllocationMaster.query.filter_by(id=ua_id).with_for_update().first()
        if not ua:
            return res("Uncertified statement not found", [], 404)
        if ua.workflow_status != "Approved":
            return res("Only the held work of an approved uncertified statement can be claimed again", [], 400)
        if not billing.is_creator(ua.project_code, billing._module_for(CLAIM), user_id):
            return res("You are not a sale claim bill creator for this project", [], 403)
        bill_date = parse_entry_date(data.get("billingDate"), "Bill Date")
        if not bill_date:
            return res("Bill Date is required", [], 400)
        _check_date(bill_date, [ua])

        by_id = {ln.id: ln for ln in ua.lines}
        taken = taken_by_hold([ua.id])
        picked = defaultdict(Decimal)
        for r in data.get("lines") or []:
            qty = _d(r.get("qty"))
            ln, field = by_id.get(int(r.get("uaLineId") or 0)), r.get("field")
            if ln is None or field not in _LABEL:
                return res("Invalid statement line / hold", [], 400)
            picked[(ln.id, field)] += qty
        picked = {k: q for k, q in picked.items() if q}
        if not picked:
            return res("Enter a quantity on at least one hold", [], 400)

        orders = defaultdict(list)                       # sale order id → [(line, field, qty)]
        for (line_id, field), qty in picked.items():
            ln = by_id[line_id]
            left = rest(_d(getattr(ln, field)), taken.get((line_id, field), _ZERO))
            if not within(qty, left):
                return res(f"{ln.item_code}: {_qty(qty)} is not within the {_qty(left)} still on hold "
                           f"({_LABEL[field]})", [], 400)
            orders[ln.og_sale_order_id].append((ln, field, qty))

        bill_nos, created = data.get("billingNos") or {}, []
        for order_id, rows in orders.items():
            order = OgSaleOrderMaster.query.get(order_id) if order_id else None
            if not order or order.project_code != ua.project_code:
                return res(f"{rows[0][0].item_code}: the sale order of this line was not found", [], 400)
            if order.workflow_status != "Approved":
                return res(f"Sale Order {order.erp_no} is {order.workflow_status} — only Approved orders can be "
                           "billed", [], 400)
            bill_no = str(bill_nos.get(order.erp_no) or "").strip()
            if not bill_no:
                return res(f"Bill No is required for sale order {order.order_no or order.erp_no}", [], 400)
            created.append(_new_claim(billing, ua, order, rows, bill_no, bill_date, data.get("note"), user_id))
        db.session.commit()
        return res("Draft claim bill created — review and submit it", {"bills": created}, 201)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def _new_claim(billing, ua, order, rows, bill_no, bill_date, note, user_id):
    qty_by_row = defaultdict(Decimal)
    for ln, _, qty in rows:
        qty_by_row[(row_type(ln.item_type), ln.boq_sl_no)] += qty
    order_rows = _order_rows(order)
    gone = [ln.item_code for ln, _, _ in rows if (row_type(ln.item_type), ln.boq_sl_no) not in order_rows]
    if gone:
        raise ValueError(f"{', '.join(gone)}: no longer a line of sale order {order.order_no or order.erp_no}")

    src = BillingMaster.query.get(rows[0][0].billing_id)
    old = BillingMaster.query.get(src.claim_bill_id) if src and src.claim_bill_id else src
    erp_no = billing.generate_billing_no(CLAIM)
    billing._assert_erp_no_unique(erp_no)
    before = billing._get_pre_certified(order.erp_no, ua.project_code, CLAIM, bill_date)
    bill = BillingMaster(
        erp_no=erp_no, billing_no=bill_no, billing_uuid=str(_uuid.uuid4()), billing_date=bill_date, mode=CLAIM,
        og_sale_order_erp_no=order.erp_no, og_sale_order_id=order.id, project_code=ua.project_code,
        note=(str(note or "").strip() or f"Held work of Uncertified Statement {ua.ua_no} claimed again")[:500],
        job_location=old.job_location if old else None, pre_certified_amount=before,
        workflow_status="Draft", current_level=0, locked=False, created_by=user_id,
    )
    db.session.add(bill)
    db.session.flush()

    basic = gst = _ZERO
    for typ, model, lines in (("item", BillingItem, order.items), ("boq", BillingBoqItem, order.boq_items)):
        raw = [{"slNo": i.sl_no, "orderQty": i.order_qty, "claimQty": qty_by_row.get((typ, i.sl_no), 0)} for i in lines]
        objects, b, g = billing._build_rows(raw, bill.id, model, billing._items_to_lookup(lines))
        db.session.add_all(objects)
        basic, gst = basic + b, gst + g
    bill.this_bill_claim, bill.gst_amount, bill.total_claim = basic, gst, before + basic
    db.session.add_all(UncertifiedHoldRelease(
        ua_id=ua.id, ua_line_id=ln.id, bill_id=bill.id, item_type=ln.item_type or "item", item_code=ln.item_code,
        hold_field=field, qty=qty, rate=_d(ln.unit_rate), created_by=user_id, created_at=datetime.utcnow(),
    ) for ln, field, qty in rows)
    db.session.flush()
    return {"id": bill.id, "erpNo": bill.erp_no, "billingNo": bill.billing_no, "amount": float(basic)}


def follow_bill_qty(bill, qty_by_row):
    """
    A claim made from holds was edited: its lines take the held qty first, anything above it is new
    work. Less than before gives the rest back to the statement.
    """
    rels = UncertifiedHoldRelease.query.filter_by(bill_id=bill.id).order_by(UncertifiedHoldRelease.id).all()
    if not rels:
        return
    ua_ids = {r.ua_id for r in rels}
    statements = (UncertainAllocationMaster.query.filter(UncertainAllocationMaster.id.in_(ua_ids))
                  .order_by(UncertainAllocationMaster.id).with_for_update().all())
    _check_date(bill.billing_date, statements)
    lines = {ln.id: ln for ln in UncertainAllocationLine.query.filter(
        UncertainAllocationLine.id.in_({r.ua_line_id for r in rels}))}
    others = taken_by_hold(ua_ids, exclude_bill_id=bill.id)
    left = dict(qty_by_row)
    for r in rels:
        ln = lines[r.ua_line_id]
        k = (row_type(ln.item_type), ln.boq_sl_no)
        free = rest(_d(getattr(ln, r.hold_field)), others.get((ln.id, r.hold_field), _ZERO))
        r.qty = clamp(left.get(k, _ZERO), free)
        left[k] = left.get(k, _ZERO) - r.qty


def from_holds_payload(claim_id):
    """Where the held work on this claim comes from (claim and certified bill pages)."""
    return [{"uaId": r["uaId"], "uaNo": r["uaNo"], "claimId": r["fromClaimId"], "claimNo": r["fromClaimNo"],
             "itemCode": r["itemCode"], "unit": r["unit"], "reason": r["reason"],
             "qty": float(r["qty"]), "amount": float(r["amount"])} for r in reclaimed_rows(bill_id=claim_id)]
