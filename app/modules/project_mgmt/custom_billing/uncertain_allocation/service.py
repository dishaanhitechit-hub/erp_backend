from app.utils.date_utils import created_ts
from sqlalchemy import func
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
from decimal import Decimal
import uuid as _uuid_lib

from app.models.uncertainAllocation import UncertainAllocationMaster, UncertainAllocationLine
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
from app.utils.date_utils import parse_date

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


def _approved_amounts(erp_doc_nos, project_code):
    """{(erp doc no, mode): Approved amount} — mode is sale_claim_bill or sale_certified_bill."""
    rows = (
        db.session.query(BillingMaster.erp_no, BillingMaster.mode, func.sum(BillingMaster.this_bill_claim))
        .filter(
            BillingMaster.erp_no.in_(erp_doc_nos),
            BillingMaster.project_code    == project_code,
            BillingMaster.workflow_status == "Approved",
        )
        .group_by(BillingMaster.erp_no, BillingMaster.mode)
    )
    return {(no, mode): Decimal(str(amount or 0)) for no, mode, amount in rows}


def _fetch_item_claim_amount(og_sale_order_id, item_code, item_type):
    ItemModel = BillingBoqItem if item_type == "boq_item" else BillingItem
    result = (
        db.session.query(func.coalesce(func.sum(ItemModel.amount), 0))
        .join(BillingMaster, ItemModel.billing_id == BillingMaster.id)
        .filter(
            BillingMaster.og_sale_order_id == og_sale_order_id,
            BillingMaster.mode             == "sale_claim_bill",
            BillingMaster.workflow_status  == "Approved",
            ItemModel.item_code            == item_code,
        )
        .scalar()
    )
    return Decimal(str(result or 0))


def _fetch_item_certified_amount(og_sale_order_id, item_code, item_type):
    ItemModel = BillingBoqItem if item_type == "boq_item" else BillingItem
    result = (
        db.session.query(func.coalesce(func.sum(ItemModel.amount), 0))
        .join(BillingMaster, ItemModel.billing_id == BillingMaster.id)
        .filter(
            BillingMaster.og_sale_order_id == og_sale_order_id,
            BillingMaster.mode             == "sale_certified_bill",
            BillingMaster.workflow_status  == "Approved",
            ItemModel.item_code            == item_code,
        )
        .scalar()
    )
    return Decimal(str(result or 0))


def _fetch_item_certified_amount_for_bill(billing_id, item_code, item_type):
    """Sum certified bill item amounts for all approved certified bills linked to billing_id."""
    ItemModel = BillingBoqItem if item_type == "boq_item" else BillingItem
    result = (
        db.session.query(func.coalesce(func.sum(ItemModel.amount), 0))
        .join(BillingMaster, ItemModel.billing_id == BillingMaster.id)
        .filter(
            BillingMaster.claim_bill_id   == billing_id,
            BillingMaster.mode            == "sale_certified_bill",
            BillingMaster.workflow_status == "Approved",
            ItemModel.item_code           == item_code,
        )
        .scalar()
    )
    return Decimal(str(result or 0))


