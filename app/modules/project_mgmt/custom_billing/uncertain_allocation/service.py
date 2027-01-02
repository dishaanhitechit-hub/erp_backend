from app.utils.date_utils import created_ts
from sqlalchemy import func
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
from decimal import Decimal
import uuid as _uuid_lib

from app.models.uncertainAllocation import (
    UncertainAllocationMaster, UncertainAllocationLine, UncertifiedHoldRelease,
)
from app.models.billingMaster import BillingMaster, BillingItem, BillingBoqItem
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.response import res
from app.modules.work_flow import (
    is_creator,
    is_current_approver,
    get_first_approver,
    get_next_approver,
    get_gap_level,
    create_history,
    get_history,
    get_approval_steps,
    get_my_approval_status,
)
from app.alias_helper import get_approval_module
from app.utils.date_utils import parse_entry_date
from app.utils.row_lock import locked

MODULE = "sale_claim_bill"


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _generate_ua_no():
    last = (
        db.session.query(UncertainAllocationMaster.ua_no)
        .order_by(UncertainAllocationMaster.id.desc())
        .with_for_update()
        .first()
    )
    if last:
        try:
            last_serial = int(last[0])
        except Exception:
            last_serial = 700000
    else:
        last_serial = 700000
    return str(last_serial + 1)


def _line_payload(line, cache=None):
    og = line.og_sale_order
    # Certified values are read live: more of the claim may be certified after the statement
    cert_amt, cert_qty = Decimal(str(line.certified_amount or 0)), Decimal(str(line.certified_qty or 0))
    bill = line.claim_bill
    if bill and line.boq_sl_no:
        cert_amt, cert_qty = (cache or _ClaimCertified()).get(
            bill.claim_bill_id or bill.id, line.boq_sl_no, line.item_type)
    claim_amt = Decimal(str(line.claim_amount or 0))
    return {
        "id":                              line.id,
        "slNo":                            line.sl_no,
        "ogSaleOrderId":                   line.og_sale_order_id,
        "erpDocNumber":                   line.erp_no,
        "orderTitle":                      line.order_title,
        "orderNo":                         line.order_no,
        "orderDate":                       _fmt_date(line.order_date),
        "ogSaleOrderDate":                 _fmt_date(og.og_sale_order_date) if og else None,
        # Claim bill reference
        "billingId":                       line.billing_id,
        "claimId":                         (bill.claim_bill_id or bill.id) if bill else None,
        "billErpNo":                       line.bill_erp_no,
        "billingNo":                       bill.billing_no if bill else None,      # the same on a claim and its certified bills
        # Item-level fields
        "ogSaleOrderItemId":               line.og_sale_order_item_id,
        "itemType":                        line.item_type,
        "boqSlNo":                         line.boq_sl_no,
        "itemCode":                        line.item_code,
        "itemName":                        line.item_name,
        "itemNameDesc":                    line.item_name_desc,
        "unit":                            line.unit,
        "ogBOQQty":                        float(line.og_boq_qty    or 0),  # original sale order qty
        "boqQty":                          float(line.boq_qty       or 0),  # claim qty
        "certifiedQty":                    float(cert_qty),
        "unitRate":                        float(line.unit_rate      or 0),
        # Stored amounts (qty × rate, for fast totals)
        "claimAmount":                     float(line.claim_amount     or 0),
        "certifiedAmount":                 float(cert_amt),
        "difference":                      float(claim_amt - cert_amt),
        # Justification — stored as QTY
        "overBillingCalculationMistake":   float(line.over_billing_calculation_mistake    or 0),
        "certifiedHoldAmendmentPending":   float(line.certified_hold_amendment_pending    or 0),
        "nonBoqItemsRate":                 float(line.non_boq_items_rate                  or 0),
        "holdWork":                        float(line.hold_work                           or 0),
        "holdForFullWorkNotCompleted":     float(line.hold_for_full_work_not_completed     or 0),
        "remarks":                         line.remarks,
    }


# ══════════════════════════════════════════════════════════════════
# 1. SALE ORDER LOOKUP
# ══════════════════════════════════════════════════════════════════

