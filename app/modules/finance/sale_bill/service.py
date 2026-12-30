from app.utils.date_utils import created_ts
from decimal import Decimal
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime
import re
import uuid as _uuid

from app.models.saleBill import SaleBillMaster, SaleBillItem, SaleBillGst, SaleBillSource
from app.models.billingMaster import BillingMaster, BillingItem, BillingBoqItem
from app.models.cc_code import CCCode
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.response import res
from app.utils.date_utils import parse_entry_date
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
from app.models.user import User
from app.modules.communication import whatsapp_events as wa
from app.utils.date_utils import parse_date

_MODULE      = "sale"
VALID_MODES  = ("Sale Invoice", "Proforma Invoice")


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _fy_prefix(invoice_date):
    """Return e.g. '2627DH' for a date in FY 2026-27 (Apr 2026 – Mar 2027)."""
    y, m = invoice_date.year, invoice_date.month
    fy_start = y if m >= 4 else y - 1
    fy_end   = fy_start + 1
    return f"{str(fy_start)[-2:]}{str(fy_end)[-2:]}DH"


def generate_sale_bill_no(project_code, invoice_date):
    """Next invoice number of the project: the highest one used so far + 1.
    (Counting the bills gave a number out twice after a draft was deleted.)"""
    prefix = _fy_prefix(invoice_date)
    pattern = re.compile(rf"^\d{{4}}DH(\d+){re.escape(project_code)}$")
    used = [m for (no,) in db.session.query(SaleBillMaster.sale_bill_no)
            .filter(SaleBillMaster.project_code == project_code)
            if (m := pattern.match(no or ""))]
    return f"{prefix}{str(max((int(m[1]) for m in used), default=0) + 1).zfill(3)}{project_code}"


_DEAD_STATUSES = ("Rejected", "Cancelled")


def _tax_invoice():
    """SQL filter: a proforma only asks for payment — it does not use up the
    certified bill, so the tax invoice can still be raised for it."""
    return ~SaleBillMaster.mode.ilike("%proforma%")


def _gst_total(items, gst_lines):
    """GST of the invoice = its selected GST rows, which are what is printed and
    posted; the item rates only when no GST row was sent."""
    if gst_lines:
        return sum((Decimal(str(g.get("gstAmount") or 0)).quantize(Decimal("0.01"))
                    for g in gst_lines if g.get("isSelected")), Decimal("0"))
    return sum(((Decimal(str(i.get("basicAmount") or 0)) * Decimal(str(i.get("gstPercent") or 0)) / 100)
                .quantize(Decimal("0.01")) for i in items), Decimal("0"))


def _get_cert_bill_total_billed(cert_bill_id):
    """Sum of basic + prorated GST billed from a cert bill across active sale bills."""
    return _calc_total_billed(cert_bill_id, exclude_sale_bill_id=None)


