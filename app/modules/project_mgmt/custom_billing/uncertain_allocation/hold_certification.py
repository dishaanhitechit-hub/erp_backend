"""
Uncertified Statement → Certified Bill (certify held quantities).

Construction flow:
  Claim Bill → Certified Bill (part certified) → Uncertified Statement
  (explains the rest: amendment pending / non-BOQ / hold / incomplete)
  → when the client later certifies held work → Certified Bill raised
  FROM the statement → Sale Invoice → Receipt.

  GET  /project-mgmt/uncertain-allocation/<ua_id>/certifiable
       per statement line × hold field: held, already certified, available
  POST /project-mgmt/uncertain-allocation/<ua_id>/certify
       { billingDate, note, lines: [{ uaLineId, field, qty }] }
       → one DRAFT certified bill per claim bill (same claim as the original
         certified bill of each line), rows copied from that bill (item,
         unit, rate, GST %, CC) with the certified qty. It then follows the
         normal certified-bill review / submit / approve.

Accounting (on the certified bill's approval):
  Dr UWIP / Cr revenue CC              — certified revenue
  Dr SAMD/SNBQ/SUSW/SFWN / Cr UHLD     — hold released (moved, not added)
Total revenue does not change; it moves from Uncertified to Certified Sale.

Every certified qty is recorded in uncertified_hold_release, so a hold can
never be certified twice; a rejected / cancelled bill frees its qty again.
"""

import uuid as _uuid
from collections import defaultdict
from datetime import date
from decimal import Decimal

from app.extensions import db
from app.response import res
from app.models.uncertainAllocation import (
    UncertainAllocationMaster, UncertainAllocationLine, UncertifiedHoldRelease,
)
from app.models.billingMaster import BillingMaster, BillingItem, BillingBoqItem
from app.utils.date_utils import parse_date

# statement field → (label, revenue CC it was held on)
HOLD_FIELDS = [
    ("certified_hold_amendment_pending", "Certified hold – amendment pending", "SAMD"),
    ("non_boq_items_rate",               "Non-BOQ items – approval pending",   "SNBQ"),
    ("hold_work",                        "Hold – unsatisfactory work",         "SUSW"),
    ("hold_for_full_work_not_completed", "Hold – full work not completed",     "SFWN"),
]
_FIELD_KEYS = {f for f, _, _ in HOLD_FIELDS}
_INACTIVE = ("Rejected", "Cancelled", "Deleted")


def _d(v):
    return Decimal(str(v or 0))


def _table_ready():
    from app.modules.finance.accounting.posting_rules import _release_table_ready
    return _release_table_ready()


def certified_qty_map(ua_id):
    """{(ua_line_id, field): qty already certified} — bills not rejected/cancelled."""
    out = defaultdict(Decimal)
    if not _table_ready():
        return out
    rows = (db.session.query(UncertifiedHoldRelease, BillingMaster.workflow_status)
            .join(BillingMaster, BillingMaster.id == UncertifiedHoldRelease.certified_bill_id)
            .filter(UncertifiedHoldRelease.ua_id == ua_id).all())
    for r, status in rows:
        if (status or "") not in _INACTIVE:
            out[(r.ua_line_id, r.hold_field)] += _d(r.qty)
    return out


def certified_bills_for(ua_id):
    """Certified bills raised from this statement (any status)."""
    if not _table_ready():
        return []
    rows = (db.session.query(BillingMaster.id, BillingMaster.erp_no, BillingMaster.billing_date,
                             BillingMaster.workflow_status, BillingMaster.this_bill_claim)
            .join(UncertifiedHoldRelease, UncertifiedHoldRelease.certified_bill_id == BillingMaster.id)
            .filter(UncertifiedHoldRelease.ua_id == ua_id).distinct().all())
    return [{"id": r.id, "erpNo": r.erp_no, "billingDate": r.billing_date.isoformat() if r.billing_date else None,
             "workflowStatus": r.workflow_status, "amount": float(r.this_bill_claim or 0)} for r in rows]