def get_sale_orders_for_lookup(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = OgSaleOrderMaster.query.filter(
            OgSaleOrderMaster.project_code    == project_code,
            OgSaleOrderMaster.workflow_status == "Approved",
        )

        if data.get("search"):
            s = f"%{data.get('search')}%"
            query = query.filter(
                db.or_(
                    OgSaleOrderMaster.erp_no.ilike(s),
                    OgSaleOrderMaster.order_title.ilike(s),
                    OgSaleOrderMaster.order_no.ilike(s),
                )
            )

        rows = query.order_by(OgSaleOrderMaster.id.desc()).all()

        result = [{
            "ogSaleOrderId":   r.id,
            "erpDocNumber":    r.erp_no,
            "ogSaleOrderDate": _fmt_date(r.og_sale_order_date),
            "orderTitle":      r.order_title,
            "orderNo":         r.order_no,
            "orderDate":       _fmt_date(r.order_validity),
        } for r in rows]

        return res("Sale orders fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1b. CLAIM BILLS OF AN ORDER
#     The statement explains a CLAIM: claimed − everything the client
#     certified on it, so the claim is picked and its certified bills shown.
# ══════════════════════════════════════════════════════════════════

_INACTIVE = ("Rejected", "Cancelled", "Deleted")


def _certified_claims():
    """Query of the claim ids that have an approved certified bill. Before that a claim only waits for
    the client: nobody knows yet what he accepts or holds, so there is no gap to explain."""
    return db.session.query(BillingMaster.claim_bill_id).filter(
        BillingMaster.mode == "sale_certified_bill", BillingMaster.workflow_status == "Approved",
        BillingMaster.claim_bill_id.isnot(None))


def _check_certified(claim):
    if not _certified_claims().filter(BillingMaster.claim_bill_id == claim.id).first():
        raise ValueError(f"Claim {claim.billing_no or claim.erp_no} has no approved certified bill yet. The "
                         "uncertified statement is made after the client certifies the claim")


def _claims_payload(claims):
    """Claims with their certified bills and the statement they are already on: 2 queries for any number."""
    if not claims:
        return []
    ids = [c.id for c in claims]
    certified = {}
    for b in (BillingMaster.query
              .filter(BillingMaster.claim_bill_id.in_(ids), BillingMaster.mode == "sale_certified_bill",
                      BillingMaster.workflow_status.notin_(_INACTIVE),
                      ~BillingMaster.id.in_(db.session.query(UncertifiedHoldRelease.bill_id)))
              .order_by(BillingMaster.billing_date, BillingMaster.id)):
        certified.setdefault(b.claim_bill_id, []).append(b)
    M, L = UncertainAllocationMaster, UncertainAllocationLine
    claim_id = func.coalesce(BillingMaster.claim_bill_id, BillingMaster.id)
    in_statement = dict(
        db.session.query(claim_id, func.max(M.ua_no)).join(L, L.billing_id == BillingMaster.id)
        .join(M, M.id == L.ua_id)
        .filter(claim_id.in_(ids), M.workflow_status.notin_(_INACTIVE)).group_by(claim_id).all())
    out = []
    for c in claims:
        bills = certified.get(c.id, [])
        claimed = Decimal(str(c.this_bill_claim or 0))
        done = sum((Decimal(str(b.this_bill_claim or 0)) for b in bills if b.workflow_status == "Approved"),
                   Decimal("0"))
        out.append({
            "billingId":       c.id,
            "billingNo":       c.billing_no or "",
            "erpNo":           c.erp_no or "",
            "billingDate":     _fmt_date(c.billing_date),
            "ogSaleOrderId":   c.og_sale_order_id,
            "claimAmount":     float(claimed),
            "certifiedAmount": float(done),
            "difference":      float(claimed - done),
            "inStatement":     in_statement.get(c.id),
            "certifiedBills":  [{"id": b.id, "erpNo": b.erp_no, "billingDate": _fmt_date(b.billing_date),
                                 "amount": float(b.this_bill_claim or 0), "workflowStatus": b.workflow_status}
                                for b in bills],
        })
    return out


def get_claim_bills_for_so(og_sale_order_id):
    try:
        claims = (BillingMaster.query
                  .filter(BillingMaster.og_sale_order_id == og_sale_order_id,
                          BillingMaster.mode == "sale_claim_bill",
                          BillingMaster.workflow_status == "Approved",
                          BillingMaster.id.in_(_certified_claims()))
                  .order_by(BillingMaster.billing_date.desc(), BillingMaster.id.desc()).all())
        return res("Claim bills fetched", _claims_payload(claims), 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1c. LINES OF A CLAIM BILL (item-level, for table population)
# ══════════════════════════════════════════════════════════════════

def get_claim_bill_items(claim_id):
    try:
        claim = BillingMaster.query.get(claim_id)
        if not claim or claim.mode != "sale_claim_bill":
            return res("Claim bill not found", [], 404)
        _check_certified(claim)
        og_so = claim.og_so
        certified = _ClaimCertified()          # all certified totals of the claim, 2 queries
        result = []
        for typ, item in _bill_rows(claim):
            cert_amt, cert_qty = certified.get(claim.id, item.sl_no, typ)
            if not item.claim_qty and not cert_qty:
                continue                       # an order line this claim did not claim
            result.append({
                "billingItemId":   item.id,
                "itemType":        typ,
                "boqSlNo":         item.sl_no,
                "itemCode":        item.item_code,
                "itemName":        item.item_name,
                "itemNameDesc":    item.item_name_desc,
                "unit":            item.unit,
                "orderQty":        float(item.order_qty or 0),
                "claimQty":        float(item.claim_qty or 0),
                "certifiedQty":    float(cert_qty),
                "unitRate":        float(item.rate or 0),
                "claimAmount":     float(item.amount or 0),
                "certifiedAmount": float(cert_amt),
                "difference":      float(Decimal(str(item.amount or 0)) - cert_amt),
            })

        return res("Claim bill items fetched", {
            "billingId":     claim.id,
            "billingNo":     claim.billing_no,
            "erpNo":         claim.erp_no,
            "ogSaleOrderId": og_so.id          if og_so else None,
            "erpDocNumber":  og_so.erp_no      if og_so else None,
            "orderTitle":    og_so.order_title if og_so else None,
            "orderNo":       og_so.order_no    if og_so else None,
            "items":         result,
        }, 200)

    except ValueError as e:
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. CREATE
# ══════════════════════════════════════════════════════════════════

class _ClaimCertified:
    """
    Per-request cache of "total certified on a claim line": the first lookup
    for a claim loads ALL its lines in 2 queries, so a statement with
    hundreds of lines costs 2 queries per claim, not one per line.
    """
    def __init__(self):
        self._data = {}          # claim_id → {(item_type, sl_no): (amt, qty)}

    def get(self, claim_bill_id, sl_no, item_type):
        if claim_bill_id not in self._data:
            self._data[claim_bill_id] = _claim_certified_all(claim_bill_id)
        return self._data[claim_bill_id].get((item_type or "item", sl_no), (Decimal("0"), Decimal("0")))


def _claim_certified_all(claim_bill_id, pending=False):
    """
    {(item_type, sl_no): (amount, qty)} certified on a CLAIM across all its APPROVED certified
    (pending=True: submitted, not approved yet)
    bills — one claim is often certified in several bills, so the statement's difference must be
    claim − TOTAL certified. Bills certified straight from statement holds (before 31-12-2026) are
    left out: they certified holds, not the open part of the claim.
    By line number: two lines of an order can carry the same item code.
    """
    out = {}
    for typ, ItemModel in (("item", BillingItem), ("boq_item", BillingBoqItem)):
        q = (db.session.query(ItemModel.sl_no, func.coalesce(func.sum(ItemModel.amount), 0),
                              func.coalesce(func.sum(ItemModel.claim_qty), 0))
             .join(BillingMaster, BillingMaster.id == ItemModel.billing_id)
             .filter(BillingMaster.claim_bill_id == claim_bill_id,
                     BillingMaster.mode == "sale_certified_bill",
                     BillingMaster.workflow_status.like("Pending%") if pending
                     else BillingMaster.workflow_status == "Approved",
                     ~BillingMaster.id.in_(db.session.query(UncertifiedHoldRelease.bill_id))))
        for sl, amt, qty in q.group_by(ItemModel.sl_no).all():
            out[(typ, sl)] = (Decimal(str(amt or 0)), Decimal(str(qty or 0)).quantize(Decimal("0.0001")))
    return out


def _bill_rows(bill):
    """[(item_type, row)] of a bill, non-BOQ lines first."""
    return ([("item", r) for r in bill.items]
            + [("boq_item", r) for r in BillingBoqItem.query.filter_by(billing_id=bill.id)
               .order_by(BillingBoqItem.sl_no)])


_JUSTIFY_FIELDS = (
    ("overBillingCalculationMistake", "Over billing / calculation mistake"),
    ("certifiedHoldAmendmentPending", "Certified hold – amendment pending"),
    ("nonBoqItemsRate",               "Non-BOQ items rate"),
    ("holdWork",                      "Hold work"),
    ("holdForFullWorkNotCompleted",   "Hold – full work not completed"),
)


_REASON_COLUMNS = ("over_billing_calculation_mistake", "certified_hold_amendment_pending", "non_boq_items_rate",
                   "hold_work", "hold_for_full_work_not_completed")


def _check_justification(idx, row, claim_qty, cert_qty):
    """
    The justification quantities explain the gap between claim and
    certified (diff = claim qty − certified qty); they can never exceed it.
      diff ≥ 0 : holds ≥ 0 and 0 ≤ over-billing + holds ≤ diff
      diff < 0 : (certified more than claimed) holds must be 0 and
                 diff ≤ over-billing ≤ 0
    Over-billing / calculation mistake is the only field that may be negative.
    """
    vals = {k: Decimal(str(row.get(k) or 0)) for k, _ in _JUSTIFY_FIELDS}
    ob = vals.pop("overBillingCalculationMistake")
    holds = sum(vals.values(), Decimal("0"))
    label = f"Line {idx} ({row.get('itemCode') or ''})"
    tol = Decimal("0.0001")
    for k, name in _JUSTIFY_FIELDS[1:]:
        if vals[k] < 0:
            raise ValueError(f"{label}: {name} cannot be negative")
    diff = claim_qty - cert_qty
    total = ob + holds
    if diff >= 0:
        if total > diff + tol or total < -tol:
            raise ValueError(
                f"{label}: justified qty {float(total):g} must be between 0 and the difference qty "
                f"{float(diff):g} (claim {float(claim_qty):g} − certified {float(cert_qty):g})")
    else:
        if holds > tol:
            raise ValueError(f"{label}: certified ({float(cert_qty):g}) is more than claimed "
                             f"({float(claim_qty):g}) — hold quantities must be 0")
        if ob < diff - tol or ob > tol:
            raise ValueError(f"{label}: over-billing qty {float(ob):g} must be between {float(diff):g} and 0")


def _check_lines_not_in_other_statement(keys, ua_id=None):
    """
    A claim line may be explained by ONE active uncertified statement only — its
    holds post to the ledger, so a second statement for the same line would count
    them twice. To change it, reback the existing statement and edit it.
    keys: {(claim id, item type, sl no)} — by the CLAIM line, not by the certified
    bill it was picked from: a claim can have several.
    """
    claim_id = func.coalesce(BillingMaster.claim_bill_id, BillingMaster.id)
    q = (db.session.query(claim_id, UncertainAllocationLine.item_type, UncertainAllocationLine.boq_sl_no,
                          UncertainAllocationLine.item_code, UncertainAllocationMaster.ua_no)
         .join(UncertainAllocationMaster, UncertainAllocationMaster.id == UncertainAllocationLine.ua_id)
         .join(BillingMaster, BillingMaster.id == UncertainAllocationLine.billing_id)
         .filter(claim_id.in_({k[0] for k in keys}),
                 UncertainAllocationMaster.workflow_status.notin_(("Rejected", "Cancelled", "Deleted"))))
    if ua_id:
        q = q.filter(UncertainAllocationMaster.id != ua_id)
    clashes = sorted({f"{code} (in {ua_no})" for cid, typ, sl, code, ua_no in q.all()
                      if (cid, typ or "item", sl) in keys})
    if clashes:
        raise ValueError("Already in another uncertified statement: " + ", ".join(clashes[:10])
                         + (" …" if len(clashes) > 10 else "")
                         + ". Reback and edit that statement instead.")


def _claim_of_bill(bill_id, project_code, seen):
    """(bill, its claim) a statement line was picked from. Both must be approved and of this project."""
    if bill_id not in seen:
        bill = BillingMaster.query.get(bill_id) if bill_id else None
        if not bill or bill.project_code != project_code:
            raise ValueError("Pick the claim bill of every line — its bill was not found in this project")
        claim = BillingMaster.query.get(bill.claim_bill_id) if bill.claim_bill_id else bill
        for b in (bill, claim):
            if b.workflow_status != "Approved":
                raise ValueError(f"Bill {b.erp_no} is {b.workflow_status} — only approved bills can be explained")
        _check_certified(claim)
        seen[bill_id] = (bill, claim, {(typ, r.sl_no): r for typ, r in _bill_rows(claim)})
    return seen[bill_id]


def _save_lines(ua, lines_data):
    """
    Lines of a statement. Only the bill, the line and the reasons come from the screen: claim qty,
    rate and certified qty are read from the bills, because the holds are booked at qty × rate.
    """
    # A line keeps the CLAIM it explains (saved before 31-12-2026: one of its certified bills).
    seen, keys, cache = {}, set(), _ClaimCertified()      # queries per claim, not per line
    total_claim = total_cert = Decimal("0")
    orders = {}
    for idx, row in enumerate(lines_data, start=1):
        _, claim, claim_rows = _claim_of_bill(row.get("billingId"), ua.project_code, seen)
        typ = "boq_item" if row.get("itemType") == "boq_item" else "item"
        item = claim_rows.get((typ, int(row.get("boqSlNo") or 0)))
        if item is None:
            raise ValueError(f"Line {idx} ({row.get('itemCode') or ''}) is not on claim bill "
                             f"{claim.billing_no or claim.erp_no}")
        key = (claim.id, typ, item.sl_no)
        if key in keys:
            raise ValueError(f"Line {idx} ({item.item_code or ''}) is in this statement twice")
        keys.add(key)
        if claim.og_sale_order_id not in orders:
            orders[claim.og_sale_order_id] = (OgSaleOrderMaster.query.get(claim.og_sale_order_id)
                                              if claim.og_sale_order_id else None)
        og_so = orders[claim.og_sale_order_id]

        claim_qty, rate = Decimal(str(item.claim_qty or 0)), Decimal(str(item.rate or 0))
        claim_amt = Decimal(str(item.amount or 0))
        cert_amt, cert_qty = cache.get(claim.id, item.sl_no, typ)
        _check_justification(idx, {**row, "itemCode": item.item_code}, claim_qty, cert_qty)
        db.session.add(UncertainAllocationLine(
            ua_id=ua.id, sl_no=idx,
            og_sale_order_id=claim.og_sale_order_id, erp_no=claim.og_sale_order_erp_no,
            order_title=og_so.order_title if og_so else None, order_no=og_so.order_no if og_so else None,
            order_date=og_so.og_sale_order_date if og_so else None,
            billing_id=claim.id, bill_erp_no=claim.erp_no,
            og_sale_order_item_id=row.get("ogSaleOrderItemId"),
            item_type=typ, boq_sl_no=item.sl_no, item_code=item.item_code, item_name=item.item_name,
            item_name_desc=item.item_name_desc, unit=item.unit, og_boq_qty=item.order_qty,
            boq_qty=claim_qty, certified_qty=cert_qty, unit_rate=rate,
            claim_amount=claim_amt, certified_amount=cert_amt, difference=claim_amt - cert_amt,
            # reasons, stored as QTY
            over_billing_calculation_mistake=Decimal(str(row.get("overBillingCalculationMistake") or 0)),
            certified_hold_amendment_pending=Decimal(str(row.get("certifiedHoldAmendmentPending") or 0)),
            non_boq_items_rate=Decimal(str(row.get("nonBoqItemsRate") or 0)),
            hold_work=Decimal(str(row.get("holdWork") or 0)),
            hold_for_full_work_not_completed=Decimal(str(row.get("holdForFullWorkNotCompleted") or 0)),
            remarks=row.get("remarks"),
        ))
        total_claim += claim_amt
        total_cert += cert_amt
    _check_lines_not_in_other_statement(keys, ua.id)
    ua.total_claim, ua.total_certified, ua.total_difference = total_claim, total_cert, total_claim - total_cert


def _refresh_before_booking(ua):
    """
    Before a statement moves on: the client may have certified more since it was saved. Reads the
    certified figures again and refuses holds that are more than what is still not certified. A
    certified bill waiting for approval counts here: approved later, its qty would be held as well.
    """
    claim_ids, seen, cache = set(), {}, _ClaimCertified()
    for bill_id in {ln.billing_id for ln in ua.lines}:
        claim_ids.add(_claim_of_bill(bill_id, ua.project_code, seen)[1].id)
    # locked, so no certified bill of these claims is saved between this check and the booking
    BillingMaster.query.filter(BillingMaster.id.in_(claim_ids)).order_by(BillingMaster.id).with_for_update().all()
    total_cert, waiting = Decimal("0"), {}
    for ln in ua.lines:
        claim = seen[ln.billing_id][1]
        cert_amt, cert_qty = cache.get(claim.id, ln.boq_sl_no, ln.item_type)
        try:
            _check_justification(ln.sl_no, {
                "itemCode": ln.item_code,
                "overBillingCalculationMistake": ln.over_billing_calculation_mistake,
                "certifiedHoldAmendmentPending": ln.certified_hold_amendment_pending,
                "nonBoqItemsRate": ln.non_boq_items_rate, "holdWork": ln.hold_work,
                "holdForFullWorkNotCompleted": ln.hold_for_full_work_not_completed,
            }, Decimal(str(ln.boq_qty or 0)), cert_qty)
        except ValueError as e:
            raise ValueError(f"{e}. The certified quantity changed since this statement was saved — correct it first")
        if claim.id not in waiting:
            waiting[claim.id] = _claim_certified_all(claim.id, pending=True)
        soon = waiting[claim.id].get((ln.item_type or "item", ln.boq_sl_no), (0, Decimal("0")))[1]
        reasons = sum((Decimal(str(getattr(ln, c) or 0)) for c in _REASON_COLUMNS), Decimal("0"))
        if soon > 0 and reasons > Decimal(str(ln.boq_qty or 0)) - cert_qty - soon + Decimal("0.0001"):
            raise ValueError(f"Line {ln.sl_no} ({ln.item_code or ''}): {soon.normalize():f} is on a certified bill of "
                             f"claim {claim.billing_no or claim.erp_no} that waits for approval. Approve it or send it "
                             "back first, then explain what is left")
        ln.certified_qty, ln.certified_amount = cert_qty, cert_amt
        ln.difference = Decimal(str(ln.claim_amount or 0)) - cert_amt
        total_cert += cert_amt
    ua.total_certified, ua.total_difference = total_cert, Decimal(str(ua.total_claim or 0)) - total_cert


def create_ua(data, user_id):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        if not is_creator(project_code, get_approval_module(MODULE), user_id):
            return res("You are not authorised to create uncertain allocation", [], 403)

        lines_data = data.get("lines") or []
        if not lines_data:
            return res("At least one line is required", [], 400)
        ua_date = parse_entry_date(data.get("uaDate"), "Statement Date")
        if not ua_date:
            return res("Statement Date is required", [], 400)

        ua = UncertainAllocationMaster(
            ua_no        = _generate_ua_no(),
            ua_date      = ua_date,
            ua_uuid      = str(_uuid_lib.uuid4()),
            project_code = project_code,
            remarks      = data.get("remarks"),
            workflow_status = "Draft",
            current_level   = 0,
            locked          = False,
            created_by      = user_id,
        )
        db.session.add(ua)
        db.session.flush()
        _save_lines(ua, lines_data)

        db.session.commit()

        return res("Uncertain allocation created", {
            "uaId":  ua.id,
            "uaNo":  ua.ua_no,
            "uaUuid": ua.ua_uuid,
        }, 201)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. LIST
# ══════════════════════════════════════════════════════════════════

def get_ua_list(data):
    try:
        if not data.get("projectCode"):
            return res("projectCode required", [], 400)

        query = UncertainAllocationMaster.query.filter(
            UncertainAllocationMaster.project_code == data.get("projectCode")
        )

        if data.get("workflowStatus"):
            query = query.filter(UncertainAllocationMaster.workflow_status == data.get("workflowStatus"))
        if data.get("search"):
            query = query.filter(UncertainAllocationMaster.ua_no.ilike(f"%{data.get('search')}%"))

        rows = paginate_query(query.order_by(UncertainAllocationMaster.id.desc()))[0]

        result = [
            {
                "id":              r.id,
                "uaNo":            r.ua_no,
                "uaDate":          _fmt_date(r.ua_date),
                "projectCode":     r.project_code,
                "totalClaim":      float(r.total_claim      or 0),
                "totalCertified":  float(r.total_certified  or 0),
                "totalDifference": float(r.total_difference or 0),
                "workflowStatus":  r.workflow_status,
                "remarks":         r.remarks,
                "createdBy":       r.creator.username if r.creator else None,
                "createdAt":       _fmt_date(r.created_at),
                "createdTs":       created_ts(r.created_at),
            }
            for r in rows
        ]

        return res("Uncertain allocation list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. DETAILS
# ══════════════════════════════════════════════════════════════════

def _details(ua):
    lines = [_line_payload(ln, _cc) for _cc in [_ClaimCertified()] for ln in ua.lines]
    # the claims it explains, with the certified bills each figure comes from
    claim_ids = {b.claim_bill_id or b.id for b in {ln.claim_bill for ln in ua.lines if ln.claim_bill}}
    claims = (BillingMaster.query.filter(BillingMaster.id.in_(claim_ids)).order_by(BillingMaster.id).all()
              if claim_ids else [])
    claimed = round(sum(ln["claimAmount"] for ln in lines), 2)
    certified = round(sum(ln["certifiedAmount"] for ln in lines), 2)
    return {
        "id":              ua.id,
        "uaNo":            ua.ua_no,
        "uaDate":          _fmt_date(ua.ua_date),
        "uaUuid":          ua.ua_uuid,
        "projectCode":     ua.project_code,
        "remarks":         ua.remarks,
        # totals follow the (live) line values
        "totalClaim":      claimed,
        "totalCertified":  certified,
        "totalDifference": round(claimed - certified, 2),
        "workflowStatus":  ua.workflow_status,
        "currentLevel":    ua.current_level,
        "locked":          ua.locked,
        "createdBy":       ua.creator.username  if ua.creator  else None,
        "createdAt":       _fmt_date(ua.created_at),
        "submittedBy":     ua.submitter.username if ua.submitter else None,
        "submittedAt":     _fmt_date(ua.submitted_at),
        "approvedBy":      ua.approver.username  if ua.approver  else None,
        "finalApprovedAt": _fmt_date(ua.final_approved_at),
        "claims":          _claims_payload(claims),
        "lines":           lines,
    }


def _details_answer(ua):
    if not ua:
        return res("Uncertain allocation not found", [], 404)
    return res("Uncertain allocation details fetched", _details(ua), 200)


def get_ua_details(ua_id):
    try:
        return _details_answer(UncertainAllocationMaster.query.get(ua_id))
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_ua(ua_id, data, user_id):
    try:
        ua = locked(UncertainAllocationMaster, ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)

        if ua.locked:
            return res("Uncertain allocation cannot be edited", [], 400)

        if ua.workflow_status not in ["Draft", "Reback"]:
            return res("Only Draft or Reback records can be edited", [], 400)

        if not is_creator(ua.project_code, get_approval_module(MODULE), user_id):
            return res("You are not authorised to edit uncertain allocation", [], 403)

        lines_data = data.get("lines") or []
        if not lines_data:
            return res("At least one line is required", [], 400)
        from .held_work import bills_from_holds
        active = [b["erpNo"] for b in bills_from_holds(ua.id, active_only=True)]
        if active:
            return res("Held work of this statement is already on bill " + ", ".join(active)
                       + " — reject or delete that bill before editing the statement", [], 400)

        if data.get("uaDate") is not None:
            ua.ua_date = parse_entry_date(data.get("uaDate"), "Statement Date") or ua.ua_date
        if data.get("remarks") is not None:
            ua.remarks = data.get("remarks")

        # Replace all lines (with what rejected bills once took from them)
        UncertifiedHoldRelease.query.filter_by(ua_id=ua.id).delete()
        UncertainAllocationLine.query.filter_by(ua_id=ua.id).delete()
        db.session.flush()
        db.session.expire(ua, ["lines"])
        _save_lines(ua, lines_data)

        if ua.workflow_status == "Reback":
            ua.correction_sent_at = None

        ua.updated_by = user_id
        ua.updated_at = datetime.utcnow()

        db.session.commit()

        return res("Uncertain allocation updated", {"uaId": ua.id, "uaNo": ua.ua_no}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_ua(ua_id, submitted_by=None):
    try:
        ua = locked(UncertainAllocationMaster, ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)
        if ua.workflow_status not in ["Draft", "Reback"]:
            return res("Already submitted", [], 400)
        if not ua.lines:
            return res("No lines found", [], 400)
        _refresh_before_booking(ua)

        if ua.workflow_status == "Reback":
            ua.current_level = 0

        first_level = get_first_approver(ua.project_code, get_approval_module(MODULE))

        if not first_level:
            ua.workflow_status   = "Approved"
            ua.locked            = True
            ua.approved_by       = submitted_by
            ua.submitted_at      = datetime.utcnow()
            ua.final_approved_at = datetime.utcnow()

            from app.modules.finance.accounting import post_or_error
            err = post_or_error("uncertified_statement", ua.id, submitted_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)
        else:
            ua.workflow_status = f"Pending_L{first_level.level_no}"
            ua.current_level   = first_level.level_no
            ua.locked          = True
            ua.submitted_at    = datetime.utcnow()

        create_history(
            project_code=ua.project_code, module_code=MODULE,
            record_id=ua.id, level_no=ua.current_level,
            action="SUBMIT", action_by=submitted_by,
        )

        ua.submitted_by = submitted_by
        ua.updated_by   = submitted_by
        ua.updated_at   = datetime.utcnow()

        db.session.commit()

        return res("Uncertain allocation submitted", {
            "uaId": ua.id, "uaNo": ua.ua_no, "workflowStatus": ua.workflow_status,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_ua(ua_id, approved_by=None, comments=None):
    try:
        ua = locked(UncertainAllocationMaster, ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)
        if not ua.workflow_status.startswith("Pending"):
            return res("Not pending approval", [], 400)

        if not is_current_approver(ua.project_code, get_approval_module(MODULE), ua.current_level, approved_by):
            return res("You are not the current approver", [], 403)

        gap = get_gap_level(ua.project_code, get_approval_module(MODULE), ua.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign before approving.", [], 400)

        next_level = get_next_approver(ua.project_code, get_approval_module(MODULE), ua.current_level)

        if next_level:
            create_history(project_code=ua.project_code, module_code=MODULE, record_id=ua.id,
                           level_no=ua.current_level, action="APPROVE",
                           action_by=approved_by, comments=comments)
            ua.current_level   = next_level.level_no
            ua.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(project_code=ua.project_code, module_code=MODULE, record_id=ua.id,
                           level_no=ua.current_level, action="FINAL_APPROVE",
                           action_by=approved_by, comments=comments)
            ua.workflow_status   = "Approved"
            ua.locked            = True
            ua.approved_by       = approved_by
            ua.final_approved_at = datetime.utcnow()
            _refresh_before_booking(ua)

            from app.modules.finance.accounting import post_or_error
            err = post_or_error("uncertified_statement", ua.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        ua.updated_by = approved_by
        ua.updated_at = datetime.utcnow()
        db.session.commit()

        return res("Approved", {
            "uaId": ua.id, "workflowStatus": ua.workflow_status, "currentLevel": ua.current_level,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 8. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_ua(ua_id, reback_by=None, comments=None):
    try:
        ua = locked(UncertainAllocationMaster, ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)
        if not ua.workflow_status.startswith("Pending"):
            return res("Not pending approval", [], 400)
        if not comments:
            return res("Comments required", [], 400)

        if not is_current_approver(ua.project_code, get_approval_module(MODULE), ua.current_level, reback_by):
            return res("You are not the current approver", [], 403)

        ua.workflow_status    = "Reback"
        ua.locked             = False
        ua.correction_sent_at = datetime.utcnow()
        ua.updated_by         = reback_by
        ua.updated_at         = datetime.utcnow()

        create_history(project_code=ua.project_code, module_code=MODULE, record_id=ua.id,
                       level_no=ua.current_level, action="REBACK",
                       action_by=reback_by, comments=comments)

        db.session.commit()

        return res("Sent for correction", {"uaId": ua.id, "workflowStatus": ua.workflow_status}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 9. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_ua(ua_id, rejected_by=None, comments=None):
    try:
        ua = locked(UncertainAllocationMaster, ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)
        if not ua.workflow_status.startswith("Pending"):
            return res("Not pending approval", [], 400)
        if not comments:
            return res("Comments required", [], 400)

        if not is_current_approver(ua.project_code, get_approval_module(MODULE), ua.current_level, rejected_by):
            return res("You are not the current approver", [], 403)

        ua.workflow_status = "Rejected"
        ua.locked          = True
        ua.rejected_at     = datetime.utcnow()
        ua.rejected_by     = rejected_by
        ua.status          = "Inactive"
        ua.updated_by      = rejected_by
        ua.updated_at      = datetime.utcnow()

        create_history(project_code=ua.project_code, module_code=MODULE, record_id=ua.id,
                       level_no=ua.current_level, action="REJECT",
                       action_by=rejected_by, comments=comments)

        db.session.commit()

        return res("Rejected", {"uaId": ua.id, "workflowStatus": ua.workflow_status}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 10. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_ua_history(ua_id):
    try:
        ua = UncertainAllocationMaster.query.get(ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)

        rows = get_history(MODULE, ua.id)

        history = [
            {
                "id":        r.id,
                "action":    r.action,
                "level":     r.level_no,
                "comments":  r.comments,
                "actionBy":  r.user.username if r.user else None,
                "createdAt": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else None,
            }
            for r in rows
        ]

        steps = get_approval_steps(ua.project_code, MODULE, ua, rows)

        return res("History fetched", {
            "workflowStatus": ua.workflow_status,
            "currentLevel":   ua.current_level,
            "approvalSteps":  steps,
            "history":        history,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 11. MY APPROVAL STATUS
# ══════════════════════════════════════════════════════════════════

def get_ua_my_approval_status(ua_id, user_id):
    try:
        ua = UncertainAllocationMaster.query.get(ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)
        data = get_my_approval_status(ua.project_code, MODULE, ua, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 12. GET BY UUID  (no-auth, for print page)
# ══════════════════════════════════════════════════════════════════

def get_ua_by_uuid(ua_uuid):
    try:
        return _details_answer(UncertainAllocationMaster.query.filter_by(ua_uuid=ua_uuid).first())
    except Exception as e:
        return res(str(e), [], 500)


def delete_uncertain_allocation(ua_id):
    from sqlalchemy.exc import SQLAlchemyError
    try:
        ua = locked(UncertainAllocationMaster, ua_id)
        if not ua:
            return res("Uncertain Allocation not found", [], 404)
        if ua.locked:
            return res("Only draft Uncertain Allocation can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("UncertainAllocationMaster", ua_id, ua)
        if not can_delete:
            return res(msg, [], 400)
        UncertifiedHoldRelease.query.filter_by(ua_id=ua.id).delete()
        UncertainAllocationLine.query.filter_by(ua_id=ua.id).delete()
        db.session.delete(ua)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("UNCERTAIN_ALLOCATION", ua_id)
        return res("Uncertain Allocation deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)
