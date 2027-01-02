from app.utils.date_utils import created_ts, parse_entry_date
from bisect import bisect_left
from decimal import Decimal, ROUND_HALF_UP
from sqlalchemy import and_, func, or_, text
from sqlalchemy.orm import aliased
from sqlalchemy.exc import SQLAlchemyError, IntegrityError
from app.extensions import db
from datetime import datetime
import uuid as _uuid
import json

from app.models.billingMaster import BillingMaster, BillingItem, BillingBoqItem
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.cc_code import CCCode
from app.models.uncertainAllocation import UncertainAllocationMaster, UncertifiedHoldRelease
from app.modules.project_mgmt.custom_billing.og_sale_order.amendment import tag_rows as _tag_amendment_rows
from app.modules.project_mgmt.custom_billing.signed_qty import cap, rest, within
from app.modules.project_mgmt.custom_billing.uncertain_allocation.held_work import (
    follow_bill_qty, from_holds_payload, held_on_claims, open_holds, reclaimed_by_bill, reclaimed_rows,
)
from app.cloudinary_uploader import upload_file_to_bunny, delete_file_from_storage
from app.response import res
from app.models.user import User
from app.modules.communication import whatsapp_events as wa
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
from app.utils.row_lock import locked

VALID_MODES = ("sale_claim_bill", "sale_certified_bill")


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _module_for(mode):
    return "sale_claim_bill" if mode == "sale_claim_bill" else "sale_certified_bill"


def _upload_billing_attachment(file, billing_no):
    if not file or not file.filename:
        return None
    return upload_file_to_bunny(
        file=file,
        mainFolder="billing",
        subFolder=billing_no,
        fileName="attachment",
    )


def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


# ── "Previous" figures of a running (RA) bill ─────────────────────
# Bills of one sale order run in sequence: Bill Date, then id. What a bill shows as
# "previous" / "pre certified" is what the client certified BEFORE it — never the bill
# itself and never a later bill, so RA-01 stays 0 however many bills follow.
#   certified bill  Approved certified bills placed before it
#   claim bill      Approved certified bills whose CLAIM is placed before it
# Always worked out from the bills. billing_master.pre_certified_amount / total_claim
# are only what was true on the day the bill was saved: do not show or add them up.

def _placed_before(date_col, id_col, bill_date, bill_id):
    """Filters: rows placed before (bill_date, bill_id). A bill not saved yet has no id and
    comes after every bill of its date; with no date either, after every bill."""
    out = [id_col != bill_id] if bill_id else []
    if bill_date:
        same_day = date_col == bill_date
        out.append(or_(date_col < bill_date, and_(same_day, id_col < bill_id) if bill_id else same_day))
    return out


def _certified_before_filter(q, og_sale_order_no, project_code, mode, bill_date, bill_id):
    """Keep the Approved certified bills that count as previous. `q` selects from BillingMaster."""
    q = q.filter(BillingMaster.og_sale_order_erp_no == og_sale_order_no,
                 BillingMaster.project_code == project_code,
                 BillingMaster.mode == "sale_certified_bill",
                 BillingMaster.workflow_status == "Approved")
    date_col, id_col = BillingMaster.billing_date, BillingMaster.id
    if mode == "sale_claim_bill":
        parent = aliased(BillingMaster)
        q = q.outerjoin(parent, parent.id == BillingMaster.claim_bill_id)
        date_col, id_col = func.coalesce(parent.billing_date, date_col), func.coalesce(parent.id, id_col)
    return q.filter(*_placed_before(date_col, id_col, bill_date, bill_id))


def _get_pre_certified(og_sale_order_no, project_code, mode, bill_date=None, bill_id=None):
    """Basic amount certified on the order before this bill."""
    q = _certified_before_filter(db.session.query(func.sum(BillingMaster.this_bill_claim)),
                                 og_sale_order_no, project_code, mode, bill_date, bill_id)
    return Decimal(str(q.scalar() or 0))


def _get_certified_by_item(og_sale_order_no, project_code, mode, bill_date=None, bill_id=None):
    """The same per line: (items, boq), each {sl_no: {'amount', 'qty'}}."""
    out = []
    for model in (BillingItem, BillingBoqItem):
        q = (db.session.query(model.sl_no, func.sum(model.amount), func.sum(model.claim_qty))
             .join(BillingMaster, BillingMaster.id == model.billing_id))
        q = _certified_before_filter(q, og_sale_order_no, project_code, mode, bill_date, bill_id)
        out.append({sl: {"amount": Decimal(str(amt or 0)), "qty": Decimal(str(qty or 0))}
                    for sl, amt, qty in q.group_by(model.sl_no).all()})
    return tuple(out)


def _get_claimed_before(og_sale_order_no, project_code, bill_date=None, bill_id=None):
    """
    Approved claims placed before this claim:
      (basic amount of them the client has not certified, {sl_no: qty} items, {sl_no: qty} boq)
    Held work that one of them, or this claim, claimed again counts once: on the newer claim.
    """
    where = [BillingMaster.og_sale_order_erp_no == og_sale_order_no,
             BillingMaster.project_code == project_code,
             BillingMaster.mode == "sale_claim_bill",
             BillingMaster.workflow_status == "Approved",
             *_placed_before(BillingMaster.billing_date, BillingMaster.id, bill_date, bill_id)]
    claims = {cid: Decimal(str(amt or 0)) for cid, amt in
              db.session.query(BillingMaster.id, BillingMaster.this_bill_claim).filter(*where)}
    if not claims:
        return Decimal("0"), {}, {}
    certified = {cid: Decimal(str(amt or 0)) for cid, amt in
                 db.session.query(BillingMaster.claim_bill_id, func.sum(BillingMaster.this_bill_claim))
                 .filter(BillingMaster.claim_bill_id.in_(list(claims)),
                         BillingMaster.mode == "sale_certified_bill",
                         BillingMaster.workflow_status == "Approved")
                 .group_by(BillingMaster.claim_bill_id)}
    again = [r for r in reclaimed_rows(project_code, og_sale_order_no)
             if r["billId"] == bill_id or r["billId"] in claims]
    for r in again:
        if r["fromClaimId"] in claims:
            claims[r["fromClaimId"]] -= r["amount"]
    mixed = _bills_with_negative_lines(claims)
    waiting = Decimal("0")
    for cid, amt in claims.items():
        left = amt - certified.get(cid, Decimal("0"))
        # a deduction that is still to be certified lowers what the client has to certify
        waiting += left if cid in mixed else max(left, Decimal("0"))
    qty = [{sl: Decimal(str(q or 0)) for sl, q in
            db.session.query(model.sl_no, func.sum(model.claim_qty))
            .join(BillingMaster, BillingMaster.id == model.billing_id).filter(*where).group_by(model.sl_no)}
           for model in (BillingItem, BillingBoqItem)]
    for r in again:
        typ, sl = r["row"]
        rows = qty[1 if typ == "boq" else 0]
        if r["fromClaimId"] in claims and sl in rows:
            rows[sl] = rest(rows[sl], r["qty"])
    return waiting, qty[0], qty[1]


def _bills_with_negative_lines(ids):
    return {bid for model in (BillingItem, BillingBoqItem) for (bid,) in
            db.session.query(model.billing_id).filter(model.billing_id.in_(list(ids)), model.claim_qty < 0).distinct()}


def certified_before_by_bill(project_code):
    """{bill id: _get_pre_certified of that bill} for every claim / certified bill of a project, in one query."""
    B = BillingMaster
    rows = db.session.query(B.id, B.mode, B.billing_date, B.og_sale_order_erp_no, B.claim_bill_id,
                            B.this_bill_claim, B.workflow_status).filter(B.project_code == project_code).all()
    place = {r.id: (r.billing_date, r.id) for r in rows}
    certs = {}                                    # (order, mode asking) → [(place, amount)]
    for r in rows:
        if r.mode == "sale_certified_bill" and r.workflow_status == "Approved":
            amt = Decimal(str(r.this_bill_claim or 0))
            certs.setdefault((r.og_sale_order_erp_no, "sale_certified_bill"), []).append((place[r.id], amt))
            certs.setdefault((r.og_sale_order_erp_no, "sale_claim_bill"), []).append(
                (place.get(r.claim_bill_id) or place[r.id], amt))
    running = {}
    for key, lst in certs.items():
        lst.sort()
        total, sums = Decimal("0"), [Decimal("0")]
        for _, amt in lst:
            total += amt
            sums.append(total)
        running[key] = ([p for p, _ in lst], sums)
    out = {}
    for r in rows:
        places, sums = running.get((r.og_sale_order_erp_no, r.mode), ([], [Decimal("0")]))
        out[r.id] = sums[bisect_left(places, place[r.id])]
    return out


_INACTIVE_BILL = ("Rejected", "Cancelled", "Deleted")


def _claim_qty_by_row(claim_bill_id):
    """{('item'|'boq', sl_no): (qty, label)} of a claim bill."""
    out = {}
    for typ, model in (("item", BillingItem), ("boq", BillingBoqItem)):
        for r in model.query.filter_by(billing_id=claim_bill_id).all():
            q, lbl = out.get((typ, r.sl_no), (Decimal("0"), r.item_code or r.item_name or str(r.sl_no)))
            out[(typ, r.sl_no)] = (q + Decimal(str(r.claim_qty or 0)), lbl)
    return out