def get_certifiable_holds(ua_id):
    try:
        ua = UncertainAllocationMaster.query.get(ua_id)
        if not ua:
            return res("Uncertified statement not found", [], 404)
        if not _table_ready():
            return res("Hold certification is not set up yet (database migration c5e1a9d3b7f2 pending)", [], 400)
        done = certified_qty_map(ua.id)
        lines = []
        for ln in ua.lines:
            rate = _d(ln.unit_rate)
            for field, label, cc in HOLD_FIELDS:
                held = _d(getattr(ln, field, 0))
                if held <= 0:
                    continue
                cert = done.get((ln.id, field), Decimal("0"))
                avail = max(held - cert, Decimal("0"))
                lines.append({
                    "uaLineId": ln.id, "field": field, "fieldLabel": label, "holdCc": cc,
                    "itemCode": ln.item_code, "itemName": ln.item_name, "unit": ln.unit,
                    "itemType": ln.item_type or "item", "unitRate": float(rate),
                    "sourceBillId": ln.billing_id, "sourceBillNo": ln.bill_erp_no,
                    "heldQty": float(held), "certifiedQty": float(cert), "availableQty": float(avail),
                    "availableAmount": float((avail * rate).quantize(Decimal("0.01"))),
                })
        return res("Certifiable holds fetched", {
            "uaId": ua.id, "uaNo": ua.ua_no, "workflowStatus": ua.workflow_status,
            "lines": lines, "certifiedBills": certified_bills_for(ua.id),
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def create_certified_from_holds(ua_id, data, user_id):
    from app.modules.project_mgmt.custom_billing.billing.service import (
        generate_billing_no, _assert_erp_no_unique, _get_pre_certified, _module_for,
        check_certified_within_claim,
    )
    from app.modules.work_flow import is_creator
    try:
        ua = UncertainAllocationMaster.query.filter_by(id=ua_id).with_for_update().first()
        if not ua:
            return res("Uncertified statement not found", [], 404)
        if ua.workflow_status != "Approved":
            return res("Only an approved uncertified statement can be certified", [], 400)
        if not _table_ready():
            return res("Hold certification is not set up yet (database migration c5e1a9d3b7f2 pending)", [], 400)
        mode = "sale_certified_bill"
        if not is_creator(ua.project_code, _module_for(mode), user_id):
            return res("You are not a certified-bill creator for this project", [], 403)

        billing_date = parse_date(data.get("billingDate"), "billingDate") or date.today()
        req = [r for r in (data.get("lines") or []) if _d(r.get("qty")) > 0]
        if not req:
            return res("Enter a certified qty on at least one hold", [], 400)

        line_map = {ln.id: ln for ln in ua.lines}
        done = certified_qty_map(ua.id)
        picked = []                       # (line, field, qty)
        for r in req:
            ln = line_map.get(int(r.get("uaLineId") or 0))
            field = r.get("field")
            if not ln or field not in _FIELD_KEYS:
                return res("Invalid statement line / hold field", [], 400)
            qty = _d(r.get("qty"))
            avail = _d(getattr(ln, field, 0)) - done.get((ln.id, field), Decimal("0"))
            if qty > avail + Decimal("0.0001"):
                return res(f"{ln.item_code}: certified qty {qty:g} is more than the available hold "
                           f"{max(avail, Decimal('0')):g}", [], 400)
            picked.append((ln, field, qty))

        # group by the claim bill behind each line's original certified bill
        groups = defaultdict(list)
        for ln, field, qty in picked:
            src = BillingMaster.query.get(ln.billing_id) if ln.billing_id else None
            claim_id = src.claim_bill_id if src and src.mode == "sale_certified_bill" else (
                src.id if src and src.mode == "sale_claim_bill" else None)
            if not claim_id:
                return res(f"{ln.item_code}: the statement line has no claim / certified bill reference", [], 400)
            groups[(claim_id, src.id)].append((ln, field, qty, src))

        created = []
        for (claim_id, src_id), rows in groups.items():
            claim = BillingMaster.query.get(claim_id)
            if not claim or claim.workflow_status != "Approved":
                return res("The claim bill behind these holds is not approved", [], 400)
            src = rows[0][3]
            # never certify more than the claim (counts every non-rejected bill)
            src_sl = {("item", i.item_code): i.sl_no for i in src.items}
            src_sl.update({("boq_item", i.item_code): i.sl_no
                           for i in BillingBoqItem.query.filter_by(billing_id=src.id).all()})
            this_rows = defaultdict(Decimal)
            for ln, field, qty, _s in rows:
                typ = ln.item_type or "item"
                sl = src_sl.get((typ, ln.item_code))
                this_rows[("boq" if typ == "boq_item" else "item", sl)] += qty
            check_certified_within_claim(claim.id, dict(this_rows))

            erp_no = generate_billing_no(mode)
            _assert_erp_no_unique(erp_no)
            pre_cert = _get_pre_certified(claim.og_sale_order_erp_no, ua.project_code, mode, billing_date)
            bill = BillingMaster(
                erp_no=erp_no, billing_no=claim.billing_no, billing_uuid=str(_uuid.uuid4()),
                billing_date=billing_date, mode=mode, claim_bill_id=claim.id,
                og_sale_order_erp_no=claim.og_sale_order_erp_no, og_sale_order_id=claim.og_sale_order_id,
                project_code=ua.project_code,
                note=(data.get("note") or f"Certified from Uncertified Statement {ua.ua_no}")[:500],
                job_location=claim.job_location, pre_certified_amount=pre_cert,
                workflow_status="Draft", current_level=0, locked=False, created_by=user_id,
            )
            db.session.add(bill)
            db.session.flush()

            # one bill row per item; rate / GST % / CC / description from the original certified row
            src_rows = {("item", i.item_code): i for i in src.items}
            src_rows.update({("boq_item", i.item_code): i
                             for i in BillingBoqItem.query.filter_by(billing_id=src.id).all()})
            per_item = defaultdict(lambda: {"qty": Decimal("0"), "ln": None})
            for ln, field, qty, _s in rows:
                k = (ln.item_type or "item", ln.item_code)
                per_item[k]["qty"] += qty
                per_item[k]["ln"] = ln
            basic = gst = Decimal("0")
            for sl, ((typ, code), v) in enumerate(per_item.items(), start=1):
                ln, qty = v["ln"], v["qty"]
                s_row = src_rows.get((typ, code))
                rate = _d(ln.unit_rate)
                gst_pct = _d(s_row.gst_percent) if s_row else Decimal("0")
                amount = (qty * rate).quantize(Decimal("0.01"))
                gst_amt = (amount * gst_pct / 100).quantize(Decimal("0.01"))
                Model = BillingBoqItem if typ == "boq_item" else BillingItem
                db.session.add(Model(
                    billing_id=bill.id, sl_no=s_row.sl_no if s_row else sl, item_code=code,
                    item_name=(s_row.item_name if s_row else ln.item_name) or code,
                    item_name_desc=s_row.item_name_desc if s_row else ln.item_name_desc,
                    unit=(s_row.unit if s_row else ln.unit) or "",
                    order_qty=_d(s_row.order_qty) if s_row else _d(ln.og_boq_qty),
                    claim_qty=qty, rate=rate, amount=amount, gst_percent=gst_pct, gst_amount=gst_amt,
                    cc_code=s_row.cc_code if s_row else None,
                ))
                basic += amount
                gst += gst_amt
            bill.this_bill_claim = basic
            bill.gst_amount = gst
            bill.total_claim = _d(pre_cert) + basic

            for ln, field, qty, _s in rows:
                db.session.add(UncertifiedHoldRelease(
                    ua_id=ua.id, ua_line_id=ln.id, certified_bill_id=bill.id,
                    item_type=ln.item_type or "item", item_code=ln.item_code,
                    hold_field=field, qty=qty, rate=_d(ln.unit_rate), created_by=user_id,
                ))
            created.append({"id": bill.id, "erpNo": bill.erp_no, "amount": float(basic)})

        db.session.commit()
        return res("Certified bill created as draft — review and submit it", {"bills": created}, 201)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)