def _line_payload(line, cache=None):
    og = line.og_sale_order
    # Certified values are read live from the bill: lines saved before the
    # certified-bill fix stored 0 (the id was looked up as a claim bill).
    cert_amt, cert_qty = Decimal(str(line.certified_amount or 0)), Decimal(str(line.certified_qty or 0))
    if line.billing_id and line.item_code:
        cert_amt, cert_qty = _resolve_certified(
            line.billing_id, line.item_code, line.item_type,
            Decimal(str(line.unit_rate or 0)), {"certifiedAmount": cert_amt}, cache)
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
        "billErpNo":                       line.bill_erp_no,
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

        amounts = _approved_amounts([r.erp_no for r in rows], project_code)
        result = []
        for r in rows:
            claim_amt = amounts.get((r.erp_no, "sale_claim_bill"), Decimal("0"))
            cert_amt  = amounts.get((r.erp_no, "sale_certified_bill"), Decimal("0"))
            diff      = claim_amt - cert_amt
            result.append({
                "ogSaleOrderId":   r.id,
                "erpDocNumber":   r.erp_no,
                "ogSaleOrderDate": _fmt_date(r.og_sale_order_date),
                "orderTitle":      r.order_title,
                "orderNo":         r.order_no,
                "orderDate":       _fmt_date(r.order_validity),
                "claimAmount":     float(claim_amt),
                "certifiedAmount": float(cert_amt),
                "difference":      float(diff),
            })

        return res("Sale orders fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1b. SALE ORDER ITEMS LOOKUP (item-level, for table population)
# ══════════════════════════════════════════════════════════════════

def get_sale_order_items_for_ua(og_sale_order_id, project_code):
    try:
        og_so = OgSaleOrderMaster.query.get(og_sale_order_id)
        if not og_so:
            return res("Sale order not found", [], 404)

        result = []

        # Regular items
        for item in og_so.items:
            claim_amt = _fetch_item_claim_amount(og_sale_order_id, item.item_code, "item")
            cert_amt  = _fetch_item_certified_amount(og_sale_order_id, item.item_code, "item")
            result.append({
                "ogSaleOrderItemId": item.id,
                "itemType":          "item",
                "boqSlNo":           item.sl_no,
                "itemCode":          item.item_code,
                "itemName":          item.item_name,
                "itemNameDesc":      item.item_name_desc,
                "unit":              item.unit,
                "boqQty":            float(item.order_qty or 0),
                "unitRate":          float(item.rate      or 0),
                "claimAmount":       float(claim_amt),
                "certifiedAmount":   float(cert_amt),
                "difference":        float(claim_amt - cert_amt),
            })

        # BOQ items
        for item in og_so.boq_items:
            claim_amt = _fetch_item_claim_amount(og_sale_order_id, item.item_code, "boq_item")
            cert_amt  = _fetch_item_certified_amount(og_sale_order_id, item.item_code, "boq_item")
            result.append({
                "ogSaleOrderItemId": item.id,
                "itemType":          "boq_item",
                "boqSlNo":           item.sl_no,
                "itemCode":          item.item_code,
                "itemName":          item.item_name,
                "itemNameDesc":      item.item_name_desc,
                "unit":              item.unit,
                "boqQty":            float(item.order_qty or 0),
                "unitRate":          float(item.rate      or 0),
                "claimAmount":       float(claim_amt),
                "certifiedAmount":   float(cert_amt),
                "difference":        float(claim_amt - cert_amt),
            })

        return res("Sale order items fetched", {
            "ogSaleOrderId":   og_so.id,
            "erpDocNumber":   og_so.erp_no,
            "orderTitle":      og_so.order_title,
            "orderNo":         og_so.order_no,
            "orderDate":       _fmt_date(og_so.order_validity),
            "items":           result,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1c. CLAIM BILL LOOKUP (for a given sale order)
# ══════════════════════════════════════════════════════════════════

def get_claim_bills_for_so(og_sale_order_id):
    try:
        bills = (
            BillingMaster.query
            .filter(
                BillingMaster.og_sale_order_id == og_sale_order_id,
                BillingMaster.mode             == "sale_claim_bill",
                BillingMaster.workflow_status  == "Approved",
            )
            .order_by(BillingMaster.id.desc())
            .all()
        )
        result = [
            {
                "billingId":     b.id,
                "erpNo":         b.erp_no,
                "note":          b.note or "",
                "billingDate":   _fmt_date(b.billing_date),
                "thisBillClaim": float(b.this_bill_claim or 0),
            }
            for b in bills
        ]
        return res("Claim bills fetched", result, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1d. CLAIM BILL ITEMS (item-level, for table population)
# ══════════════════════════════════════════════════════════════════

def get_claim_bill_items_for_ua(billing_id):
    try:
        bill = BillingMaster.query.get(billing_id)
        if not bill:
            return res("Claim bill not found", [], 404)

        og_so = bill.og_so

        result = []

        def _cert_qty(cert_amt, rate):
            r = Decimal(str(rate or 0))
            return float(cert_amt / r) if r else 0.0

        # Regular items
        for item in bill.items:
            cert_amt = _fetch_item_certified_amount_for_bill(billing_id, item.item_code, "item")
            claim_qty   = float(item.claim_qty  or 0)
            order_qty   = float(item.order_qty  or 0)
            unit_rate   = float(item.rate       or 0)
            claim_amt   = float(item.amount     or 0)
            cert_qty    = _cert_qty(cert_amt, item.rate)
            cert_amt_f  = float(cert_amt)
            result.append({
                "billingItemId":   item.id,
                "itemType":        "item",
                "boqSlNo":         item.sl_no,
                "itemCode":        item.item_code,
                "itemName":        item.item_name,
                "itemNameDesc":    item.item_name_desc,
                "unit":            item.unit,
                "orderQty":        order_qty,
                "claimQty":        claim_qty,
                "certifiedQty":    round(cert_qty, 4),
                "unitRate":        unit_rate,
                "claimAmount":     claim_amt,
                "certifiedAmount": cert_amt_f,
                "difference":      round(claim_amt - cert_amt_f, 2),
            })

        # BOQ items
        boq_items = BillingBoqItem.query.filter_by(billing_id=billing_id).order_by(BillingBoqItem.sl_no).all()
        for item in boq_items:
            cert_amt = _fetch_item_certified_amount_for_bill(billing_id, item.item_code, "boq_item")
            claim_qty   = float(item.claim_qty  or 0)
            order_qty   = float(item.order_qty  or 0)
            unit_rate   = float(item.rate       or 0)
            claim_amt   = float(item.amount     or 0)
            cert_qty    = _cert_qty(cert_amt, item.rate)
            cert_amt_f  = float(cert_amt)
            result.append({
                "billingItemId":   item.id,
                "itemType":        "boq_item",
                "boqSlNo":         item.sl_no,
                "itemCode":        item.item_code,
                "itemName":        item.item_name,
                "itemNameDesc":    item.item_name_desc,
                "unit":            item.unit,
                "orderQty":        order_qty,
                "claimQty":        claim_qty,
                "certifiedQty":    round(cert_qty, 4),
                "unitRate":        unit_rate,
                "claimAmount":     claim_amt,
                "certifiedAmount": cert_amt_f,
                "difference":      round(claim_amt - cert_amt_f, 2),
            })

        return res("Claim bill items fetched", {
            "billingId":     bill.id,
            "erpNo":         bill.erp_no,
            "ogSaleOrderId": og_so.id   if og_so else None,
            "erpDocNumber":  og_so.erp_no if og_so else None,
            "orderTitle":    og_so.order_title if og_so else None,
            "orderNo":       og_so.order_no    if og_so else None,
            "items":         result,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1e. CERTIFIED BILLS FOR UA LOOKUP
# ══════════════════════════════════════════════════════════════════

def get_certified_bills_for_so(og_sale_order_id):
    try:
        bills = (
            BillingMaster.query
            .filter(
                BillingMaster.og_sale_order_id == og_sale_order_id,
                BillingMaster.mode             == "sale_certified_bill",
                BillingMaster.workflow_status  == "Approved",
            )
            .order_by(BillingMaster.id.desc())
            .all()
        )
        # one row per claim (its lines carry the total of all its certified bills): the latest bill.
        # By claim, not by Bill No: two claims can carry the same number.
        latest_by_key = {}
        for b in bills:
            key = b.claim_bill_id or -b.id
            if key not in latest_by_key:
                latest_by_key[key] = b

        from app.modules.project_mgmt.custom_billing.billing.service import certified_before_by_bill
        before = certified_before_by_bill(bills[0].project_code) if bills else {}

        result = [
            {
                "billingId":           b.id,
                "billingNo":           b.billing_no or "",
                "erpNo":               b.erp_no or "",
                "note":                b.note or "",
                "billingDate":         _fmt_date(b.billing_date),
                "preCertifiedAmount":  float(before.get(b.id, 0)),
            }
            for b in latest_by_key.values()
        ]
        return res("Certified bills fetched", result, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1f. CERTIFIED BILL ITEMS (item-level, for table population)
# ══════════════════════════════════════════════════════════════════

def get_certified_bill_items_for_ua(billing_id):
    try:
        bill = BillingMaster.query.get(billing_id)
        if not bill:
            return res("Certified bill not found", [], 404)

        og_so = bill.og_so

        pick_cache = _ClaimCertified()          # all certified totals of the claim, 2 queries
        # Build claim qty lookup from the parent claim bill so Claim Qty ≠ Certified Qty
        claim_qty_map = {}  # (item_type, item_code) -> claim_qty
        if bill.claim_bill_id:
            cb = BillingMaster.query.get(bill.claim_bill_id)
            if cb:
                for ci in cb.items:
                    claim_qty_map[("item", ci.item_code)] = float(ci.claim_qty or 0)
                for ci in BillingBoqItem.query.filter_by(billing_id=cb.id).all():
                    claim_qty_map[("boq_item", ci.item_code)] = float(ci.claim_qty or 0)

        result = []

        for item in bill.items:
            # claim_qty in a cert bill's BillingItem stores the CERTIFIED qty
            cert_amt_d, cert_qty_d = (pick_cache.get(bill.claim_bill_id, item.item_code, "item")
                                      if bill.claim_bill_id else (Decimal(str(item.amount or 0)), Decimal(str(item.claim_qty or 0))))
            cert_qty   = float(cert_qty_d)
            cert_amt_f = float(cert_amt_d)
            claim_qty  = claim_qty_map.get(("item", item.item_code), cert_qty)
            rate       = float(item.rate      or 0)
            claim_amt  = round(claim_qty * rate, 2)
            result.append({
                "billingItemId":   item.id,
                "itemType":        "item",
                "boqSlNo":         item.sl_no,
                "itemCode":        item.item_code,
                "itemName":        item.item_name,
                "itemNameDesc":    item.item_name_desc,
                "unit":            item.unit,
                "orderQty":        float(item.order_qty or 0),
                "claimQty":        claim_qty,
                "certifiedQty":    round(cert_qty, 4),
                "unitRate":        rate,
                "claimAmount":     claim_amt,
                "certifiedAmount": cert_amt_f,
                "difference":      round(claim_amt - cert_amt_f, 2),
            })

        boq_items = BillingBoqItem.query.filter_by(billing_id=billing_id).order_by(BillingBoqItem.sl_no).all()
        for item in boq_items:
            cert_amt_d, cert_qty_d = (pick_cache.get(bill.claim_bill_id, item.item_code, "boq_item")
                                      if bill.claim_bill_id else (Decimal(str(item.amount or 0)), Decimal(str(item.claim_qty or 0))))
            cert_qty   = float(cert_qty_d)
            cert_amt_f = float(cert_amt_d)
            claim_qty  = claim_qty_map.get(("boq_item", item.item_code), cert_qty)
            rate       = float(item.rate      or 0)
            claim_amt  = round(claim_qty * rate, 2)
            result.append({
                "billingItemId":   item.id,
                "itemType":        "boq_item",
                "boqSlNo":         item.sl_no,
                "itemCode":        item.item_code,
                "itemName":        item.item_name,
                "itemNameDesc":    item.item_name_desc,
                "unit":            item.unit,
                "orderQty":        float(item.order_qty or 0),
                "claimQty":        claim_qty,
                "certifiedQty":    round(cert_qty, 4),
                "unitRate":        rate,
                "claimAmount":     claim_amt,
                "certifiedAmount": cert_amt_f,
                "difference":      round(claim_amt - cert_amt_f, 2),
            })

        return res("Certified bill items fetched", {
            "billingId":     bill.id,
            "erpNo":         bill.erp_no,
            "ogSaleOrderId": og_so.id          if og_so else None,
            "erpDocNumber":  og_so.erp_no      if og_so else None,
            "orderTitle":    og_so.order_title if og_so else None,
            "orderNo":       og_so.order_no    if og_so else None,
            "items":         result,
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. CREATE
# ══════════════════════════════════════════════════════════════════

class _ClaimCertified:
    """
    Per-request cache of "total certified on a claim item": the first lookup
    for a claim loads ALL its items in 2 queries, so a statement with
    hundreds of lines costs 2 queries per claim, not one per line.
    """
    def __init__(self):
        self._data = {}          # claim_id → {(item_type, item_code): (amt, qty)}

    def get(self, claim_bill_id, item_code, item_type):
        if claim_bill_id not in self._data:
            self._data[claim_bill_id] = _claim_certified_all(claim_bill_id)
        return self._data[claim_bill_id].get((item_type or "item", item_code),
                                              (Decimal("0"), Decimal("0")))


def _claim_certified_all(claim_bill_id):
    """{(item_type, item_code): (amount, qty)} certified on a claim — see _claim_certified."""
    from app.modules.finance.accounting.posting_rules import _release_table_ready
    out = {}
    for typ, ItemModel in (("item", BillingItem), ("boq_item", BillingBoqItem)):
        q = (db.session.query(ItemModel.item_code, func.coalesce(func.sum(ItemModel.amount), 0),
                              func.coalesce(func.sum(ItemModel.claim_qty), 0))
             .join(BillingMaster, BillingMaster.id == ItemModel.billing_id)
             .filter(BillingMaster.claim_bill_id == claim_bill_id,
                     BillingMaster.mode == "sale_certified_bill",
                     BillingMaster.workflow_status == "Approved"))
        if _release_table_ready():
            from app.models.uncertainAllocation import UncertifiedHoldRelease
            q = q.filter(~BillingMaster.id.in_(db.session.query(UncertifiedHoldRelease.certified_bill_id)))
        for code, amt, qty in q.group_by(ItemModel.item_code).all():
            out[(typ, code)] = (Decimal(str(amt or 0)), Decimal(str(qty or 0)).quantize(Decimal("0.0001")))
    return out


def _claim_certified(claim_bill_id, item_code, item_type):
    """
    (amount, qty) certified on a CLAIM item across all its APPROVED certified
    bills — one claim is often certified in several bills, so the statement's
    difference must be claim − TOTAL certified. Bills raised from statement
    holds are left out: they certify holds, not the open part of the claim.
    """
    ItemModel = BillingBoqItem if item_type == "boq_item" else BillingItem
    q = (db.session.query(func.coalesce(func.sum(ItemModel.amount), 0),
                          func.coalesce(func.sum(ItemModel.claim_qty), 0))
         .join(BillingMaster, BillingMaster.id == ItemModel.billing_id)
         .filter(BillingMaster.claim_bill_id == claim_bill_id,
                 BillingMaster.mode == "sale_certified_bill",
                 BillingMaster.workflow_status == "Approved",
                 ItemModel.item_code == item_code))
    from app.modules.finance.accounting.posting_rules import _release_table_ready
    if _release_table_ready():
        from app.models.uncertainAllocation import UncertifiedHoldRelease
        q = q.filter(~BillingMaster.id.in_(db.session.query(UncertifiedHoldRelease.certified_bill_id)))
    amt, qty = q.one()
    return Decimal(str(amt or 0)), Decimal(str(qty or 0)).quantize(Decimal("0.0001"))


def _claim_of(billing_id):
    """Claim bill id behind a statement line's bill (certified → its claim)."""
    bill = BillingMaster.query.get(billing_id) if billing_id else None
    if not bill:
        return None
    return bill.claim_bill_id if bill.mode == "sale_certified_bill" else bill.id


def _resolve_certified(billing_id, item_code, item_type, unit_rate, row, cache=None):
    """
    (certified_amount, certified_qty) for one statement line.

    The line's billing_id is the bill it was picked from:
      • a CERTIFIED bill (the usual picker) → the TOTAL certified on that
        bill's claim item, across all approved certified bills of the claim
        (a certified bill stores certified qty in claim_qty)
      • a CLAIM bill → the approved certified bills raised against it
    Without a bill, the values sent by the screen are kept.
    """
    bill = BillingMaster.query.get(billing_id) if billing_id else None
    if bill and item_code and bill.mode == "sale_certified_bill" and bill.claim_bill_id:
        # total certified on the claim item (all its approved certified bills)
        if cache is not None:
            return cache.get(bill.claim_bill_id, item_code, item_type)
        return _claim_certified(bill.claim_bill_id, item_code, item_type)
    if bill and item_code:
        amt = _fetch_item_certified_amount_for_bill(billing_id, item_code, item_type)
    else:
        amt = Decimal(str(row.get("certifiedAmount") or 0))
    qty = (amt / unit_rate).quantize(Decimal("0.0001")) if unit_rate else Decimal("0")
    return amt, qty


_JUSTIFY_FIELDS = (
    ("overBillingCalculationMistake", "Over billing / calculation mistake"),
    ("certifiedHoldAmendmentPending", "Certified hold – amendment pending"),
    ("nonBoqItemsRate",               "Non-BOQ items rate"),
    ("holdWork",                      "Hold work"),
    ("holdForFullWorkNotCompleted",   "Hold – full work not completed"),
)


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


def _check_lines_not_in_other_statement(lines_data, ua_id=None):
    """
    A claim line (claim + item) may be explained by ONE active
    uncertified statement only — its holds post to the ledger, so a second
    statement for the same line would count them twice. To change it, reback
    the existing statement and edit it.
    """
    # keyed by the CLAIM line: the statement explains claim − total certified,
    # so two statements on bills of the same claim would explain it twice
    keys = {(_claim_of(row.get("billingId")), row.get("itemType") or "item", row.get("itemCode"))
            for row in lines_data if row.get("billingId") and row.get("itemCode")}
    keys = {k for k in keys if k[0]}
    if not keys:
        return
    claim_ids = {k[0] for k in keys}
    bill_claim = {claim_id: claim_id for claim_id in claim_ids}          # the claims themselves
    for b in BillingMaster.query.filter(BillingMaster.claim_bill_id.in_(list(claim_ids))).all():
        bill_claim[b.id] = b.claim_bill_id                                # their certified bills
    q = (db.session.query(UncertainAllocationLine.billing_id, UncertainAllocationLine.item_type,
                          UncertainAllocationLine.item_code, UncertainAllocationMaster.ua_no)
         .join(UncertainAllocationMaster, UncertainAllocationMaster.id == UncertainAllocationLine.ua_id)
         .filter(UncertainAllocationLine.billing_id.in_(list(bill_claim)),
                 UncertainAllocationMaster.workflow_status.notin_(("Rejected", "Cancelled", "Deleted"))))
    if ua_id:
        q = q.filter(UncertainAllocationMaster.id != ua_id)
    clashes = sorted({f"{code} (in {ua_no})" for bid, typ, code, ua_no in q.all()
                      if (bill_claim.get(bid), typ or "item", code) in keys})
    if clashes:
        raise ValueError("Already in another uncertified statement: " + ", ".join(clashes[:10])
                         + (" …" if len(clashes) > 10 else "")
                         + ". Reback and edit that statement instead.")


def create_ua(data, user_id):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        if not is_creator(project_code, get_approval_module(MODULE), user_id):
            return res("You are not authorised to create uncertain allocation", [], 403)

        lines_data = data.get("lines", [])
        if not lines_data:
            return res("At least one line is required", [], 400)
        _check_lines_not_in_other_statement(lines_data)

        ua = UncertainAllocationMaster(
            ua_no        = _generate_ua_no(),
            ua_date      = parse_date(data.get("uaDate"), "uaDate"),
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

        total_claim = Decimal('0')
        total_cert  = Decimal('0')
        cert_cache  = _ClaimCertified()     # 2 queries per claim, not per line

        for idx, row in enumerate(lines_data, start=1):
            og_so_id   = row.get("ogSaleOrderId")
            billing_id = row.get("billingId")
            og_so      = OgSaleOrderMaster.query.get(og_so_id) if og_so_id else None
            og_so_no   = og_so.erp_no if og_so else row.get("erpDocNumber")
            bill       = BillingMaster.query.get(billing_id) if billing_id else None

            item_type = row.get("itemType")
            item_code = row.get("itemCode")

            unit_rate  = Decimal(str(row.get("unitRate") or 0))
            claim_qty  = Decimal(str(row.get("boqQty")  or 0))   # claim qty from claim bill
            og_boq_qty = Decimal(str(row.get("ogBOQQty") or 0))  # original sale order ordered qty
            claim_amt  = claim_qty * unit_rate

            # Re-compute certified from DB to stay fresh
            cert_amt, cert_qty = _resolve_certified(billing_id, item_code, item_type, unit_rate, row, cert_cache)
            diff     = claim_amt - cert_amt
            _check_justification(idx, row, claim_qty, cert_qty)

            line = UncertainAllocationLine(
                ua_id                 = ua.id,
                sl_no                 = idx,
                og_sale_order_id      = og_so_id,
                erp_no      = og_so_no,
                order_title           = og_so.order_title        if og_so else row.get("orderTitle"),
                order_no              = og_so.order_no           if og_so else row.get("orderNo"),
                order_date            = og_so.og_sale_order_date if og_so else None,
                billing_id            = billing_id,
                bill_erp_no           = bill.erp_no if bill else row.get("billErpNo"),
                og_sale_order_item_id = row.get("ogSaleOrderItemId"),
                item_type             = item_type,
                boq_sl_no             = row.get("boqSlNo"),
                item_code             = item_code,
                item_name             = row.get("itemName"),
                item_name_desc        = row.get("itemNameDesc"),
                unit                  = row.get("unit"),
                og_boq_qty            = og_boq_qty,
                boq_qty               = claim_qty,
                certified_qty         = cert_qty,
                unit_rate             = unit_rate,
                claim_amount          = claim_amt,
                certified_amount      = cert_amt,
                difference            = diff,
                # Justification stored as QTY
                over_billing_calculation_mistake = Decimal(str(row.get("overBillingCalculationMistake") or 0)),
                certified_hold_amendment_pending = Decimal(str(row.get("certifiedHoldAmendmentPending") or 0)),
                non_boq_items_rate               = Decimal(str(row.get("nonBoqItemsRate")               or 0)),
                hold_work                        = Decimal(str(row.get("holdWork")                      or 0)),
                hold_for_full_work_not_completed = Decimal(str(row.get("holdForFullWorkNotCompleted")    or 0)),
                remarks                          = row.get("remarks"),
            )
            db.session.add(line)
            total_claim += claim_amt
            total_cert  += cert_amt

        ua.total_claim      = total_claim
        ua.total_certified  = total_cert
        ua.total_difference = total_claim - total_cert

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

def get_ua_details(ua_id):
    try:
        ua = UncertainAllocationMaster.query.get(ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)

        data = {
            "id":              ua.id,
            "uaNo":            ua.ua_no,
            "uaDate":          _fmt_date(ua.ua_date),
            "uaUuid":          ua.ua_uuid,
            "projectCode":     ua.project_code,
            "remarks":         ua.remarks,
            "totalClaim":      float(ua.total_claim      or 0),
            "totalCertified":  float(ua.total_certified  or 0),
            "totalDifference": float(ua.total_difference or 0),
            "workflowStatus":  ua.workflow_status,
            "currentLevel":    ua.current_level,
            "locked":          ua.locked,
            "createdBy":       ua.creator.username  if ua.creator  else None,
            "createdAt":       _fmt_date(ua.created_at),
            "submittedBy":     ua.submitter.username if ua.submitter else None,
            "submittedAt":     _fmt_date(ua.submitted_at),
            "approvedBy":      ua.approver.username  if ua.approver  else None,
            "finalApprovedAt": _fmt_date(ua.final_approved_at),
            "lines":           [_line_payload(ln, _cc) for _cc in [_ClaimCertified()] for ln in ua.lines],
        }
        from .hold_certification import certified_bills_for
        data["certifiedBillsFromHolds"] = certified_bills_for(ua.id)
        # totals follow the (live) line values
        data["totalClaim"] = round(sum(l["claimAmount"] for l in data["lines"]), 2)
        data["totalCertified"] = round(sum(l["certifiedAmount"] for l in data["lines"]), 2)
        data["totalDifference"] = round(data["totalClaim"] - data["totalCertified"], 2)

        return res("Uncertain allocation details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_ua(ua_id, data, user_id):
    try:
        ua = UncertainAllocationMaster.query.get(ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)

        if ua.locked:
            return res("Uncertain allocation cannot be edited", [], 400)

        if ua.workflow_status not in ["Draft", "Reback"]:
            return res("Only Draft or Reback records can be edited", [], 400)

        if not is_creator(ua.project_code, get_approval_module(MODULE), user_id):
            return res("You are not authorised to edit uncertain allocation", [], 403)

        lines_data = data.get("lines", [])
        if not lines_data:
            return res("At least one line is required", [], 400)
        _check_lines_not_in_other_statement(lines_data, ua.id)
        from .hold_certification import certified_bills_for
        active = [b["erpNo"] for b in certified_bills_for(ua.id)
                  if b["workflowStatus"] not in ("Rejected", "Cancelled", "Deleted")]
        if active:
            return res("Holds of this statement are already certified in " + ", ".join(active)
                       + " — reject / cancel those certified bills before editing it", [], 400)

        if data.get("uaDate") is not None:
            ua.ua_date = parse_date(data.get("uaDate"), "uaDate")
        if data.get("remarks") is not None:
            ua.remarks = data.get("remarks")

        # Replace all lines
        UncertainAllocationLine.query.filter_by(ua_id=ua.id).delete()
        db.session.flush()

        total_claim = Decimal('0')
        total_cert  = Decimal('0')
        cert_cache  = _ClaimCertified()     # 2 queries per claim, not per line

        for idx, row in enumerate(lines_data, start=1):
            og_so_id   = row.get("ogSaleOrderId")
            billing_id = row.get("billingId")
            og_so      = OgSaleOrderMaster.query.get(og_so_id) if og_so_id else None
            og_so_no   = og_so.erp_no if og_so else row.get("erpDocNumber")
            bill       = BillingMaster.query.get(billing_id) if billing_id else None

            item_type = row.get("itemType")
            item_code = row.get("itemCode")

            unit_rate  = Decimal(str(row.get("unitRate") or 0))
            claim_qty  = Decimal(str(row.get("boqQty")  or 0))
            og_boq_qty = Decimal(str(row.get("ogBOQQty") or 0))
            claim_amt  = claim_qty * unit_rate

            # Re-compute certified from DB to stay fresh
            cert_amt, cert_qty = _resolve_certified(billing_id, item_code, item_type, unit_rate, row, cert_cache)
            diff     = claim_amt - cert_amt
            _check_justification(idx, row, claim_qty, cert_qty)

            line = UncertainAllocationLine(
                ua_id                 = ua.id,
                sl_no                 = idx,
                og_sale_order_id      = og_so_id,
                erp_no      = og_so_no,
                order_title           = og_so.order_title        if og_so else row.get("orderTitle"),
                order_no              = og_so.order_no           if og_so else row.get("orderNo"),
                order_date            = og_so.og_sale_order_date if og_so else None,
                billing_id            = billing_id,
                bill_erp_no           = bill.erp_no if bill else row.get("billErpNo"),
                og_sale_order_item_id = row.get("ogSaleOrderItemId"),
                item_type             = item_type,
                boq_sl_no             = row.get("boqSlNo"),
                item_code             = item_code,
                item_name             = row.get("itemName"),
                item_name_desc        = row.get("itemNameDesc"),
                unit                  = row.get("unit"),
                og_boq_qty            = og_boq_qty,
                boq_qty               = claim_qty,
                certified_qty         = cert_qty,
                unit_rate             = unit_rate,
                claim_amount          = claim_amt,
                certified_amount      = cert_amt,
                difference            = diff,
                over_billing_calculation_mistake = Decimal(str(row.get("overBillingCalculationMistake") or 0)),
                certified_hold_amendment_pending = Decimal(str(row.get("certifiedHoldAmendmentPending") or 0)),
                non_boq_items_rate               = Decimal(str(row.get("nonBoqItemsRate")               or 0)),
                hold_work                        = Decimal(str(row.get("holdWork")                      or 0)),
                hold_for_full_work_not_completed = Decimal(str(row.get("holdForFullWorkNotCompleted")    or 0)),
                remarks                          = row.get("remarks"),
            )
            db.session.add(line)
            total_claim += claim_amt
            total_cert  += cert_amt

        ua.total_claim      = total_claim
        ua.total_certified  = total_cert
        ua.total_difference = total_claim - total_cert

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
        ua = UncertainAllocationMaster.query.get(ua_id)
        if not ua:
            return res("Uncertain allocation not found", [], 404)
        if ua.workflow_status not in ["Draft", "Reback"]:
            return res("Already submitted", [], 400)
        if not ua.lines:
            return res("No lines found", [], 400)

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
        ua = UncertainAllocationMaster.query.get(ua_id)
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
        ua = UncertainAllocationMaster.query.get(ua_id)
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
        ua = UncertainAllocationMaster.query.get(ua_id)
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
        ua = UncertainAllocationMaster.query.filter_by(ua_uuid=ua_uuid).first()
        if not ua:
            return res("Uncertain allocation not found", [], 404)

        data = {
            "id":              ua.id,
            "uaNo":            ua.ua_no,
            "uaDate":          _fmt_date(ua.ua_date),
            "uaUuid":          ua.ua_uuid,
            "projectCode":     ua.project_code,
            "remarks":         ua.remarks,
            "totalClaim":      float(ua.total_claim      or 0),
            "totalCertified":  float(ua.total_certified  or 0),
            "totalDifference": float(ua.total_difference or 0),
            "workflowStatus":  ua.workflow_status,
            "createdBy":       ua.creator.username  if ua.creator  else None,
            "createdAt":       _fmt_date(ua.created_at),
            "submittedBy":     ua.submitter.username if ua.submitter else None,
            "submittedAt":     _fmt_date(ua.submitted_at),
            "approvedBy":      ua.approver.username  if ua.approver  else None,
            "finalApprovedAt": _fmt_date(ua.final_approved_at),
            "lines":           [_line_payload(ln, _cc) for _cc in [_ClaimCertified()] for ln in ua.lines],
        }
        from .hold_certification import certified_bills_for
        data["certifiedBillsFromHolds"] = certified_bills_for(ua.id)
        # totals follow the (live) line values
        data["totalClaim"] = round(sum(l["claimAmount"] for l in data["lines"]), 2)
        data["totalCertified"] = round(sum(l["certifiedAmount"] for l in data["lines"]), 2)
        data["totalDifference"] = round(data["totalClaim"] - data["totalCertified"], 2)

        return res("Uncertain allocation details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def delete_uncertain_allocation(ua_id):
    from sqlalchemy.exc import SQLAlchemyError
    try:
        ua = UncertainAllocationMaster.query.get(ua_id)
        if not ua:
            return res("Uncertain Allocation not found", [], 404)
        if ua.locked:
            return res("Only draft Uncertain Allocation can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("UncertainAllocationMaster", ua_id, ua)
        if not can_delete:
            return res(msg, [], 400)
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