def _certified_qty_by_row(claim_bill_id, exclude_id=None):
    """{('item'|'boq', sl_no): qty} certified against a claim — every certified
    bill that is not rejected / cancelled (drafts and pending included, so two
    drafts can never together pass the claim)."""
    out = {}
    for typ, model in (("item", BillingItem), ("boq", BillingBoqItem)):
        q = (db.session.query(model.sl_no, func.sum(model.claim_qty))
             .join(BillingMaster, BillingMaster.id == model.billing_id)
             .filter(BillingMaster.claim_bill_id == claim_bill_id,
                     BillingMaster.mode == "sale_certified_bill",
                     BillingMaster.workflow_status.notin_(_INACTIVE_BILL)))
        if exclude_id:
            q = q.filter(BillingMaster.id != exclude_id)
        for sl, qty in q.group_by(model.sl_no).all():
            out[(typ, sl)] = out.get((typ, sl), Decimal("0")) + Decimal(str(qty or 0))
    return out


def _rows_qty(items_raw, boq_raw):
    """{('item'|'boq', sl_no): qty} from posted rows (same sl_no rule as _build_rows)."""
    out = {}
    for typ, rows in (("item", items_raw), ("boq", boq_raw)):
        for idx, row in enumerate(rows or [], start=1):
            k = (typ, row.get("slNo") or idx)
            out[k] = out.get(k, Decimal("0")) + Decimal(str(row.get("claimQty") or 0))
    return out


def claim_certification_status_bulk(claim_bill_ids, exclude_id=None):
    """
    {claim_id: status} for many claims in 4 queries (no per-claim queries):
      certified  — rows covered by APPROVED certified bills
      inProgress — rows covered by draft / pending certified bills (they
                   reserve the qty until approved, rejected, cancelled or
                   deleted — then it is free again automatically)
      onStatement — rows an uncertified statement explains: the client can only
                   certify them on a new claim made from that statement
      left       — claim − (certified + inProgress + onStatement), never below 0
    exclude_id: a certified bill being edited — its own qty is not counted.
    Amounts at the claim rows' rates.
    """
    ids = list({int(i) for i in claim_bill_ids if i})
    if not ids:
        return {}
    claim_rows = {}                       # claim_id → {(typ, sl): (qty, rate)}
    approved, pending = {}, {}            # claim_id → {(typ, sl): qty}
    for typ, model in (("item", BillingItem), ("boq", BillingBoqItem)):
        for cid, sl, qty, rate in (db.session.query(model.billing_id, model.sl_no,
                                                     func.sum(model.claim_qty), func.max(model.rate))
                                   .filter(model.billing_id.in_(ids))
                                   .group_by(model.billing_id, model.sl_no).all()):
            claim_rows.setdefault(cid, {})[(typ, sl)] = (Decimal(str(qty or 0)), Decimal(str(rate or 0)))
        q = (db.session.query(BillingMaster.claim_bill_id, model.sl_no, BillingMaster.workflow_status,
                              func.sum(model.claim_qty))
             .join(BillingMaster, BillingMaster.id == model.billing_id)
             .filter(BillingMaster.claim_bill_id.in_(ids),
                     BillingMaster.mode == "sale_certified_bill",
                     BillingMaster.workflow_status.notin_(_INACTIVE_BILL)))
        if exclude_id:
            q = q.filter(BillingMaster.id != exclude_id)
        for cid, sl, status, qty in q.group_by(BillingMaster.claim_bill_id, model.sl_no,
                                                BillingMaster.workflow_status).all():
            bucket = (approved if status == "Approved" else pending).setdefault(cid, {})
            bucket[(typ, sl)] = bucket.get((typ, sl), Decimal("0")) + Decimal(str(qty or 0))

    on_statement = held_on_claims(ids)
    out = {}
    for cid in ids:
        rows, held = claim_rows.get(cid, {}), on_statement.get(cid, {})
        a_map, p_map = approved.get(cid, {}), pending.get(cid, {})
        claim_amt = cert_amt = prog_amt = left_amt = held_amt = Decimal("0")
        fully = bool(rows)
        for k, (qty, rate) in rows.items():
            a, p_ = a_map.get(k, Decimal("0")), p_map.get(k, Decimal("0"))
            h = held.get(k, (Decimal("0"), None))[0]
            left = rest(qty, a + p_ + h)
            claim_amt += qty * rate
            cert_amt += cap(a, qty) * rate
            prog_amt += cap(p_, rest(qty, a)) * rate
            held_amt += cap(h, rest(qty, a + p_)) * rate
            left_amt += left * rate
            if abs(left) > Decimal("0.0001"):
                fully = False
        out[cid] = {
            "claimAmount": float(claim_amt), "certifiedAmount": float(cert_amt),
            "inProgressAmount": float(prog_amt), "leftAmount": float(left_amt),
            "onStatementAmount": float(held_amt),
            "fullyCertified": fully,
        }
    return out


def claim_certification_status(claim_bill_id, exclude_id=None):
    return claim_certification_status_bulk([claim_bill_id], exclude_id).get(int(claim_bill_id), {})


def check_certified_within_claim(claim_bill_id, this_rows, exclude_id=None):
    """
    A client certifies part (or all) of a CLAIM — never more. Per claim row:
    already certified (other bills) + held on an uncertified statement + this
    bill ≤ claimed qty. Otherwise the statement's difference (claim − certified)
    goes negative, or held work is revenue twice (as hold and as certified).
    The certified total of a row stays between 0 and its claimed qty, so a negative claim
    row is certified negative, and a negative qty takes back what was certified before.
    Raises ValueError listing every row that would exceed.
    """
    claim = _claim_qty_by_row(claim_bill_id)
    done = _certified_qty_by_row(claim_bill_id, exclude_id)
    on_statement = held_on_claims([claim_bill_id]).get(int(claim_bill_id), {})
    errors = []
    for k, qty in this_rows.items():
        if qty == 0:
            continue
        if k not in claim:
            errors.append(f"row {k[1]} is not on the claim bill")
            continue
        claimed, lbl = claim[k]
        prev = done.get(k, Decimal("0"))
        held, statements = on_statement.get(k, (Decimal("0"), ()))
        if not within(prev + qty, claimed):
            if claimed == 0:
                errors.append(f"{lbl}: nothing is claimed on this row — you entered {qty.normalize():f}")
                continue
            if (prev + qty) * claimed < 0:
                errors.append(f"{lbl}: claimed {claimed.normalize():f}, already certified {prev.normalize():f} — with "
                              f"{qty.normalize():f} the certified total would be {(prev + qty).normalize():f}, it must "
                              f"stay between 0 and {claimed.normalize():f}")
                continue
        if not within(prev + held + qty, claimed) and qty * claimed > 0:
            left = rest(claimed, prev + held)
            on_hold = (f", {held.normalize():f} on Uncertified Statement {', '.join(sorted(statements))} — claim held "
                       "work again from there" if held else "")
            errors.append(f"{lbl}: only {left.normalize():f} left on the claim (claimed {claimed.normalize():f}, "
                          f"already certified {prev.normalize():f}{on_hold}) — you entered {qty.normalize():f}")
    if errors:
        raise ValueError("Certified qty is more than what is left on the claim. " + "; ".join(errors[:8])
                         + (" …" if len(errors) > 8 else ""))


def check_claim_not_below_certified(claim_bill_id, claim_rows):
    """Editing a claim: no row may drop below what is already certified on it."""
    done = _certified_qty_by_row(claim_bill_id)
    errors = []
    for k, cert in done.items():
        new = claim_rows.get(k, Decimal("0"))
        if not within(cert, new):
            errors.append(f"row {k[1]}: claim {new.normalize():f} is below the {cert.normalize():f} already certified")
    if errors:
        raise ValueError("Claim qty cannot be less than what is already certified — " + "; ".join(errors[:8]))


def _get_billed_amount(og_sale_order_no, project_code, mode):
    """Approved bills of the order; work claimed again from a hold counts once."""
    again = (sum((r["amount"] for r in reclaimed_rows(project_code, og_sale_order_no) if r["status"] == "Approved"),
                 Decimal("0")) if mode == "sale_claim_bill" else Decimal("0"))
    return -again + Decimal(str(
        db.session.query(
            func.coalesce(func.sum(BillingMaster.this_bill_claim), 0)
        )
        .filter(
            BillingMaster.og_sale_order_erp_no == og_sale_order_no,
            BillingMaster.project_code     == project_code,
            BillingMaster.mode             == mode,
            BillingMaster.workflow_status  == "Approved",
        )
        .scalar() or 0
    ))


def _get_order_financials(og_sale_order_no, project_code):
    og_so = OgSaleOrderMaster.query.filter_by(
        erp_no=og_sale_order_no,
        project_code=project_code,
    ).first()
    return _financials(og_so) if og_so else None


def _financials(og_so):
    return {
        "ogSaleOrderId":   og_so.id,
        "ogSaleOrderNo":   og_so.erp_no,
        "ogSaleOrderDate": _fmt_date(og_so.og_sale_order_date),
        "orderNo":         og_so.order_no,
        "orderTitle":      og_so.order_title,
        "basicAmount":     float(og_so.basic_amount or 0),
        "gstAmount":       float(og_so.gst_amount   or 0),
        "totalAmount":     float(og_so.total_amount  or 0),
    }