def _build_detail_payload(bill):
    # Build source index map for items
    source_id_to_index = {s.id: idx for idx, s in enumerate(bill.sources)}

    # Pre-fetch certified bill items for each source (for multi-CC edit support)
    cert_bill_items_map = {}
    cc_names = {}
    for s in bill.sources:
        if s.certified_bill_id and s.certified_bill_id not in cert_bill_items_map:
            items = BillingItem.query.filter_by(billing_id=s.certified_bill_id).all()
            boq   = BillingBoqItem.query.filter_by(billing_id=s.certified_bill_id).all()
            all_items = list(items) + list(boq)
            cert_items = []
            for i in all_items:
                if i.cc_code and i.cc_code not in cc_names:
                    cc_names[i.cc_code] = None
                cert_items.append({
                    "ccCode":     i.cc_code,
                    "amount":     float(i.amount or 0),
                    "gstPercent": float(i.gst_percent or 0),
                    "gstAmount":  float(i.gst_amount or 0),
                })
            cert_bill_items_map[s.certified_bill_id] = cert_items
    # Resolve CC names
    if cc_names:
        for cc in CCCode.query.filter(CCCode.cc_code.in_(cc_names.keys())).all():
            cc_names[cc.cc_code] = cc.cc_name
        for cid, items in cert_bill_items_map.items():
            for it in items:
                it["ccName"] = cc_names.get(it["ccCode"]) if it["ccCode"] else None

    return {
        "id":                  bill.id,
        "saleBillNo":          bill.sale_bill_no,
        "saleBillUuid":        bill.sale_bill_uuid,
        "mode":                bill.mode,
        "invoiceDate":         _fmt_date(bill.invoice_date),
        "referenceNo":         ", ".join(
            (s.certified_bill.billing_no or s.certified_bill.erp_no) if s.certified_bill else s.certified_bill_no
            for s in bill.sources
            if (s.certified_bill or s.certified_bill_no)
        ) or "",
        "referenceDate":       _fmt_date(bill.reference_date),
        # Legacy single-source fields (kept for backward compat)
        "saleOrderNo":         bill.sale_order_no,
        "saleOrderId":         bill.sale_order_id,
        "certifiedBillId":     bill.certified_bill_id,
        "certifiedBillNo":     bill.certified_bill_no,
        "projectCode":         bill.project_code,
        "billToAddress":       bill.bill_to_address,
        "shipToAddress":       bill.ship_to_address,
        "billAbstractNo":      bill.bill_abstract_no,
        "billAbstractDate":    _fmt_date(bill.bill_abstract_date),
        "bankAc":              bill.bank_ac,
        "bankAcId":            bill.bank_ac_id,
        "bankAcName":          bill.bank_account.bank_holder_name if bill.bank_account else None,
        "bankCode":            bill.bank_account.bank_code        if bill.bank_account else None,
        "paymentTerms":        bill.payment_terms,
        "declaration":         bill.declaration,
        "basicAmount":         float(bill.basic_amount         or 0),
        "gstAmount":           float(bill.gst_amount           or 0),
        "discount":            float(bill.discount             or 0),
        "roundOff":            float(bill.round_off            or 0),
        "totalInvoiceAmount":  float(bill.total_invoice_amount or 0),
        "workflowStatus":      bill.workflow_status,
        "currentLevel":        bill.current_level,
        "locked":              bill.locked,
        "createdBy":           bill.creator.username   if bill.creator   else None,
        "createdAt":           _fmt_date(bill.created_at),
        "submittedBy":         bill.submitter.username if bill.submitter else None,
        "submittedAt":         _fmt_date(bill.submitted_at),
        "approvedBy":          bill.approver.username  if bill.approver  else None,
        "finalApprovedAt":     _fmt_date(bill.final_approved_at),
        "rejectedBy":          bill.rejector.username  if bill.rejector  else None,
        "rejectedAt":          _fmt_date(bill.rejected_at),
        # Multi-source list (new)
        "sources": [
            {
                "id":               s.id,
                "saleOrderId":      s.sale_order_id,
                "saleOrderErpNo":   s.og_so.erp_no       if s.og_so else None,
                "saleOrderNo":      (s.og_so.order_no if s.og_so else None) or s.sale_order_no,
                "debtorName":       s.og_so.debtor.ledger_name if (s.og_so and s.og_so.debtor) else None,
                "certifiedBillId":  s.certified_bill_id,
                "certifiedBillNo":  s.certified_bill_no,
                "billingNo":        (s.certified_bill.billing_no or s.certified_bill.erp_no) if s.certified_bill else s.certified_bill_no,
                "billingDate":      _fmt_date(s.billing_date),
                "basicAmount":      float(s.basic_amount or 0),
                "certBillItems":    cert_bill_items_map.get(s.certified_bill_id, []),
            }
            for s in bill.sources
        ],
        "items": [
            {
                "id":             i.id,
                "slNo":           i.sl_no,
                "ccCode":         i.cc_code,
                "ccName":         i.cc_name,
                "description":    i.description,
                "hsnSac":         i.hsn_sac,
                "basicAmount":    float(i.basic_amount or 0),
                "gstPercent":     float(i.gst_percent  or 0),
                "billingItemId":  i.billing_item_id,
                "sourceId":       i.source_id,
                "sourceIndex":    source_id_to_index.get(i.source_id),
            }
            for i in bill.items
        ],
        "gstLines": [
            {
                "id":          g.id,
                "gstType":     g.gst_type,
                "ccCode":      g.cc_code,
                "ccName":      g.cc_name,
                "description": g.description,
                "percent":     float(g.percent    or 0),
                "gstAmount":   float(g.gst_amount or 0),
                "isSelected":  g.is_selected,
            }
            for g in bill.gst_lines
        ],
    }


# ══════════════════════════════════════════════════════════════════
# 1. CERTIFIED BILLS LOOKUP
# ══════════════════════════════════════════════════════════════════