def _normalize_erp_no(erp_no):
    """Remove all spaces and uppercase."""
    return erp_no.replace(" ", "").upper()


def _assert_erp_no_unique(erp_no, exclude_id=None):
    normalised = _normalize_erp_no(erp_no)
    lock_key   = hash(normalised) & 0x7FFFFFFFFFFFFFFF
    db.session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": lock_key})
    q = BillingMaster.query.filter(BillingMaster.erp_no == normalised)
    if exclude_id:
        q = q.filter(BillingMaster.id != exclude_id)
    if q.first():
        raise ValueError(f"ERP No '{normalised}' already exists")


def generate_billing_no(mode):
    prefix = "CLM" if mode == "sale_claim_bill" else "CRT"
    rows = (
        db.session.query(BillingMaster.erp_no)
        .filter(BillingMaster.mode == mode)
        .with_for_update()
        .all()
    )
    max_num = 0
    for (val,) in rows:
        if not val or not val.startswith(prefix):
            continue
        try:
            n = int(val[len(prefix):])
            if n > max_num:
                max_num = n
        except (ValueError, TypeError):
            pass
    return f"{prefix}{str(max_num + 1).zfill(3)}"


def _bills_under_og_so(og_sale_order_no, project_code, mode):
    rows = (
        BillingMaster.query
        .filter(
            BillingMaster.og_sale_order_erp_no == og_sale_order_no,
            BillingMaster.project_code     == project_code,
            BillingMaster.mode             == mode,
        )
        .order_by(BillingMaster.id.asc())
        .all()
    )
    return [_bill_under(r) for r in rows]


def _bill_under(r):
    return {
        "id":             r.id,
        "erpNo":          r.erp_no,
        "billingDate":    _fmt_date(r.billing_date),
        "thisBillClaim":  float(r.this_bill_claim or 0),
        "workflowStatus": r.workflow_status,
    }


def _order_figures(project_code):
    """{(order no, mode): (billed amount, bills under the order)} and {order no: order financials} of a
    project, read once for the bill list. Same as _get_billed_amount, _bills_under_og_so and
    _get_order_financials, which answer for one order."""
    B = BillingMaster
    billed, bills = {}, {}
    for r in (db.session.query(B.id, B.erp_no, B.billing_date, B.this_bill_claim, B.workflow_status,
                               B.og_sale_order_erp_no, B.mode)
              .filter(B.project_code == project_code).order_by(B.id.asc())):
        key = (r.og_sale_order_erp_no, r.mode)
        bills.setdefault(key, []).append(_bill_under(r))
        if r.workflow_status == "Approved":
            billed[key] = billed.get(key, 0) + (r.this_bill_claim or 0)
    for r in reclaimed_rows(project_code=project_code):
        if r["status"] == "Approved":
            billed[(r["orderNo"], "sale_claim_bill")] -= r["amount"]
    orders = {o.erp_no: _financials(o) for o in OgSaleOrderMaster.query
              .filter_by(project_code=project_code).order_by(OgSaleOrderMaster.id.desc())}
    return {key: (Decimal(str(billed.get(key) or 0)), rows) for key, rows in bills.items()}, orders


def _cc_name_map(cc_codes):
    """Batch-lookup cc_code → cc_name from the CCCode table."""
    codes = list({c for c in cc_codes if c})
    if not codes:
        return {}
    return {cc.cc_code: cc.cc_name for cc in CCCode.query.filter(CCCode.cc_code.in_(codes)).all()}


def _serialize_rows(rows):
    cc_map = _cc_name_map([item.cc_code for item in rows])
    result = []
    for item in rows:
        result.append({
            "id":              item.id,
            "slNo":            item.sl_no,
            "itemCode":        item.item_code,
            "itemName":        item.item_name,
            "itemDescription": item.item_name_desc,
            "unit":            item.unit,
            "orderQty":        float(item.order_qty   or 0),
            "claimQty":        float(item.claim_qty   or 0),
            "certifiedQty":    float(item.claim_qty   or 0),
            "rate":            float(item.rate         or 0),
            "amount":          float(item.amount       or 0),
            "gstPercent":      float(item.gst_percent  or 0),
            "gstAmount":       float(item.gst_amount   or 0),
            "ccCode":          item.cc_code,
            "ccName":          cc_map.get(item.cc_code) if item.cc_code else None,
        })
    return result


def _items_to_lookup(items, desc_attr="item_description"):
    """Build {slNo: field_dict} from a list of OgSaleOrderItem or BillingItem objects."""
    return {
        item.sl_no: {
            "itemName":        item.item_name,
            "itemCode":        item.item_code,
            "itemDescription": getattr(item, desc_attr, None),
            "unit":            item.unit,
            "rate":            float(item.rate        or 0),
            "gstPercent":      float(item.gst_percent or 0),
            "ccCode":          getattr(item, "cc_code", None),
        }
        for item in items
    }


def _q2(d):
    return d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _bill_date(raw):
    d = parse_entry_date(raw, "Bill Date")
    if d is None:
        raise ValueError("Bill Date is required")
    return d


def _claim_to_certify(claim_id, project_code):
    """(claim bill locked for this transaction, None) or (None, error answer)."""
    claim = BillingMaster.query.filter_by(id=int(claim_id)).with_for_update().first()
    if not claim:
        return None, res("Claim bill not found", [], 404)
    if claim.mode != "sale_claim_bill":
        return None, res("Referenced bill is not a sale claim bill", [], 400)
    if claim.workflow_status != "Approved":
        return None, res("Claim bill must be Approved before certifying", [], 400)
    if claim.project_code != project_code:
        return None, res("Claim bill does not belong to this project", [], 403)
    return claim, None


def certified_before_claim(cert_date, claim):
    """Warning text when a certified bill is dated before its claim, else None. Only a warning: some
    clients date both by the billing period."""
    if not cert_date or not claim or not claim.billing_date or cert_date >= claim.billing_date:
        return None
    return (f"Certified bill date {cert_date:%d-%m-%Y} is before the date of its claim "
            f"{claim.billing_no or claim.erp_no} ({claim.billing_date:%d-%m-%Y}). Please check the date.")


def _build_rows(raw_rows, billing_id, model_class, source_lookup=None):
    """Build BillingItem or BillingBoqItem rows; returns (objects, total_basic, total_gst).
    source_lookup: {slNo: {itemName, itemCode, itemDescription, unit, rate, gstPercent}}
    Missing fields are auto-filled from source_lookup by matching slNo.
    """
    total_basic = Decimal('0')
    total_gst   = Decimal('0')
    objects     = []
    for idx, row in enumerate(raw_rows, start=1):
        item_name = (row.get("itemName") or "").strip() or None
        item_code = row.get("itemCode")
        item_desc = row.get("itemDescription")
        unit      = (row.get("unit") or "").strip() or None
        rate      = row.get("rate")
        gst_pct   = row.get("gstPercent")
        cc_code   = (str(row.get("ccCode") or "").strip() or None)

        # Auto-fill missing fields from source lookup using slNo
        if source_lookup:
            sl_no = row.get("slNo") or idx
            src = source_lookup.get(sl_no)
            if src:
                item_name = item_name or (src["itemName"] or "").strip() or None
                item_code = item_code or src["itemCode"]
                item_desc = item_desc or src["itemDescription"]
                unit      = unit      or (src["unit"] or "").strip() or None
                cc_code   = cc_code   or src.get("ccCode")
                if rate is None:
                    rate = src["rate"]
                if gst_pct is None:
                    gst_pct = src["gstPercent"]

        if not item_name:
            raise ValueError(f"Item {idx}: itemName is required")
        if not unit:
            raise ValueError(f"Item {idx}: unit is required")
        if rate is None:
            raise ValueError(f"Item {idx}: rate is required")

        order_qty   = Decimal(str(row.get("orderQty") or 0))
        claim_qty   = Decimal(str(row.get("claimQty") or 0))
        rate        = Decimal(str(rate    or 0))
        gst_pct     = Decimal(str(gst_pct or 0))
        # rounded per line, so the bill total is exactly the sum of its lines
        amount      = _q2(claim_qty * rate)
        gst_amount  = _q2(amount * gst_pct / 100)

        obj = model_class(
            billing_id     = billing_id,
            sl_no          = row.get("slNo") or idx,
            item_code      = item_code,
            item_name      = item_name,
            item_name_desc = item_desc,
            unit           = unit,
            order_qty      = order_qty,
            claim_qty      = claim_qty,
            rate           = rate,
            amount         = amount,
            gst_percent    = gst_pct,
            gst_amount     = gst_amount,
            cc_code        = cc_code,
        )
        objects.append(obj)
        total_basic += amount
        total_gst   += gst_amount
    return objects, total_basic, total_gst


def _build_detail_payload(bill):
    mode      = bill.mode
    order_fin = _get_order_financials(bill.og_sale_order_erp_no, bill.project_code)
    billed    = _get_billed_amount(bill.og_sale_order_erp_no, bill.project_code, mode)
    bills     = _bills_under_og_so(bill.og_sale_order_erp_no, bill.project_code, mode)
    order_basic = Decimal(str(order_fin["basicAmount"])) if order_fin else Decimal('0')
    job_balance = float(order_basic - billed)

    order_ref = (bill.og_sale_order_erp_no, bill.project_code)
    pre_certified_amount = _get_pre_certified(*order_ref, mode, bill.billing_date, bill.id)
    pre_items_map, pre_boq_map = _get_certified_by_item(*order_ref, mode, bill.billing_date, bill.id)
    this_basic, this_gst = Decimal(str(bill.this_bill_claim or 0)), Decimal(str(bill.gst_amount or 0))

    claim_bill_erp_no = claim_billing_no = claim_date = None
    claim_qty_by_row = {}                 # BOQ and non-BOQ lines both number from 1
    if bill.claim_bill_id:
        cb = BillingMaster.query.get(bill.claim_bill_id)
        if cb:
            claim_bill_erp_no, claim_billing_no, claim_date = cb.erp_no, cb.billing_no, cb.billing_date
            claim_qty_by_row = _claim_qty_by_row(cb.id)

    claim_cert = (_certified_qty_by_row(bill.claim_bill_id, exclude_id=bill.id)
                  if bill.mode == "sale_certified_bill" and bill.claim_bill_id else {})
    on_statement = (held_on_claims([bill.claim_bill_id]).get(bill.claim_bill_id, {})
                    if bill.mode == "sale_certified_bill" and bill.claim_bill_id else {})

    def _serialize_with_claim_qty(rows, pre_cert_map=None, typ="item"):
        cc_map = _cc_name_map([item.cc_code for item in rows])
        result = []
        for item in rows:
            row = {
                "id":                  item.id,
                "slNo":                item.sl_no,
                "itemCode":            item.item_code,
                "itemName":            item.item_name,
                "itemDescription":     item.item_name_desc,
                "unit":                item.unit,
                "orderQty":            float(item.order_qty   or 0),
                "claimQty":            float(claim_qty_by_row.get((typ, item.sl_no), (0, None))[0]),
                "certifiedQty":        float(item.claim_qty   or 0),
                "rate":                float(item.rate         or 0),
                "amount":              float(item.amount       or 0),
                "gstPercent":          float(item.gst_percent  or 0),
                "gstAmount":           float(item.gst_amount   or 0),
                "preCertifiedAmount":  float((pre_cert_map or {}).get(item.sl_no, {}).get("amount", 0)),
                "preCertifiedQty":     float((pre_cert_map or {}).get(item.sl_no, {}).get("qty", 0)),
                "claimCertifiedQty":   float(claim_cert.get((typ, item.sl_no), 0)),
                "claimHeldQty":        float(on_statement.get((typ, item.sl_no), (0, None))[0]),
                "ccCode":              item.cc_code,
                "ccName":              cc_map.get(item.cc_code) if item.cc_code else None,
            }
            result.append(row)
        return result

    boq_items = BillingBoqItem.query.filter_by(billing_id=bill.id).order_by(BillingBoqItem.sl_no).all()
    uncertified_before = Decimal("0")

    if bill.mode == "sale_certified_bill":
        def serialize(rows, _boq=False):
            return _serialize_with_claim_qty(
                rows, pre_boq_map if _boq else pre_items_map, "boq" if _boq else "item"
            )
        items_serialized     = serialize(bill.items)
        boq_items_serialized = serialize(boq_items, _boq=True)
    elif bill.mode == "sale_claim_bill":
        uncertified_before, claimed_items, claimed_boq = _get_claimed_before(
            *order_ref, bill.billing_date, bill.id
        )

        def _serialize_with_cert(rows, p_map, claimed):
            cc_map = _cc_name_map([item.cc_code for item in rows])
            return [
                {
                    "id":              item.id,
                    "slNo":            item.sl_no,
                    "itemCode":        item.item_code,
                    "itemName":        item.item_name,
                    "itemDescription": item.item_name_desc,
                    "unit":            item.unit,
                    "orderQty":        float(item.order_qty  or 0),
                    "claimQty":        float(item.claim_qty  or 0),
                    "rate":            float(item.rate        or 0),
                    "amount":          float(item.amount      or 0),
                    "gstPercent":      float(item.gst_percent or 0),
                    "gstAmount":       float(item.gst_amount  or 0),
                    "certifiedQty":    float(p_map.get(item.sl_no, {}).get("qty", 0)),
                    "certifiedAmount": float(p_map.get(item.sl_no, {}).get("amount", 0)),
                    "prevClaimedQty":  float(claimed.get(item.sl_no, 0)),
                    "ccCode":          item.cc_code,
                    "ccName":          cc_map.get(item.cc_code) if item.cc_code else None,
                }
                for item in rows
            ]
        items_serialized     = _serialize_with_cert(bill.items, pre_items_map, claimed_items)
        boq_items_serialized = _serialize_with_cert(boq_items, pre_boq_map, claimed_boq)
    elif bill.claim_bill_id:
        items_serialized     = _serialize_with_claim_qty(bill.items)
        boq_items_serialized = _serialize_with_claim_qty(boq_items, typ="boq")
    else:
        items_serialized     = _serialize_rows(bill.items)
        boq_items_serialized = _serialize_rows(boq_items)
    _tag_amendment_rows(bill.og_sale_order_id, items_serialized, boq_items_serialized)

    # held work: a claim made from an uncertified statement, and the certified bills of that claim
    claim_id = bill.id if mode == "sale_claim_bill" else bill.claim_bill_id
    from_holds = from_holds_payload(claim_id) if claim_id else []
    # certified straight from the holds, without a new claim (before 31-12-2026)
    from_statements = []
    if mode == "sale_certified_bill":
        from_statements = [
            {"id": u.id, "uaNo": u.ua_no}
            for u in UncertainAllocationMaster.query.join(
                UncertifiedHoldRelease, UncertifiedHoldRelease.ua_id == UncertainAllocationMaster.id
            ).filter(UncertifiedHoldRelease.bill_id == bill.id).distinct().all()
        ]

    return {
        "fromHolds":            from_holds,
        "fromUncertifiedStatements": from_statements,
        "id":                   bill.id,
        "erpNo":                bill.erp_no,
        "billingNo":            bill.billing_no,
        "billingUuid":          bill.billing_uuid,
        "billingDate":          _fmt_date(bill.billing_date),
        "mode":                 bill.mode,
        "claimBillId":          bill.claim_bill_id,
        "claimErpNo":           claim_bill_erp_no,
        "claimBillingNo":       claim_billing_no,
        "claimBillingDate":     _fmt_date(claim_date),
        "ogSaleOrderNo":        bill.og_sale_order_erp_no,
        "ogSaleOrderId":        bill.og_sale_order_id,
        "projectCode":          bill.project_code,
        "note":                 bill.note,
        "jobLocation":          bill.job_location,
        "attachment":           bill.attachment,
        # basic: previous + this bill = cumulative.  totalClaim: this bill with its GST
        "preCertifiedAmount":   float(pre_certified_amount),
        "thisBillClaim":        float(this_basic),
        "cumulativeAmount":     float(pre_certified_amount + this_basic),
        "gstAmount":            float(this_gst),
        "totalClaim":           float(this_basic + this_gst),
        "uncertifiedClaimsBefore": float(uncertified_before),
        "workflowStatus":       bill.workflow_status,
        "currentLevel":         bill.current_level,
        "locked":               bill.locked,
        "orderTotalAmount":     order_fin["totalAmount"] if order_fin else 0,
        "orderBasicAmount":     order_fin["basicAmount"] if order_fin else 0,
        "orderGstAmount":       order_fin["gstAmount"]   if order_fin else 0,
        "orderTitle":           order_fin["orderTitle"]  if order_fin else None,
        "orderNo":              order_fin["orderNo"]     if order_fin else None,
        "billedAmount":         float(billed),
        "jobBalance":           job_balance,
        "createdBy":            bill.creator.username   if bill.creator   else None,
        "createdAt":            _fmt_date(bill.created_at),
        "submittedBy":          bill.submitter.username if bill.submitter else None,
        "submittedAt":          _fmt_date(bill.submitted_at),
        "approvedBy":           bill.approver.username  if bill.approver  else None,
        "finalApprovedAt":      _fmt_date(bill.final_approved_at),
        "rejectedBy":           bill.rejector.username  if bill.rejector  else None,
        "rejectedAt":           _fmt_date(bill.rejected_at),
        "items":                items_serialized,
        "boqItems":             boq_items_serialized,
        "billsUnderOgSo":       bills,
    }


# ══════════════════════════════════════════════════════════════════
# 0. CERT BILLS FOR CLAIM BILL
# ══════════════════════════════════════════════════════════════════