def get_orders_with_pending_bills(data):
    """
    Single API for the Certified Bill Picker modal.
    Returns only Approved OG Sale Orders that have at least one certified bill
    with remaining > 0, with those pending bills already nested inside each order.
    Pass excludeSaleBillId when editing a sale invoice so its own billing is not counted.
    """
    try:
        project_code         = (data.get("projectCode") or "").strip()
        exclude_sale_bill_id = data.get("excludeSaleBillId")

        if not project_code:
            return res("projectCode required", [], 400)

        orders = OgSaleOrderMaster.query.filter(
            OgSaleOrderMaster.project_code    == project_code,
            OgSaleOrderMaster.workflow_status  == "Approved",
        ).order_by(OgSaleOrderMaster.id.desc()).all()

        # Fetch all approved certified bills for this project in one query
        all_cert_bills = BillingMaster.query.filter(
            BillingMaster.project_code   == project_code,
            BillingMaster.mode           == "sale_certified_bill",
            BillingMaster.workflow_status == "Approved",
        ).order_by(BillingMaster.id.asc()).all()

        # Group by og_sale_order_erp_no, deduplicating by billing_no (keep latest)
        bills_by_erp_no = {}
        for b in all_cert_bills:
            erp = b.og_sale_order_erp_no
            if not erp:
                continue
            if erp not in bills_by_erp_no:
                bills_by_erp_no[erp] = {}
            key = b.billing_no or b.erp_no or str(b.id)
            if key not in bills_by_erp_no[erp] or b.id > bills_by_erp_no[erp][key].id:
                bills_by_erp_no[erp][key] = b

        result = []
        for order in orders:
            erp_no = order.erp_no
            cert_map = bills_by_erp_no.get(erp_no, {})

            pending_bills = []
            for b in cert_map.values():
                original = Decimal(str(b.this_bill_claim or 0)) + Decimal(str(b.gst_amount or 0))
                if exclude_sale_bill_id:
                    already_billed = _get_cert_bill_total_billed_excluding(b.id, exclude_sale_bill_id)
                else:
                    already_billed = _get_cert_bill_total_billed(b.id)
                remaining = max(original - already_billed, Decimal("0"))

                if remaining <= 0:
                    continue

                # Collect all items (non-BOQ + BOQ) with their CC and GST
                all_items = BillingItem.query.filter_by(billing_id=b.id).order_by(BillingItem.sl_no).all()
                boq_items = BillingBoqItem.query.filter_by(billing_id=b.id).order_by(BillingBoqItem.sl_no).all()

                item_cc_codes = list({i.cc_code for i in all_items if i.cc_code}
                                   | {i.cc_code for i in boq_items if i.cc_code})
                cc_map = {}
                if item_cc_codes:
                    for cc in CCCode.query.filter(CCCode.cc_code.in_(item_cc_codes)).all():
                        cc_map[cc.cc_code] = cc.cc_name

                # Determine GST percent from first item that has it
                gst_pct = None
                for i in all_items:
                    if i.gst_percent and float(i.gst_percent) > 0:
                        gst_pct = float(i.gst_percent)
                        break
                if gst_pct is None:
                    for i in boq_items:
                        if i.gst_percent and float(i.gst_percent) > 0:
                            gst_pct = float(i.gst_percent)
                            break

                items_data = []
                total_basic = Decimal("0")
                total_gst   = Decimal("0")
                for i in list(all_items) + list(boq_items):
                    basic = Decimal(str(i.amount or 0))
                    gst   = Decimal(str(i.gst_amount or 0))
                    total_basic += basic
                    total_gst   += gst
                    items_data.append({
                        "ccCode":     i.cc_code,
                        "ccName":     cc_map.get(i.cc_code) if i.cc_code else None,
                        "amount":     float(basic),
                        "gstPercent": float(i.gst_percent or 0),
                        "gstAmount":  float(gst),
                    })

                # Per-CC already-billed amounts (for partial billing)
                billed_by_cc = {}
                if already_billed > 0:
                    billed_rows = db.session.query(
                        SaleBillItem.cc_code,
                        func.sum(SaleBillItem.basic_amount),
                    ).join(
                        SaleBillSource, SaleBillSource.id == SaleBillItem.source_id
                    ).join(
                        SaleBillMaster, SaleBillMaster.id == SaleBillSource.sale_bill_id
                    ).filter(
                        SaleBillSource.certified_bill_id == b.id,
                        SaleBillMaster.workflow_status.notin_(_DEAD_STATUSES), _tax_invoice(),
                    ).group_by(SaleBillItem.cc_code).all()
                    for cc, amt in billed_rows:
                        if cc:
                            billed_by_cc[cc] = float(amt or 0)

                # Determine lock status (like purchase bills: Free/Pending/Booked)
                lock_q = db.session.query(
                    SaleBillMaster.workflow_status
                ).join(
                    SaleBillSource, SaleBillSource.sale_bill_id == SaleBillMaster.id
                ).filter(
                    SaleBillSource.certified_bill_id == b.id,
                    SaleBillMaster.workflow_status.notin_(_DEAD_STATUSES), _tax_invoice(),
                )
                if exclude_sale_bill_id:
                    lock_q = lock_q.filter(SaleBillMaster.id != int(exclude_sale_bill_id))
                active_statuses = {r[0] for r in lock_q.all()}

                if not active_statuses:
                    lock_status = "Free"
                elif active_statuses - {"Approved"}:
                    lock_status = "Pending"
                else:
                    lock_status = "Booked"

                # First item CC for backward compatibility
                first_cc = all_items[0].cc_code if all_items else (boq_items[0].cc_code if boq_items else None)
                pending_bills.append({
                    "id":            b.id,
                    "billingNo":     b.billing_no or b.erp_no,
                    "erpNo":         b.erp_no,
                    "billingDate":   _fmt_date(b.billing_date),
                    "thisBillClaim": float(original),
                    "alreadyBilled": float(already_billed),
                    "remaining":     float(remaining),
                    "billingStatus": "PARTIALLY_BILLED" if already_billed > 0 else "UNBILLED",
                    "lockStatus":    lock_status,
                    "ccCode":        first_cc,
                    "ccName":        cc_map.get(first_cc) if first_cc else None,
                    "gstPercent":    gst_pct,
                    "gstAmount":     float(b.gst_amount or 0),
                    "totalBasic":    float(total_basic),
                    "totalGst":      float(total_gst),
                    "items":         items_data,
                    "billedByCc":    billed_by_cc,
                })

            if not pending_bills:
                continue

            result.append({
                "id":                     order.id,
                "erpDocNumber":           erp_no,
                "orderNo":                order.order_no,
                "orderTitle":             order.order_title,
                "debtorName":             order.debtor.ledger_name       if order.debtor else None,
                "debtorCorporateAddress": order.debtor.corporate_address if order.debtor else None,
                "certifiedBills":         pending_bills,
            })

        return res("Orders with pending bills fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 3. CREATE
# ══════════════════════════════════════════════════════════════════

def _resolve_sources(data, project_code, exclude_sale_bill_id=None):
    """
    Normalise the incoming payload to a list of source dicts.
    Supports both old single-source (certifiedBillId) and new multi-source (sources[]).
    Validates partial billing: basicAmount for each cert bill must not exceed remaining balance.
    Returns (sources_data, first_cert_bill_or_None, error_response_or_None).
    """
    raw_sources = data.get("sources")
    if raw_sources:
        if not isinstance(raw_sources, list) or len(raw_sources) == 0:
            return None, None, res("sources must be a non-empty list", [], 400)
    else:
        # backward-compat: wrap legacy single fields
        cert_id = data.get("certifiedBillId")
        if not cert_id:
            return None, None, res("sources (or certifiedBillId) required", [], 400)
        raw_sources = [{
            "certifiedBillId": cert_id,
            "certifiedBillNo": data.get("certifiedBillNo"),
            "saleOrderId":     data.get("saleOrderId"),
            "saleOrderNo":     data.get("saleOrderNo"),
        }]

    validated = []
    first_cert_bill = None
    seen_cert_ids = set()

    for idx, src in enumerate(raw_sources):
        cert_id = src.get("certifiedBillId")
        if not cert_id:
            return None, None, res(f"sources[{idx}].certifiedBillId required", [], 400)
        if int(cert_id) in seen_cert_ids:
            return None, None, res(f"Duplicate certifiedBillId {cert_id} in sources", [], 400)
        seen_cert_ids.add(int(cert_id))

        cert_bill = BillingMaster.query.filter_by(
            id=int(cert_id),
            mode="sale_certified_bill",
            workflow_status="Approved",
        ).first()
        if not cert_bill:
            return None, None, res(f"Approved certified bill {cert_id} not found", [], 404)
        if cert_bill.project_code != project_code:
            return None, None, res(f"Certified bill {cert_id} does not belong to this project", [], 403)

        basic_amount = Decimal(str(src.get("basicAmount") or 0))

        # Validate partial billing balance (basic + GST)
        # When editing, exclude the current sale bill's own sources from the already-billed sum
        already_billed = _get_cert_bill_total_billed_excluding(cert_bill.id, exclude_sale_bill_id)
        original       = Decimal(str(cert_bill.this_bill_claim or 0)) + Decimal(str(cert_bill.gst_amount or 0))
        remaining      = max(original - already_billed, Decimal("0"))

        if basic_amount <= 0:
            return None, None, res(
                f"sources[{idx}] basicAmount must be greater than zero", [], 400
            )
        if basic_amount > remaining + Decimal("0.01"):  # 0.01 tolerance for rounding
            return None, None, res(
                f"sources[{idx}] basicAmount ({basic_amount}) exceeds remaining balance "
                f"({remaining}) for certified bill {cert_bill.billing_no or cert_bill.erp_no}",
                [], 400,
            )

        if first_cert_bill is None:
            first_cert_bill = cert_bill

        validated.append({
            "cert_bill":     cert_bill,
            "sale_order_id": src.get("saleOrderId") or cert_bill.og_sale_order_id,
            "sale_order_no": src.get("saleOrderNo") or cert_bill.og_sale_order_erp_no,
            "basic_amount":  basic_amount,
        })

    return validated, first_cert_bill, None


def _basic_problem(sources_data, items, exclude_sale_bill_id=None):
    """The invoice clears unbilled revenue (UWIP) by its basic value, so the basic
    invoiced on a certified bill can never pass the basic certified."""
    for idx, src in enumerate(sources_data):
        cert = src["cert_bill"]
        now = sum((Decimal(str(i.get("basicAmount") or 0)) for i in items if i.get("sourceIndex") == idx), Decimal("0"))
        q = (db.session.query(func.coalesce(func.sum(SaleBillItem.basic_amount), 0))
             .join(SaleBillSource, SaleBillSource.id == SaleBillItem.source_id)
             .join(SaleBillMaster, SaleBillMaster.id == SaleBillSource.sale_bill_id)
             .filter(SaleBillSource.certified_bill_id == cert.id,
                     SaleBillMaster.workflow_status.notin_(_DEAD_STATUSES), _tax_invoice()))
        if exclude_sale_bill_id:
            q = q.filter(SaleBillMaster.id != int(exclude_sale_bill_id))
        certified, before = Decimal(str(cert.this_bill_claim or 0)), Decimal(str(q.scalar() or 0))
        if now > 0 and now + before > certified + 1:
            return (f"Certified bill {cert.billing_no or cert.erp_no}: basic {now + before:,.2f} is more than the "
                    f"certified basic {certified:,.2f}" + (f" ({before:,.2f} already invoiced)" if before else ""))
    return None


def _get_cert_bill_total_billed_excluding(cert_bill_id, exclude_sale_bill_id=None):
    """Sum of basic + prorated GST billed, optionally excluding a sale bill."""
    return _calc_total_billed(cert_bill_id, exclude_sale_bill_id=exclude_sale_bill_id)


def _calc_total_billed(cert_bill_id, exclude_sale_bill_id=None):
    """
    Total (basic + GST) billed from a cert bill across active sale bills.
    Basic is summed from actual SaleBillItems linked to this cert bill's sources.
    GST is prorated: (source_basic / bill_basic) * bill_selected_gst.
    """
    # Find all active sale bills that reference this cert bill
    q = db.session.query(
        SaleBillSource.sale_bill_id,
        SaleBillSource.id,
    ).join(
        SaleBillMaster, SaleBillMaster.id == SaleBillSource.sale_bill_id
    ).filter(
        SaleBillSource.certified_bill_id == cert_bill_id,
        SaleBillMaster.workflow_status.notin_(_DEAD_STATUSES), _tax_invoice(),
    )
    if exclude_sale_bill_id:
        q = q.filter(SaleBillMaster.id != int(exclude_sale_bill_id))
    source_rows = q.all()

    if not source_rows:
        return Decimal("0")

    total = Decimal("0")
    seen_bills = {}

    for sale_bill_id, source_id in source_rows:
        # Basic billed for this source
        src_basic = Decimal(str(
            db.session.query(func.coalesce(func.sum(SaleBillItem.basic_amount), 0))
            .filter(SaleBillItem.source_id == source_id).scalar()
        ))
        total += src_basic

        # Accumulate per-bill info for GST proration
        if sale_bill_id not in seen_bills:
            bill = SaleBillMaster.query.get(sale_bill_id)
            bill_basic = Decimal(str(bill.basic_amount or 0))
            bill_gst = Decimal(str(bill.gst_amount or 0))
            seen_bills[sale_bill_id] = {"bill_basic": bill_basic, "bill_gst": bill_gst, "src_basic": Decimal("0")}
        seen_bills[sale_bill_id]["src_basic"] += src_basic

    # Add prorated GST for each bill
    for info in seen_bills.values():
        if info["bill_basic"] > 0 and info["bill_gst"] > 0:
            ratio = info["src_basic"] / info["bill_basic"]
            total += (info["bill_gst"] * ratio).quantize(Decimal("0.01"))

    return total


def create_sale_bill(data, user_id):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        mode = (data.get("mode") or "").strip()
        if mode not in VALID_MODES:
            return res(f"mode must be one of {VALID_MODES}", [], 400)

        allowed = is_creator(project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to create sale bills", [], 403)

        sources_data, first_cert_bill, err = _resolve_sources(data, project_code)
        if err:
            return err

        items = data.get("items", [])
        gst_lines = data.get("gstLines", [])
        has_selected_gst = any(g.get("isSelected") and Decimal(str(g.get("gstAmount") or 0)) > 0 for g in gst_lines)
        if not items and not has_selected_gst:
            return res("At least one BASIC item or GST selection required", [], 400)

        problem = _basic_problem(sources_data, items)
        if problem:
            return res(problem, [], 400)

        basic_total = sum(Decimal(str(i.get("basicAmount") or 0)) for i in items)
        gst_total = _gst_total(items, gst_lines)
        discount  = Decimal(str(data.get("discount")  or 0))
        round_off = Decimal(str(data.get("roundOff")  or 0))
        total     = basic_total + gst_total - discount + round_off

        invoice_date_val = parse_entry_date(data.get("invoiceDate"), "Invoice date")
        sale_bill_no     = generate_sale_bill_no(project_code, invoice_date_val)
        sale_bill_uuid   = str(_uuid.uuid4())

        # Legacy single-source snapshot from first source (backward compat)
        bill = SaleBillMaster(
            sale_bill_no       = sale_bill_no,
            sale_bill_uuid     = sale_bill_uuid,
            mode               = mode,
            invoice_date       = invoice_date_val,
            reference_date     = parse_date(data.get("referenceDate"), "referenceDate"),
            sale_order_no      = sources_data[0]["sale_order_no"],
            sale_order_id      = sources_data[0]["sale_order_id"],
            certified_bill_id  = sources_data[0]["cert_bill"].id,
            certified_bill_no  = sources_data[0]["cert_bill"].billing_no or sources_data[0]["cert_bill"].erp_no,
            project_code       = project_code,
            bill_to_address    = data.get("billToAddress"),
            ship_to_address    = data.get("shipToAddress"),
            bill_abstract_no   = data.get("billAbstractNo"),
            bill_abstract_date = parse_date(data.get("billAbstractDate"), "billAbstractDate"),
            bank_ac            = data.get("bankAc"),
            bank_ac_id         = data.get("bankAcId"),
            payment_terms      = data.get("paymentTerms"),
            declaration        = data.get("declaration"),
            basic_amount         = basic_total,
            gst_amount           = gst_total,
            discount             = discount,
            round_off            = round_off,
            total_invoice_amount = total,
            workflow_status = "Draft",
            current_level   = 0,
            locked          = False,
            created_by      = user_id,
        )
        db.session.add(bill)
        db.session.flush()

        # Create source rows and build index→id map
        source_index_to_id = {}
        for idx, src in enumerate(sources_data):
            cert_bill = src["cert_bill"]
            source_row = SaleBillSource(
                sale_bill_id      = bill.id,
                sale_order_id     = src["sale_order_id"],
                sale_order_no     = src["sale_order_no"],
                certified_bill_id = cert_bill.id,
                certified_bill_no = cert_bill.billing_no or cert_bill.erp_no,
                billing_date      = cert_bill.billing_date,
                basic_amount      = src["basic_amount"],
            )
            db.session.add(source_row)
            db.session.flush()
            source_index_to_id[idx] = source_row.id

        for idx, row in enumerate(items, start=1):
            source_index = row.get("sourceIndex")
            source_id = source_index_to_id.get(source_index) if source_index is not None else None
            db.session.add(SaleBillItem(
                sale_bill_id    = bill.id,
                source_id       = source_id,
                sl_no           = row.get("slNo") or idx,
                cc_code         = row.get("ccCode"),
                cc_name         = row.get("ccName"),
                description     = row.get("description"),
                hsn_sac         = row.get("hsnSac"),
                basic_amount    = Decimal(str(row.get("basicAmount") or 0)),
                gst_percent     = Decimal(str(row.get("gstPercent") or 0)),
                billing_item_id = row.get("billingItemId"),
            ))

        for g in gst_lines:
            db.session.add(SaleBillGst(
                sale_bill_id = bill.id,
                gst_type     = g.get("gstType"),
                cc_code      = g.get("ccCode"),
                cc_name      = g.get("ccName"),
                description  = g.get("description"),
                percent      = Decimal(str(g.get("percent")   or 0)),
                gst_amount   = Decimal(str(g.get("gstAmount") or 0)) if g.get("isSelected") else Decimal("0"),
                is_selected  = bool(g.get("isSelected")),
            ))

        db.session.commit()

        return res("Sale bill created", {
            "id":           bill.id,
            "saleBillNo":   bill.sale_bill_no,
            "saleBillUuid": bill.sale_bill_uuid,
            "mode":         bill.mode,
        }, 201)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. LIST
# ══════════════════════════════════════════════════════════════════

def get_sale_bill_list(data):
    try:
        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        query = SaleBillMaster.query.filter(
            SaleBillMaster.project_code == project_code
        )

        if data.get("mode"):
            query = query.filter(SaleBillMaster.mode == data.get("mode"))
        if data.get("workflowStatus"):
            query = query.filter(SaleBillMaster.workflow_status == data.get("workflowStatus"))
        if data.get("saleOrderNo"):
            query = query.filter(
                SaleBillMaster.sale_order_no.ilike(f"%{data.get('saleOrderNo')}%")
            )
        if data.get("search"):
            term = f"%{data.get('search')}%"
            query = query.filter(
                db.or_(
                    SaleBillMaster.sale_bill_no.ilike(term),
                    SaleBillMaster.sale_order_no.ilike(term),
                    SaleBillMaster.certified_bill_no.ilike(term),
                )
            )

        rows = paginate_query(query.order_by(SaleBillMaster.id.desc()))[0]

        result = [
            {
                "id":                 r.id,
                "saleBillNo":         r.sale_bill_no,
                "mode":               r.mode,
                "invoiceDate":        _fmt_date(r.invoice_date),
                "saleOrderNo":        r.sale_order_no,
                "certifiedBillNo":    r.certified_bill_no,
                "basicAmount":        float(r.basic_amount         or 0),
                "gstAmount":          float(r.gst_amount           or 0),
                "totalInvoiceAmount": float(r.total_invoice_amount or 0),
                "workflowStatus":     r.workflow_status,
                "createdBy":          r.creator.username if r.creator else None,
                "createdAt":          _fmt_date(r.created_at),
                "createdTs":          created_ts(r.created_at),
            }
            for r in rows
        ]

        return res("Sale bill list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_sale_bill_details(bill_id):
    try:
        bill = SaleBillMaster.query.get(bill_id)
        if not bill:
            return res("Sale bill not found", [], 404)
        return res("Sale bill details fetched", _build_detail_payload(bill), 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_sale_bill(bill_id, data, user_id):
    try:
        bill = SaleBillMaster.query.get(bill_id)
        if not bill:
            return res("Sale bill not found", [], 404)
        if bill.locked:
            return res("Sale bill is locked and cannot be edited", [], 400)
        if bill.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback records can be edited", [], 400)

        allowed = is_creator(bill.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to edit sale bills", [], 403)

        items = data.get("items", [])
        gst_lines = data.get("gstLines", [])
        has_selected_gst = any(g.get("isSelected") and Decimal(str(g.get("gstAmount") or 0)) > 0 for g in gst_lines)
        if not items and not has_selected_gst:
            return res("At least one BASIC item or GST selection required", [], 400)

        # Update header fields
        if data.get("mode") and data.get("mode") in VALID_MODES:
            bill.mode = data.get("mode")
        if data.get("invoiceDate"):
            bill.invoice_date = parse_entry_date(data.get("invoiceDate"), "Invoice date")
        if data.get("referenceDate") is not None:
            bill.reference_date = parse_date(data.get("referenceDate"), "referenceDate")
        if data.get("billToAddress") is not None:
            bill.bill_to_address = data.get("billToAddress")
        if data.get("shipToAddress") is not None:
            bill.ship_to_address = data.get("shipToAddress")
        if data.get("billAbstractNo") is not None:
            bill.bill_abstract_no = data.get("billAbstractNo")
        if data.get("billAbstractDate") is not None:
            bill.bill_abstract_date = parse_date(data.get("billAbstractDate"), "billAbstractDate")
        if data.get("bankAc") is not None:
            bill.bank_ac = data.get("bankAc")
        if data.get("bankAcId") is not None:
            bill.bank_ac_id = data.get("bankAcId")
        if data.get("paymentTerms") is not None:
            bill.payment_terms = data.get("paymentTerms")
        if data.get("declaration") is not None:
            bill.declaration = data.get("declaration")

        # Rebuild sources, items and GST
        SaleBillItem.query.filter_by(sale_bill_id=bill.id).delete()
        SaleBillGst.query.filter_by(sale_bill_id=bill.id).delete()
        SaleBillSource.query.filter_by(sale_bill_id=bill.id).delete()
        db.session.flush()

        # Rebuild sources if provided
        source_index_to_id = {}
        if data.get("sources"):
            sources_data, first_cert_bill, err = _resolve_sources(data, bill.project_code, exclude_sale_bill_id=bill.id)
            if err:
                db.session.rollback()
                return err
            # Update legacy snapshot fields from first source
            bill.sale_order_no     = sources_data[0]["sale_order_no"]
            bill.sale_order_id     = sources_data[0]["sale_order_id"]
            bill.certified_bill_id = sources_data[0]["cert_bill"].id
            bill.certified_bill_no = sources_data[0]["cert_bill"].billing_no or sources_data[0]["cert_bill"].erp_no
            for idx, src in enumerate(sources_data):
                cert_bill = src["cert_bill"]
                source_row = SaleBillSource(
                    sale_bill_id      = bill.id,
                    sale_order_id     = src["sale_order_id"],
                    sale_order_no     = src["sale_order_no"],
                    certified_bill_id = cert_bill.id,
                    certified_bill_no = cert_bill.billing_no or cert_bill.erp_no,
                    billing_date      = cert_bill.billing_date,
                    basic_amount      = src["basic_amount"],
                )
                db.session.add(source_row)
                db.session.flush()
                source_index_to_id[idx] = source_row.id

            problem = _basic_problem(sources_data, items, exclude_sale_bill_id=bill.id)
            if problem:
                db.session.rollback()
                return res(problem, [], 400)

        basic_total = sum(Decimal(str(i.get("basicAmount") or 0)) for i in items)
        gst_total = _gst_total(items, gst_lines)
        discount  = Decimal(str(data.get("discount")  or 0))
        round_off = Decimal(str(data.get("roundOff")  or 0))

        for idx, row in enumerate(items, start=1):
            source_index = row.get("sourceIndex")
            source_id = source_index_to_id.get(source_index) if source_index is not None else None
            db.session.add(SaleBillItem(
                sale_bill_id    = bill.id,
                source_id       = source_id,
                sl_no           = row.get("slNo") or idx,
                cc_code         = row.get("ccCode"),
                cc_name         = row.get("ccName"),
                description     = row.get("description"),
                hsn_sac         = row.get("hsnSac"),
                basic_amount    = Decimal(str(row.get("basicAmount") or 0)),
                gst_percent     = Decimal(str(row.get("gstPercent") or 0)),
                billing_item_id = row.get("billingItemId"),
            ))

        for g in gst_lines:
            db.session.add(SaleBillGst(
                sale_bill_id = bill.id,
                gst_type     = g.get("gstType"),
                cc_code      = g.get("ccCode"),
                cc_name      = g.get("ccName"),
                description  = g.get("description"),
                percent      = Decimal(str(g.get("percent")   or 0)),
                gst_amount   = Decimal(str(g.get("gstAmount") or 0)) if g.get("isSelected") else Decimal("0"),
                is_selected  = bool(g.get("isSelected")),
            ))

        bill.basic_amount         = basic_total
        bill.gst_amount           = gst_total
        bill.discount             = discount
        bill.round_off            = round_off
        bill.total_invoice_amount = basic_total + gst_total - discount + round_off

        if bill.workflow_status == "Reback":
            bill.correction_sent_at = None

        bill.updated_by = user_id
        bill.updated_at = datetime.utcnow()

        db.session.commit()

        return res("Sale bill updated", {"id": bill.id, "saleBillNo": bill.sale_bill_no}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_sale_bill(bill_id, user_id):
    try:
        bill = SaleBillMaster.query.get(bill_id)
        if not bill:
            return res("Sale bill not found", [], 404)
        if bill.workflow_status not in ("Draft", "Reback"):
            return res("Sale bill already submitted", [], 400)
        has_selected_gst = any(g.is_selected and (g.gst_amount or 0) > 0 for g in bill.gst_lines)
        if not bill.items and not has_selected_gst:
            return res("Sale bill has no items or GST selections", [], 400)

        if bill.workflow_status == "Reback":
            bill.current_level = 0

        first_level = get_first_approver(bill.project_code, _MODULE)

        if not first_level:
            bill.workflow_status   = "Approved"
            bill.locked            = True
            bill.approved_by       = user_id
            bill.submitted_at      = datetime.utcnow()
            bill.final_approved_at = datetime.utcnow()
        else:
            bill.workflow_status = f"Pending_L{first_level.level_no}"
            bill.current_level   = first_level.level_no
            bill.locked          = True
            bill.submitted_at    = datetime.utcnow()

        create_history(
            project_code=bill.project_code,
            module_code=_MODULE,
            record_id=bill.id,
            level_no=bill.current_level,
            action="SUBMIT",
            action_by=user_id,
        )

        bill.submitted_by = user_id
        bill.updated_by   = user_id
        bill.updated_at   = datetime.utcnow()

        if bill.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting import post_or_error
            err = post_or_error("sale_bill", bill.id, user_id)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()

        try:
            submitter = User.query.get(user_id)
            submitter_name = submitter.username if submitter else str(user_id)
            if first_level:
                wa.on_submit(
                    module_code="sale_bill",
                    doc_no=bill.sale_bill_no,
                    uuid=str(bill.sale_bill_uuid),
                    project_code=bill.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=bill.id,
                )
        except Exception:
            pass

        return res("Sale bill submitted", {
            "id":             bill.id,
            "workflowStatus": bill.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 8. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_sale_bill(bill_id, approved_by, comments=None):
    try:
        bill = SaleBillMaster.query.get(bill_id)
        if not bill:
            return res("Sale bill not found", [], 404)
        if not bill.workflow_status.startswith("Pending"):
            return res("Sale bill is not pending approval", [], 400)

        allowed = is_current_approver(bill.project_code, _MODULE, bill.current_level, approved_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        gap = get_gap_level(bill.project_code, _MODULE, bill.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(bill.project_code, _MODULE, bill.current_level)

        if next_level:
            create_history(
                project_code=bill.project_code, module_code=_MODULE,
                record_id=bill.id, level_no=bill.current_level,
                action="APPROVE", action_by=approved_by, comments=comments,
            )
            bill.current_level   = next_level.level_no
            bill.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code=bill.project_code, module_code=_MODULE,
                record_id=bill.id, level_no=bill.current_level,
                action="FINAL_APPROVE", action_by=approved_by, comments=comments,
            )
            bill.workflow_status   = "Approved"
            bill.locked            = True
            bill.approved_by       = approved_by
            bill.final_approved_at = datetime.utcnow()

        bill.updated_by = approved_by
        bill.updated_at = datetime.utcnow()

        if bill.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting import post_or_error
            err = post_or_error("sale_bill", bill.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            if next_level:
                wa.on_approve(
                    module_code="sale_bill",
                    doc_no=bill.sale_bill_no,
                    uuid=str(bill.sale_bill_uuid),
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
                    module_code="sale_bill",
                    doc_no=bill.sale_bill_no,
                    uuid=str(bill.sale_bill_uuid),
                    project_code=bill.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=bill.id,
                )
        except Exception:
            pass

        return res("Sale bill approved", {
            "id":             bill.id,
            "workflowStatus": bill.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 9. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_sale_bill(bill_id, reback_by, comments=None):
    try:
        bill = SaleBillMaster.query.get(bill_id)
        if not bill:
            return res("Sale bill not found", [], 404)
        if not bill.workflow_status.startswith("Pending"):
            return res("Sale bill is not pending", [], 400)
        if not comments:
            return res("Comments required for reback", [], 400)

        allowed = is_current_approver(bill.project_code, _MODULE, bill.current_level, reback_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        bill.workflow_status    = "Reback"
        bill.locked             = False
        bill.correction_sent_at = datetime.utcnow()
        bill.updated_by         = reback_by
        bill.updated_at         = datetime.utcnow()

        create_history(
            project_code=bill.project_code, module_code=_MODULE,
            record_id=bill.id, level_no=bill.current_level,
            action="REBACK", action_by=reback_by, comments=comments,
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(bill.created_by)
            wa.on_reback(
                module_code="sale_bill",
                doc_no=bill.sale_bill_no,
                uuid=str(bill.sale_bill_uuid),
                project_code=bill.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=bill.id,
            )
        except Exception:
            pass

        return res("Sale bill sent for correction", {
            "id":             bill.id,
            "workflowStatus": bill.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 10. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_sale_bill(bill_id, rejected_by, comments=None):
    try:
        bill = SaleBillMaster.query.get(bill_id)
        if not bill:
            return res("Sale bill not found", [], 404)
        if not bill.workflow_status.startswith("Pending"):
            return res("Sale bill is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)

        allowed = is_current_approver(bill.project_code, _MODULE, bill.current_level, rejected_by)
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
            project_code=bill.project_code, module_code=_MODULE,
            record_id=bill.id, level_no=bill.current_level,
            action="REJECT", action_by=rejected_by, comments=comments,
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(bill.created_by)
            wa.on_reject(
                module_code="sale_bill",
                doc_no=bill.sale_bill_no,
                uuid=str(bill.sale_bill_uuid),
                project_code=bill.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=bill.id,
            )
        except Exception:
            pass

        return res("Sale bill rejected", {
            "id":             bill.id,
            "workflowStatus": bill.workflow_status,
        }, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 11. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_sale_bill_history(bill_id):
    try:
        bill = SaleBillMaster.query.get(bill_id)
        if not bill:
            return res("Sale bill not found", [], 404)

        rows = get_history(_MODULE, bill.id)

        history = [
            {
                "id":        r.id,
                "action":    r.action,
                "level":     r.level_no,
                "comments":  r.comments,
                "actionBy":  r.user.username if r.user else None,
                "createdAt": (
                    r.created_at.strftime("%Y-%m-%d %H:%M:%S")
                    if r.created_at else None
                ),
            }
            for r in rows
        ]

        steps = get_approval_steps(bill.project_code, _MODULE, bill, rows)

        return res("History fetched", {
            "workflowStatus": bill.workflow_status,
            "currentLevel":   bill.current_level,
            "approvalSteps":  steps,
            "history":        history,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 12. MY APPROVAL STATUS
# ══════════════════════════════════════════════════════════════════

def get_sale_bill_my_approval_status(bill_id, user_id):
    try:
        bill = SaleBillMaster.query.get(bill_id)
        if not bill:
            return res("Sale bill not found", [], 404)
        data = get_my_approval_status(bill.project_code, _MODULE, bill, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 13. UUID LOOKUP (public)
# ══════════════════════════════════════════════════════════════════

def get_sale_bill_by_uuid(sale_bill_uuid):
    try:
        bill = SaleBillMaster.query.filter_by(sale_bill_uuid=sale_bill_uuid).first()
        if not bill:
            return res("Sale bill not found", [], 404)
        return res("Sale bill details fetched", _build_detail_payload(bill), 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def delete_sale_bill(bill_id):
    try:
        bill = SaleBillMaster.query.get(bill_id)
        if not bill:
            return res("Sale Bill not found", [], 404)
        if bill.locked:
            return res("Only draft Sale Bill can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("SaleBillMaster", bill_id)
        if not can_delete:
            return res(msg, [], 400)
        SaleBillGst.query.filter_by(sale_bill_id=bill.id).delete()
        SaleBillItem.query.filter_by(sale_bill_id=bill.id).delete()
        db.session.delete(bill)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("SALE_BILL", bill_id)
        return res("Sale Bill deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)