def get_cert_bills_for_claim_bill(data):
    try:
        claim_bill_id = data.get("claimBillId")
        if not claim_bill_id:
            return res("claimBillId required", [], 400)

        bills = (
            BillingMaster.query
            .filter(
                BillingMaster.claim_bill_id  == int(claim_bill_id),
                BillingMaster.mode           == "sale_certified_bill",
                BillingMaster.workflow_status == "Approved",
            )
            .order_by(BillingMaster.id.asc())
            .all()
        )

        result = [
            {
                "id":             b.id,
                "erpNo":       b.erp_no,
                "billingDate":    _fmt_date(b.billing_date),
                "thisBillClaim":  float(b.this_bill_claim or 0),
                "workflowStatus": b.workflow_status,
            }
            for b in bills
        ]
        return res("Cert bills found", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1. ORDER LOOKUP
# ══════════════════════════════════════════════════════════════════

def get_order_lookup(data):
    try:
        project_code = (data.get("projectCode") or "").strip()
        mode         = (data.get("mode")        or "").strip()

        if not project_code:
            return res("projectCode required", [], 400)
        if mode not in VALID_MODES:
            return res(f"mode must be one of {VALID_MODES}", [], 400)

        # where the bill being entered stands: its date, and its id once saved
        bill_date = parse_entry_date(data.get("billingDate"), "Bill Date")
        bill_id   = int(data.get("excludeBillId") or 0) or None

        # ── certified bill: pre-populate from approved claim bill ──
        if mode == "sale_certified_bill":
            claim_bill_id = data.get("claimBillId")
            if not claim_bill_id:
                return res("claimBillId required for certified bill lookup", [], 400)

            claim_bill = BillingMaster.query.filter_by(id=int(claim_bill_id)).first()
            if not claim_bill:
                return res("Claim bill not found", [], 404)
            if claim_bill.mode != "sale_claim_bill":
                return res("Referenced bill is not a sale claim bill", [], 400)
            if claim_bill.workflow_status != "Approved":
                return res("Claim bill must be Approved before certifying", [], 400)
            if claim_bill.project_code != project_code:
                return res("Claim bill does not belong to this project", [], 403)

            claim_boq = BillingBoqItem.query.filter_by(billing_id=claim_bill.id).order_by(BillingBoqItem.sl_no).all()

            # Previous = approved certified bills of the SAME ORDER (not just this claim bill)
            pre_cert_items_map, pre_cert_boq_map = _get_certified_by_item(
                claim_bill.og_sale_order_erp_no, project_code, mode, bill_date, bill_id
            )

            # already certified on THIS claim (any non-rejected certified bill)
            claim_cert = _certified_qty_by_row(claim_bill.id, exclude_id=bill_id)
            on_statement = held_on_claims([claim_bill.id]).get(claim_bill.id, {})
            all_claim_rows = list(claim_bill.items) + list(claim_boq)
            cc_map = _cc_name_map([bi.cc_code for bi in all_claim_rows])
            claim_items = [
                {
                    "slNo":                bi.sl_no,
                    "itemCode":            bi.item_code,
                    "itemName":            bi.item_name,
                    "itemDescription":     bi.item_name_desc,
                    "unit":                bi.unit,
                    "orderQty":            float(bi.order_qty  or 0),
                    "claimQty":            float(bi.claim_qty  or 0),
                    "rate":                float(bi.rate        or 0),
                    "gstPercent":          float(bi.gst_percent or 0),
                    "preCertifiedAmount":  float(pre_cert_items_map.get(bi.sl_no, {}).get("amount", 0)),
                    "preCertifiedQty":     float(pre_cert_items_map.get(bi.sl_no, {}).get("qty", 0)),
                    "claimCertifiedQty":   float(claim_cert.get(("item", bi.sl_no), 0)),
                    "claimHeldQty":        float(on_statement.get(("item", bi.sl_no), (0, None))[0]),
                    "ccCode":              bi.cc_code,
                    "ccName":              cc_map.get(bi.cc_code) if bi.cc_code else None,
                }
                for bi in claim_bill.items
            ]
            claim_boq_items = [
                {
                    "slNo":                bi.sl_no,
                    "itemCode":            bi.item_code,
                    "itemName":            bi.item_name,
                    "itemDescription":     bi.item_name_desc,
                    "unit":                bi.unit,
                    "orderQty":            float(bi.order_qty  or 0),
                    "claimQty":            float(bi.claim_qty  or 0),
                    "rate":                float(bi.rate        or 0),
                    "gstPercent":          float(bi.gst_percent or 0),
                    "preCertifiedAmount":  float(pre_cert_boq_map.get(bi.sl_no, {}).get("amount", 0)),
                    "preCertifiedQty":     float(pre_cert_boq_map.get(bi.sl_no, {}).get("qty", 0)),
                    "claimCertifiedQty":   float(claim_cert.get(("boq", bi.sl_no), 0)),
                    "claimHeldQty":        float(on_statement.get(("boq", bi.sl_no), (0, None))[0]),
                    "ccCode":              bi.cc_code,
                    "ccName":              cc_map.get(bi.cc_code) if bi.cc_code else None,
                }
                for bi in claim_boq
            ]
            _tag_amendment_rows(claim_bill.og_sale_order_id, claim_items, claim_boq_items)

            pre_certified = _get_pre_certified(
                claim_bill.og_sale_order_erp_no, project_code, mode, bill_date, bill_id
            )
            order_fin = _get_order_financials(
                claim_bill.og_sale_order_erp_no, project_code
            )

            return res("Claim bill found", {
                "claimBillId":        claim_bill.id,
                "claimErpNo":      claim_bill.erp_no,
                "claimBillingDate":   _fmt_date(claim_bill.billing_date),
                "ogSaleOrderId":      claim_bill.og_sale_order_id,
                "ogSaleOrderNo":      claim_bill.og_sale_order_erp_no,
                "orderTitle":         order_fin["orderTitle"]  if order_fin else None,
                "basicAmount":        order_fin["basicAmount"] if order_fin else 0,
                "gstAmount":          order_fin["gstAmount"]   if order_fin else 0,
                "totalAmount":        order_fin["totalAmount"] if order_fin else 0,
                "preCertifiedAmount": float(pre_certified),
                "items":              claim_items,
                "boqItems":           claim_boq_items,
            }, 200)

        # ── claim bill: lookup by og sale order number ─────────────
        og_sale_order_no = (data.get("ogSaleOrderNo") or "").strip()
        if not og_sale_order_no:
            return res("ogSaleOrderNo required", [], 400)

        og_so = OgSaleOrderMaster.query.filter_by(
            erp_no=og_sale_order_no,
            project_code=project_code,
        ).first()
        if not og_so:
            return res("OG Sale Order not found in this project", [], 404)

        cert_items_map, cert_boq_map = _get_certified_by_item(
            og_sale_order_no, project_code, mode, bill_date, bill_id
        )
        uncertified_before, claimed_items, claimed_boq = _get_claimed_before(
            og_sale_order_no, project_code, bill_date, bill_id
        )

        og_items = [
            {
                "ogSaleOrderItemId": og_item.id,
                "slNo":              og_item.sl_no,
                "itemCode":          og_item.item_code,
                "itemName":          og_item.item_name,
                "itemDescription":   og_item.item_description,
                "unit":              og_item.unit,
                "orderQty":          float(og_item.order_qty  or 0),
                "rate":              float(og_item.rate        or 0),
                "gstPercent":        float(og_item.gst_percent or 0),
                "certifiedAmount":   float(cert_items_map.get(og_item.sl_no, {}).get("amount", 0)),
                "certifiedQty":      float(cert_items_map.get(og_item.sl_no, {}).get("qty", 0)),
                "prevClaimedQty":    float(claimed_items.get(og_item.sl_no, 0)),
            }
            for og_item in og_so.items
        ]
        og_boq_items = [
            {
                "ogSaleOrderItemId": og_item.id,
                "slNo":              og_item.sl_no,
                "itemCode":          og_item.item_code,
                "itemName":          og_item.item_name,
                "itemDescription":   og_item.item_description,
                "unit":              og_item.unit,
                "orderQty":          float(og_item.order_qty  or 0),
                "rate":              float(og_item.rate        or 0),
                "gstPercent":        float(og_item.gst_percent or 0),
                "certifiedAmount":   float(cert_boq_map.get(og_item.sl_no, {}).get("amount", 0)),
                "certifiedQty":      float(cert_boq_map.get(og_item.sl_no, {}).get("qty", 0)),
                "prevClaimedQty":    float(claimed_boq.get(og_item.sl_no, 0)),
            }
            for og_item in og_so.boq_items
        ]

        _tag_amendment_rows(og_so.id, og_items, og_boq_items)
        pre_certified = _get_pre_certified(og_sale_order_no, project_code, mode, bill_date, bill_id)

        return res("OG Sale Order found", {
            "ogSaleOrderId":      og_so.id,
            "ogSaleOrderNo":      og_so.erp_no,
            "ogSaleOrderDate":    _fmt_date(og_so.og_sale_order_date),
            "orderTitle":         og_so.order_title,
            "orderValidity":      _fmt_date(og_so.order_validity),
            "basicAmount":        float(og_so.basic_amount or 0),
            "gstAmount":          float(og_so.gst_amount   or 0),
            "totalAmount":        float(og_so.total_amount  or 0),
            "preCertifiedAmount": float(pre_certified),
            "uncertifiedClaimsBefore": float(uncertified_before),
            "openHolds":          open_holds(og_so.id),
            "items":              og_items,
            "boqItems":           og_boq_items,
        }, 200)

    except ValueError as e:
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. CREATE
# ══════════════════════════════════════════════════════════════════

def create_billing(req, user_id):
    try:
        project_code = req.form.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        mode = (req.form.get("mode") or "").strip()
        if mode not in VALID_MODES:
            return res(f"mode must be one of {VALID_MODES}", [], 400)

        _mod    = _module_for(mode)
        allowed = is_creator(project_code, _mod, user_id)
        if not allowed:
            return res("You are not a billing creator for this module", [], 403)

        items_raw = json.loads(req.form.get("items",    "[]"))
        boq_raw   = json.loads(req.form.get("boqItems", "[]"))
        if not items_raw and not boq_raw:
            return res("At least one BOQ item required", [], 400)
        bill_date = _bill_date(req.form.get("billingDate"))

        # ── CERTIFIED BILL ────────────────────────────────────────
        if mode == "sale_certified_bill":
            raw_claim_id = req.form.get("claimBillId")
            if not raw_claim_id:
                return res("claimBillId required for certified bill", [], 400)

            erp_no = generate_billing_no(mode)          # the number first, then the claim: see utils/row_lock.py
            claim_bill, err = _claim_to_certify(raw_claim_id, project_code)
            if err:
                return err

            check_certified_within_claim(claim_bill.id, _rows_qty(items_raw, boq_raw))

            # erp_no is auto-generated; billing_no copied from claim bill for display
            _assert_erp_no_unique(erp_no)
            billing_uuid  = str(_uuid.uuid4())
            pre_certified = _get_pre_certified(
                claim_bill.og_sale_order_erp_no, project_code, mode, bill_date
            )
            attachment_url = _upload_billing_attachment(
                req.files.get("attachment"), erp_no
            )

            bill = BillingMaster(
                erp_no           = erp_no,
                billing_no       = claim_bill.billing_no,
                billing_uuid         = billing_uuid,
                billing_date         = bill_date,
                mode                 = mode,
                claim_bill_id        = claim_bill.id,
                og_sale_order_erp_no = claim_bill.og_sale_order_erp_no,
                og_sale_order_id     = claim_bill.og_sale_order_id,
                project_code         = project_code,
                note                 = req.form.get("note") or claim_bill.note,
                job_location         = req.form.get("jobLocation") or claim_bill.job_location,
                pre_certified_amount = pre_certified,
                attachment           = attachment_url,
                workflow_status      = "Draft",
                current_level        = 0,
                locked               = False,
                created_by           = user_id,
            )
            db.session.add(bill)
            db.session.flush()

            claim_boq_items = BillingBoqItem.query.filter_by(billing_id=claim_bill.id).all()
            built_items, basic_items, gst_items = _build_rows(
                items_raw, bill.id, BillingItem,
                _items_to_lookup(claim_bill.items, desc_attr="item_name_desc"),
            )
            built_boq, basic_boq, gst_boq = _build_rows(
                boq_raw, bill.id, BillingBoqItem,
                _items_to_lookup(claim_boq_items, desc_attr="item_name_desc"),
            )
            for obj in built_items + built_boq:
                db.session.add(obj)

            total_basic = basic_items + basic_boq
            total_gst   = gst_items   + gst_boq
            bill.this_bill_claim = total_basic
            bill.gst_amount      = total_gst
            bill.total_claim     = pre_certified + total_basic

            db.session.commit()
            return res("Certified bill created", {
                "id":           bill.id,
                "erpNo":        bill.erp_no,
                "billingNo":    bill.billing_no,
                "billingUuid":  bill.billing_uuid,
                "mode":         bill.mode,
                "claimBillId":  claim_bill.id,
            }, 201)

        # ── CLAIM BILL ────────────────────────────────────────────
        og_sale_order_no = (req.form.get("ogSaleOrderNo") or "").strip()
        if not og_sale_order_no:
            return res("ogSaleOrderNo required", [], 400)

        og_so = OgSaleOrderMaster.query.filter_by(
            erp_no=og_sale_order_no,
            project_code=project_code,
        ).first()
        if not og_so:
            return res("OG Sale Order not found in this project", [], 404)
        if og_so.workflow_status != "Approved":
            return res(f"Sale Order {og_so.erp_no} is {og_so.workflow_status} — only Approved orders can be billed",
                       [], 400)

        # system-generate the erp_no for claim bill; accept manual billing_no from form
        erp_no         = generate_billing_no(mode)
        _assert_erp_no_unique(erp_no)
        billing_no_val = (req.form.get("billingNo") or "").strip()
        if not billing_no_val:
            return res("billingNo required", [], 400)
        billing_uuid   = str(_uuid.uuid4())
        pre_certified  = _get_pre_certified(og_sale_order_no, project_code, mode, bill_date)
        attachment_url = _upload_billing_attachment(
            req.files.get("attachment"), billing_no_val
        )

        bill = BillingMaster(
            erp_no               = erp_no,
            billing_no           = billing_no_val,
            billing_uuid         = billing_uuid,
            billing_date         = bill_date,
            mode                 = mode,
            og_sale_order_erp_no = og_sale_order_no,
            og_sale_order_id     = og_so.id,
            project_code         = project_code,
            note                 = req.form.get("note"),
            job_location         = req.form.get("jobLocation"),
            pre_certified_amount = pre_certified,
            attachment           = attachment_url,
            workflow_status      = "Draft",
            current_level        = 0,
            locked               = False,
            created_by           = user_id,
        )
        db.session.add(bill)
        db.session.flush()

        built_items, basic_items, gst_items = _build_rows(
            items_raw, bill.id, BillingItem,
            _items_to_lookup(og_so.items),
        )
        built_boq, basic_boq, gst_boq = _build_rows(
            boq_raw, bill.id, BillingBoqItem,
            _items_to_lookup(og_so.boq_items),
        )
        for obj in built_items + built_boq:
            db.session.add(obj)

        total_basic = basic_items + basic_boq
        total_gst   = gst_items   + gst_boq
        bill.this_bill_claim = total_basic
        bill.gst_amount      = total_gst
        bill.total_claim     = pre_certified + total_basic

        db.session.commit()
        return res("Billing record created", {
            "id":          bill.id,
            "erpNo":       bill.erp_no,
            "billingNo":   bill.billing_no,
            "billingUuid": bill.billing_uuid,
            "mode":        bill.mode,
        }, 201)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 409)
    except IntegrityError:
        db.session.rollback()
        return res("Billing No already exists — please use a different number", [], 409)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. LIST
# ══════════════════════════════════════════════════════════════════

def get_billing_list(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = BillingMaster.query.filter(
            BillingMaster.project_code == project_code
        )

        if data.get("mode"):
            query = query.filter(BillingMaster.mode == data.get("mode"))
        if data.get("ogSaleOrderNo"):
            query = query.filter(
                BillingMaster.og_sale_order_erp_no.ilike(f"%{data.get('ogSaleOrderNo')}%")
            )
        if data.get("workflowStatus"):
            query = query.filter(BillingMaster.workflow_status == data.get("workflowStatus"))
        if data.get("search"):
            term = f"%{data.get('search')}%"
            query = query.filter(
                db.or_(
                    BillingMaster.erp_no.ilike(term),
                    BillingMaster.og_sale_order_erp_no.ilike(term),
                    BillingMaster.note.ilike(term),
                )
            )

        from sqlalchemy.orm import joinedload
        rows = query.options(joinedload(BillingMaster.creator)).order_by(BillingMaster.id.desc()).all()

        # Picking a claim for a NEW / edited certified bill: hide claims that
        # are fully certified (approved + in-progress bills cover every row).
        # keepClaimBillId keeps the claim of the bill being edited.
        for_cert = str(data.get("forCertification") or "").lower() in ("1", "true", "yes")
        keep_id = int(data.get("keepClaimBillId") or 0) or None
        exclude_bill = int(data.get("excludeCertifiedBillId") or 0) or None
        cert_status = {}
        if for_cert:
            statuses = claim_certification_status_bulk([r.id for r in rows], exclude_id=exclude_bill)
            kept = []
            for row in rows:
                st = statuses.get(row.id) or {}
                if st.get("fullyCertified") and row.id != keep_id:
                    continue
                cert_status[row.id] = st
                kept.append(row)
            rows = kept

        figures, orders = _order_figures(project_code)
        certified_before = certified_before_by_bill(project_code)
        result = []
        for row in rows:
            billed, bills = figures.get((row.og_sale_order_erp_no, row.mode), (Decimal("0"), []))
            order_fin = orders.get(row.og_sale_order_erp_no)

            order_basic = Decimal(str(order_fin["basicAmount"])) if order_fin else Decimal('0')
            job_balance = float(order_basic - billed)
            before      = certified_before.get(row.id, Decimal("0"))
            basic, gst  = Decimal(str(row.this_bill_claim or 0)), Decimal(str(row.gst_amount or 0))

            result.append({
                "id":                  row.id,
                "erpNo":               row.erp_no,
                "billingNo":           row.billing_no,
                "billingDate":         _fmt_date(row.billing_date),
                "mode":                row.mode,
                "ogSaleOrderNo":       row.og_sale_order_erp_no,
                "note":                row.note,
                "jobLocation":         row.job_location,
                "preCertifiedAmount":  float(before),
                "thisBillClaim":       float(basic),
                "cumulativeAmount":    float(before + basic),
                "gstAmount":           float(gst),
                "totalClaim":          float(basic + gst),
                "orderTotalAmount":    order_fin["totalAmount"] if order_fin else 0,
                "orderBasicAmount":    order_fin["basicAmount"] if order_fin else 0,
                "billedAmount":        float(billed),
                "jobBalance":          job_balance,
                "workflowStatus":      row.workflow_status,
                "createdBy":           row.creator.username if row.creator else None,
                "createdAt":           _fmt_date(row.created_at),
                "createdTs":           created_ts(row.created_at),
                "billsUnderOgSo":      bills,
                **({"certification": cert_status[row.id]} if row.id in cert_status else {}),
            })

        return res("Billing list fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3b. MONTH-WISE DASHBOARD (Sale Claim Bill page)
# ══════════════════════════════════════════════════════════════════

def _can_view_claims(project_code, user):
    """Same right as the Sale Claim Bill page: view, edit or approver in this project."""
    user = user or {}
    if user.get("role") in ("admin", "super_admin"):
        return True
    from app.models.project import Project
    from app.modules.setting.permission_service import get_user_permissions
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return False
    perms = get_user_permissions(project.id, user.get("id")) or {}
    return any(perms.get(f"sale_claim_bill.{a}") for a in ("VIEW", "EDIT", "APPROVER"))


def get_monthly_summary(data, user):
    """
    One row per month, first bill → this month (a month with no bill is kept,
    so its running total carries forward). Amounts before GST.
      saleClaim    Approved claim bills dated in the month. The page calls this
                   "Work Done" (user's wording); the P&L's "Work Done" is certified.
                   Held work claimed again (`again`) was work done of its first claim.
      certified    Approved certified bills dated in the month
      uncertified  saleClaim − certified. Minus in a month that certifies more
                   than it claims (an older claim got certified).
    Draft / pending / reback bills are only reported under `waiting`;
    rejected and cancelled ones nowhere.
    """
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)
        if not _can_view_claims(project_code, user):
            return res(f"You do not have Sale Claim Bill access in project {project_code}", [], 403)

        keys = {"sale_claim_bill": "saleClaim", "sale_certified_bill": "certified"}
        rows = (
            db.session.query(
                BillingMaster.id, BillingMaster.mode, BillingMaster.billing_no,
                BillingMaster.erp_no, BillingMaster.billing_date,
                BillingMaster.og_sale_order_erp_no, BillingMaster.this_bill_claim,
                BillingMaster.workflow_status,
            )
            .filter(
                BillingMaster.project_code == project_code,
                BillingMaster.mode.in_(list(keys)),
                BillingMaster.workflow_status.notin_(_INACTIVE_BILL),
            )
            .order_by(BillingMaster.billing_date, BillingMaster.id)
            .all()
        )

        zero = Decimal("0")
        reclaimed = reclaimed_by_bill(project_code)
        months = {}                                       # (year, month) → figures
        waiting = {k: {"count": 0, "amount": zero} for k in keys.values()}
        for r in rows:
            key, amount = keys[r.mode], Decimal(str(r.this_bill_claim or 0))
            again = reclaimed.get(r.id, zero)
            if r.workflow_status != "Approved":
                waiting[key]["count"] += 1
                waiting[key]["amount"] += amount - again
                continue
            m = months.setdefault((r.billing_date.year, r.billing_date.month),
                                  {"saleClaim": zero, "certified": zero, "bills": []})
            m[key] += amount - again
            m["bills"].append({
                "id": r.id, "type": key, "billNo": r.billing_no, "erpNo": r.erp_no,
                "date": _fmt_date(r.billing_date), "orderNo": r.og_sale_order_erp_no,
                "amount": float(amount), "again": float(again),
            })

        order = sorted(months)
        if order:
            now = datetime.now()
            first = order[0][0] * 12 + order[0][1] - 1
            last = max(order[-1][0] * 12 + order[-1][1] - 1, now.year * 12 + now.month - 1)
            if last - first < 240:         # a mistyped year must not make thousands of empty rows
                order = [(n // 12, n % 12 + 1) for n in range(first, last + 1)]

        out, claim, cert = [], zero, zero
        for ym in order:
            m = months.get(ym) or {"saleClaim": zero, "certified": zero, "bills": []}
            claim += m["saleClaim"]
            cert += m["certified"]
            out.append({
                "month": f"{ym[0]:04d}-{ym[1]:02d}",
                "certified": float(m["certified"]),
                "saleClaim": float(m["saleClaim"]),
                "uncertified": float(m["saleClaim"] - m["certified"]),
                "cumCertified": float(cert),
                "cumSaleClaim": float(claim),
                "cumUncertified": float(claim - cert),
                "bills": m["bills"],
            })

        return res("Month-wise sale claim fetched", {
            "projectCode": project_code,
            "months": out,
            "totals": {"certified": float(cert), "saleClaim": float(claim),
                       "uncertified": float(claim - cert)},
            "waiting": {k: {"count": w["count"], "amount": float(w["amount"])}
                        for k, w in waiting.items()},
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_billing_details(bill_id):
    try:
        bill = BillingMaster.query.get(bill_id)
        if not bill:
            return res("Billing record not found", [], 404)
        return res("Billing details fetched", _build_detail_payload(bill), 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_billing(bill_id, req, user_id):
    try:
        bill = locked(BillingMaster, bill_id)
        if not bill:
            return res("Billing record not found", [], 404)

        if bill.locked:
            return res("Billing record is locked and cannot be edited", [], 400)
        if bill.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback records can be edited", [], 400)

        _mod   = _module_for(bill.mode)
        allowed = is_creator(bill.project_code, _mod, user_id)
        if not allowed:
            return res("You are not a billing creator for this module", [], 403)

        items_raw = json.loads(req.form.get("items",    "[]"))
        boq_raw   = json.loads(req.form.get("boqItems", "[]"))
        if not items_raw and not boq_raw:
            return res("At least one BOQ item required", [], 400)

        if req.form.get("billingDate"):
            bill.billing_date = _bill_date(req.form.get("billingDate"))
        if req.form.get("note") is not None:
            bill.note = req.form.get("note")
        if req.form.get("jobLocation") is not None:
            bill.job_location = req.form.get("jobLocation")
        if req.form.get("billingNo") and bill.mode == "sale_claim_bill":
            bill.billing_no = req.form.get("billingNo").strip()

        if bill.mode == "sale_certified_bill":
            claim_id = req.form.get("claimBillId") or bill.claim_bill_id
            if claim_id:
                # same rules as a new bill, also when another claim is picked
                claim, err = _claim_to_certify(claim_id, bill.project_code)
                if err:
                    db.session.rollback()
                    return err
                if claim.id != bill.claim_bill_id:
                    bill.claim_bill_id        = claim.id
                    bill.billing_no           = claim.billing_no
                    bill.og_sale_order_erp_no = claim.og_sale_order_erp_no
                    bill.og_sale_order_id     = claim.og_sale_order_id
                check_certified_within_claim(claim.id, _rows_qty(items_raw, boq_raw), exclude_id=bill.id)
        elif bill.mode == "sale_claim_bill":
            qty_by_row = _rows_qty(items_raw, boq_raw)
            check_claim_not_below_certified(bill.id, qty_by_row)
            follow_bill_qty(bill, qty_by_row)

        new_file = req.files.get("attachment")
        if new_file and new_file.filename:
            bill.attachment = _upload_billing_attachment(new_file, bill.billing_no or bill.erp_no)
        elif req.form.get("clearAttachment") == "true":
            delete_file_from_storage(bill.attachment)
            bill.attachment = None

        BillingItem.query.filter_by(billing_id=bill.id).delete()
        BillingBoqItem.query.filter_by(billing_id=bill.id).delete()
        db.session.flush()

        if bill.mode == "sale_claim_bill":
            og_so = OgSaleOrderMaster.query.filter_by(
                erp_no=bill.og_sale_order_erp_no,
                project_code=bill.project_code,
            ).first()
            items_lookup = _items_to_lookup(og_so.items)    if og_so else {}
            boq_lookup   = _items_to_lookup(og_so.boq_items) if og_so else {}
        else:
            cb = BillingMaster.query.get(bill.claim_bill_id) if bill.claim_bill_id else None
            cb_boq = BillingBoqItem.query.filter_by(billing_id=cb.id).all() if cb else []
            items_lookup = _items_to_lookup(cb.items, desc_attr="item_name_desc") if cb else {}
            boq_lookup   = _items_to_lookup(cb_boq,   desc_attr="item_name_desc")
        built_items, basic_items, gst_items = _build_rows(items_raw, bill.id, BillingItem,    items_lookup)
        built_boq,   basic_boq,   gst_boq   = _build_rows(boq_raw,   bill.id, BillingBoqItem, boq_lookup)
        for obj in built_items + built_boq:
            db.session.add(obj)

        pre_certified = _get_pre_certified(
            bill.og_sale_order_erp_no, bill.project_code, bill.mode, bill.billing_date, bill.id
        )

        total_basic = basic_items + basic_boq
        total_gst   = gst_items   + gst_boq

        bill.this_bill_claim      = total_basic
        bill.gst_amount           = total_gst
        bill.pre_certified_amount = pre_certified
        bill.total_claim          = pre_certified + total_basic

        if bill.workflow_status == "Reback":
            bill.correction_sent_at = None

        bill.updated_by = user_id
        bill.updated_at = datetime.utcnow()

        db.session.commit()

        return res("Billing record updated", {
            "id":          bill.id,
            "erpNo":       bill.erp_no,
            "billingNo":   bill.billing_no,
            "claimBillId": bill.claim_bill_id,
            "fromHolds":   from_holds_payload(bill.id) if bill.mode == "sale_claim_bill" else [],
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 409)
    except IntegrityError:
        db.session.rollback()
        return res("Billing No already exists — please use a different number", [], 409)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_billing(bill_id, submitted_by):
    try:
        bill = locked(BillingMaster, bill_id)
        if not bill:
            return res("Billing record not found", [], 404)
        if bill.workflow_status not in ("Draft", "Reback"):
            return res("Billing record already submitted", [], 400)

        rows = [*bill.items, *BillingBoqItem.query.filter_by(billing_id=bill.id)]
        if not rows:
            return res("Billing record has no items", [], 400)
        if not any(r.amount for r in rows):         # lines may be negative, so the total says nothing
            return res("Enter the quantity on at least one line before submitting — this bill's amount is zero", [], 400)
        if bill.mode == "sale_certified_bill" and bill.claim_bill_id:
            # the claim may have been sent back or certified elsewhere since the draft was saved
            _, err = _claim_to_certify(bill.claim_bill_id, bill.project_code)
            if err:
                db.session.rollback()
                return err
            check_certified_within_claim(
                bill.claim_bill_id, {k: q for k, (q, _) in _claim_qty_by_row(bill.id).items()}, exclude_id=bill.id
            )

        if bill.workflow_status == "Reback":
            bill.current_level = 0

        _mod        = _module_for(bill.mode)
        first_level = get_first_approver(bill.project_code, _mod)

        if not first_level:
            bill.workflow_status   = "Approved"
            bill.locked            = True
            bill.approved_by       = submitted_by
            bill.submitted_at      = datetime.utcnow()
            bill.final_approved_at = datetime.utcnow()

            from app.modules.finance.accounting import post_or_error
            err = post_or_error(bill.mode, bill.id, submitted_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)
        else:
            bill.workflow_status = f"Pending_L{first_level.level_no}"
            bill.current_level   = first_level.level_no
            bill.locked          = True
            bill.submitted_at    = datetime.utcnow()

        create_history(
            project_code=bill.project_code,
            module_code=_mod,
            record_id=bill.id,
            level_no=bill.current_level,
            action="SUBMIT",
            action_by=submitted_by,
        )

        bill.submitted_by = submitted_by
        bill.updated_by   = submitted_by
        bill.updated_at   = datetime.utcnow()

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="billing",
                    doc_no=bill.erp_no,
                    uuid=str(bill.billing_uuid),
                    project_code=bill.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=bill.id,
                )
        except Exception:
            pass

        return res("Billing record submitted", {
            "id":             bill.id,
            "erpNo":       bill.erp_no,
            "workflowStatus": bill.workflow_status,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 409)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_billing(bill_id, approved_by, comments=None):
    try:
        bill = locked(BillingMaster, bill_id)
        if not bill:
            return res("Billing record not found", [], 404)
        if not bill.workflow_status.startswith("Pending"):
            return res("Billing record is not pending approval", [], 400)

        _mod    = _module_for(bill.mode)
        allowed = is_current_approver(bill.project_code, _mod, bill.current_level, approved_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        gap = get_gap_level(bill.project_code, _mod, bill.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(bill.project_code, _mod, bill.current_level)

        if next_level:
            create_history(
                project_code=bill.project_code, module_code=_mod,
                record_id=bill.id, level_no=bill.current_level,
                action="APPROVE", action_by=approved_by, comments=comments,
            )
            bill.current_level   = next_level.level_no
            bill.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code=bill.project_code, module_code=_mod,
                record_id=bill.id, level_no=bill.current_level,
                action="FINAL_APPROVE", action_by=approved_by, comments=comments,
            )
            bill.workflow_status   = "Approved"
            bill.locked            = True
            bill.approved_by       = approved_by
            bill.final_approved_at = datetime.utcnow()

            from app.modules.finance.accounting import post_or_error
            err = post_or_error(bill.mode, bill.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        bill.updated_by = approved_by
        bill.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="billing",
                    doc_no=bill.erp_no,
                    uuid=str(bill.billing_uuid),
                    project_code=bill.project_code,
                    approver_name=approver_name,
                    prev_level=bill.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=bill.id,
                )
            else:
                creator_user = User.query.get(bill.created_by)
                wa.on_final_approve(
                    module_code="billing",
                    doc_no=bill.erp_no,
                    uuid=str(bill.billing_uuid),
                    project_code=bill.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=bill.id,
                )
        except Exception:
            pass

        return res("Billing record approved", {
            "id":             bill.id,
            "workflowStatus": bill.workflow_status,
            "currentLevel":   bill.current_level,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 8. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_billing(bill_id, reback_by, comments=None):
    try:
        bill = locked(BillingMaster, bill_id)
        if not bill:
            return res("Billing record not found", [], 404)
        if not bill.workflow_status.startswith("Pending"):
            return res("Billing record is not pending", [], 400)
        if not comments:
            return res("Comments required for reback", [], 400)

        _mod    = _module_for(bill.mode)
        allowed = is_current_approver(bill.project_code, _mod, bill.current_level, reback_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        bill.workflow_status    = "Reback"
        bill.locked             = False
        bill.correction_sent_at = datetime.utcnow()
        bill.updated_by         = reback_by
        bill.updated_at         = datetime.utcnow()

        create_history(
            project_code=bill.project_code, module_code=_mod,
            record_id=bill.id, level_no=bill.current_level,
            action="REBACK", action_by=reback_by, comments=comments,
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(bill.created_by)
            wa.on_reback(
                module_code="billing",
                doc_no=bill.erp_no,
                uuid=str(bill.billing_uuid),
                project_code=bill.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=bill.id,
            )
        except Exception:
            pass

        return res("Billing record sent for correction", {
            "id":             bill.id,
            "workflowStatus": bill.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 9. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_billing(bill_id, rejected_by, comments=None):
    try:
        bill = locked(BillingMaster, bill_id)
        if not bill:
            return res("Billing record not found", [], 404)
        if not bill.workflow_status.startswith("Pending"):
            return res("Billing record is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)

        _mod    = _module_for(bill.mode)
        allowed = is_current_approver(bill.project_code, _mod, bill.current_level, rejected_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        bill.workflow_status = "Rejected"
        bill.locked          = True
        bill.rejected_at     = datetime.utcnow()
        bill.rejected_by     = rejected_by
        bill.status          = "Inactive"
        bill.updated_by      = rejected_by
        bill.updated_at      = datetime.utcnow()

        create_history(
            project_code=bill.project_code, module_code=_mod,
            record_id=bill.id, level_no=bill.current_level,
            action="REJECT", action_by=rejected_by, comments=comments,
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(bill.created_by)
            wa.on_reject(
                module_code="billing",
                doc_no=bill.erp_no,
                uuid=str(bill.billing_uuid),
                project_code=bill.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=bill.id,
            )
        except Exception:
            pass

        return res("Billing record rejected", {
            "id":             bill.id,
            "workflowStatus": bill.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 10. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_billing_history(bill_id):
    try:
        bill = BillingMaster.query.get(bill_id)
        if not bill:
            return res("Billing record not found", [], 404)

        _mod = _module_for(bill.mode)
        rows = get_history(_mod, bill.id)

        history = []
        for row in rows:
            history.append({
                "id":        row.id,
                "action":    row.action,
                "level":     row.level_no,
                "comments":  row.comments,
                "actionBy":  row.user.username if row.user else None,
                "createdAt": (
                    row.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if row.created_at else None
                ),
            })

        steps = get_approval_steps(bill.project_code, _mod, bill, rows)

        return res("History fetched", {
            "workflowStatus": bill.workflow_status,
            "currentLevel":   bill.current_level,
            "approvalSteps":  steps,
            "history":        history,
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 11. MY APPROVAL STATUS
# ══════════════════════════════════════════════════════════════════

def get_billing_my_approval_status(bill_id, user_id):
    try:
        bill = BillingMaster.query.get(bill_id)
        if not bill:
            return res("Billing record not found", [], 404)
        _mod = _module_for(bill.mode)
        data = get_my_approval_status(bill.project_code, _mod, bill, user_id)
        return res("Approval status", data, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 12. GET BY UUID  (public — no JWT)
# ══════════════════════════════════════════════════════════════════

def get_billing_by_uuid(billing_uuid):
    try:
        bill = BillingMaster.query.filter_by(billing_uuid=billing_uuid).first()
        if not bill:
            return res("Billing record not found", [], 404)
        return res("Billing details fetched", _build_detail_payload(bill), 200)
    except Exception as e:
        return res(str(e), [], 500)


def delete_billing(billing_id):
    try:
        billing = locked(BillingMaster, billing_id)
        if not billing:
            return res("Billing not found", [], 404)
        if billing.locked:
            return res("Only draft Billing can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("BillingMaster", billing_id, billing)
        if not can_delete:
            return res(msg, [], 400)
        BillingBoqItem.query.filter_by(billing_id=billing.id).delete()
        BillingItem.query.filter_by(billing_id=billing.id).delete()
        UncertifiedHoldRelease.query.filter_by(bill_id=billing.id).delete()     # its held work is on hold again
        db.session.delete(billing)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("BILLING", billing_id)
        return res("Billing deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)
