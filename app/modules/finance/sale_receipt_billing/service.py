from decimal import Decimal, InvalidOperation
from sqlalchemy import func
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime, date
import uuid as _uuid

from app.models.saleReceiptBilling import SaleReceiptBillingMaster, SaleReceiptItem, SaleReceiptGst
from app.models.saleReceipt import SaleReceiptMaster
from app.models.saleBill import SaleBillMaster, SaleBillGst, SaleBillItem
from app.models.billingMaster import BillingMaster
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.item import Item
from app.models.cc_code import CCCode
from app.response import res
from app.utils.date_utils import parse_entry_date
from app.modules.finance.sale_receipt_billing.open_amounts import d2, open_invoices, save_problem, take_off_rows
from app.utils.date_utils import parse_date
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

_MODULE = "receipt"


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _resolve_output_gst_ccs():
    """Look up dedicated Output GST CC codes in one query."""
    ccs = CCCode.query.filter(
        CCCode.gst_account_type.in_(["OUTPUT_SGST", "OUTPUT_CGST", "OUTPUT_IGST"])
    ).all()
    result = {}
    for cc in ccs:
        gst_type = cc.gst_account_type.replace("OUTPUT_", "")
        result[gst_type] = (cc.cc_code, cc.cc_name)
    if len(result) < 3:
        for gst_type in ("SGST", "CGST", "IGST"):
            if gst_type not in result:
                cc = CCCode.query.filter(CCCode.cc_name.ilike(f"%Output%{gst_type}%")).first()
                if cc:
                    result[gst_type] = (cc.cc_code, cc.cc_name)
    return result


def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _generate_srb_no():
    last = (
        db.session.query(SaleReceiptBillingMaster.srb_no)
        .order_by(SaleReceiptBillingMaster.id.desc())
        .with_for_update()
        .first()
    )
    num = 0
    if last:
        try:
            num = int(last[0])
        except Exception:
            num = 0
    return str(num + 1).zfill(3)


def _group_by_cc(billing_items):
    """Group BillingItem rows by CC Code, summing basic amounts."""
    item_codes = [i.item_code for i in billing_items if i.item_code]
    item_map   = {}
    cc_map     = {}

    if item_codes:
        item_objs = Item.query.filter(Item.item_code.in_(item_codes)).all()
        item_map  = {i.item_code: i for i in item_objs}
        cc_ids    = list({i.cc_code_id for i in item_objs if i.cc_code_id})
        if cc_ids:
            cc_objs = CCCode.query.filter(CCCode.id.in_(cc_ids)).all()
            cc_map  = {c.id: c for c in cc_objs}

    groups = {}
    order  = []

    for bi in billing_items:
        item  = item_map.get(bi.item_code)
        cc_id = item.cc_code_id if item else None
        cc    = cc_map.get(cc_id) if cc_id else None
        key   = cc_id or "none"

        if key not in groups:
            groups[key] = {
                "ccCode":      cc.cc_code if cc else None,
                "ccName":      cc.cc_name if cc else "Uncategorized",
                "basicAmount": Decimal('0'),
            }
            order.append(key)

        groups[key]["basicAmount"] += Decimal(str(bi.amount or 0))

    return [
        {
            "slNo":        idx + 1,
            "ccCode":      groups[k]["ccCode"],
            "ccName":      groups[k]["ccName"],
            "basicAmount": float(groups[k]["basicAmount"]),
        }
        for idx, k in enumerate(order)
    ]


def _srb_items_with_desc(srb):
    # Build cc_code → description map from the original sale bill
    cc_desc = {}
    if srb.invoice_no and srb.project_code:
        bill = SaleBillMaster.query.filter_by(
            sale_bill_no=srb.invoice_no, project_code=srb.project_code
        ).first()
        if bill:
            for bi in bill.items:
                cc = bi.cc_code or "GENERAL"
                if cc not in cc_desc:
                    cc_desc[cc] = bi.description
    return [
        {
            "id":             i.id,
            "slNo":           i.sl_no,
            "ccCode":         i.cc_code,
            "ccName":         i.cc_name,
            "description":    cc_desc.get(i.cc_code or "GENERAL"),
            "bookedAmount":   float(i.booked_amount   or 0),
            "receivedAmount": float(i.received_amount or 0),
            "balanceAmount":  float(i.balance_amount  or 0),
            "currentAmount":  float(i.current_amount  or 0),
        }
        for i in srb.items
    ]


def _build_srb_payload(srb):
    # Payment account from parent receipt (single FK access — no N+1)
    receipt = srb.receipt
    mode_upper = (receipt.payment_mode or "").upper() if receipt else ""
    if receipt and mode_upper == "BANK" and receipt.bank_account:
        ac = receipt.bank_account
        label = ac.bank_name or ac.bank_holder_name or ""
        payment_ac_name = f"{label} ({ac.bank_account_number})" if ac.bank_account_number else label
        payment_ac_code = ac.bank_code or "BANK"
    elif receipt and mode_upper == "CASH" and receipt.cash_account:
        ac = receipt.cash_account
        label = ac.bank_name or ac.bank_holder_name or ""
        payment_ac_name = f"{label} ({ac.bank_account_number})" if ac.bank_account_number else label
        payment_ac_code = ac.bank_code or "CASH"
    else:
        payment_ac_name = receipt.payment_mode if receipt else None
        payment_ac_code = receipt.payment_mode if receipt else None

    debtor_name = srb.og_so.debtor.ledger_name if srb.og_so and srb.og_so.debtor else None

    return {
        "id":                   srb.id,
        "srbNo":                srb.srb_no,
        "srbDate":              _fmt_date(srb.srb_date),
        "srbUuid":              srb.srb_uuid,
        "receiptId":            srb.receipt_id,
        "debtorName":           debtor_name,
        "erpDocNumber":        srb.erp_no,
        "ogSaleOrderId":        srb.og_sale_order_id,
        "saleOrderDate":        _fmt_date(srb.sale_order_date),
        "certifiedBillId":      srb.certified_bill_id,
        "certifiedBillNo":      srb.bill_abstract_no,
        "certifiedBillDate":    _fmt_date(srb.bill_abstract_date),
        "projectCode":          srb.project_code,
        "invoiceNo":            srb.invoice_no,
        "paymentAccountName":   payment_ac_name,
        "paymentAccountCode":   payment_ac_code,
        "invoiceDate":        _fmt_date(srb.invoice_date),
        "billToAddress":      srb.bill_to_address,
        "shipToAddress":      srb.ship_to_address,
        "basicAmount":        float(srb.basic_amount         or 0),
        "gstAmount":          float(srb.gst_amount           or 0),
        "discount":           float(srb.discount             or 0),
        "roundOff":           float(srb.round_off            or 0),
        "totalInvoiceAmount": float(srb.total_invoice_amount or 0),
        "workflowStatus":     srb.workflow_status,
        "currentLevel":       srb.current_level,
        "locked":             srb.locked,
        "createdBy":          srb.creator.username   if srb.creator   else None,
        "createdAt":          _fmt_date(srb.created_at),
        "submittedBy":        srb.submitter.username if srb.submitter else None,
        "submittedAt":        _fmt_date(srb.submitted_at),
        "approvedBy":         srb.approver.username  if srb.approver  else None,
        "finalApprovedAt":    _fmt_date(srb.final_approved_at),
        "rejectedBy":         srb.rejector.username  if srb.rejector  else None,
        "rejectedAt":         _fmt_date(srb.rejected_at),
        "items": _srb_items_with_desc(srb),
        "gstLines": [
            {
                "id":             g.id,
                "gstType":        g.gst_type,
                "ccCode":         g.cc_code,
                "ccName":         g.cc_name,
                "percent":        float(g.percent         or 0),
                "bookedAmount":   float(g.booked_amount   or 0),
                "receivedAmount": float(g.received_amount or 0),
                "balanceAmount":  float(g.balance_amount  or 0),
                "currentAmount":  float(g.current_amount  or 0),
                "isSelected":     g.is_selected,
            }
            for g in srb.gst_lines
        ],
    }


# ══════════════════════════════════════════════════════════════════
# 0. AVAILABLE INVOICES  (single picker API — returns all approved
#    sale invoices with their receipt-usage status)
# ══════════════════════════════════════════════════════════════════

def get_available_invoices(params):
    """
    Return Approved sale invoices with balance remaining to receive.
    Status:
      Free    — no receipt exists yet
      Partial — partially received (balance > 0)
      Draft   — a Draft SRB is in progress (disable selection)
      Full    — fully received (balance ≤ 0, skipped entirely)
    """
    try:
        project_code = (params.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)

        # received / credit notes / still due per invoice — see open_amounts.py
        rows  = sorted(open_invoices(project_code), key=lambda r: -r[0].id)
        bills = [r[0] for r in rows]
        draft_invoices = {no for (no,) in db.session.query(SaleReceiptBillingMaster.invoice_no).filter(
            SaleReceiptBillingMaster.project_code    == project_code,
            SaleReceiptBillingMaster.workflow_status == "Draft",
        )}
        sale_orders = {so.id: so for so in OgSaleOrderMaster.query
                       .options(selectinload(OgSaleOrderMaster.debtor))
                       .filter(OgSaleOrderMaster.id.in_({b.sale_order_id for b in bills if b.sale_order_id}))}

        result = []
        for bill, received, credit_note, journals, balance in rows:
            booked = Decimal(str(bill.total_invoice_amount or 0))

            # Fully received — skip
            if booked > 0 and balance <= 0:
                continue

            # Draft SRB in progress — show but disable
            if bill.sale_bill_no in draft_invoices:
                receipt_status = "Draft"
            elif received > 0:
                receipt_status = "Partial"
            else:
                receipt_status = "Free"

            customer_order_no = None
            sale_order_date   = None
            debtor_name       = None
            if bill.sale_order_id:
                so = sale_orders.get(bill.sale_order_id)
                if so:
                    customer_order_no = so.order_no
                    sale_order_date   = _fmt_date(so.og_sale_order_date)
                    if so.debtor:
                        debtor_name = so.debtor.ledger_name

            result.append({
                "id":               bill.id,
                "saleBillNo":       bill.sale_bill_no,
                "invoiceDate":      _fmt_date(bill.invoice_date),
                "saleOrderNo":      bill.sale_order_no,
                "customerOrderNo":  customer_order_no,
                "saleOrderDate":    sale_order_date,
                "debtorName":       debtor_name,
                "bookedAmount":     float(booked),
                "receivedAmount":   float(received),
                "creditNoteAmount": float(credit_note),
                "journalAmount":    float(journals),
                "balanceAmount":    float(balance),
                "totalInvoiceAmount": float(bill.total_invoice_amount or 0),
                "receiptStatus":    receipt_status,
            })

        return res("Available invoices fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 1. INVOICE LOOKUP  (by sale_bill_no → auto-fill child billing form)
# ══════════════════════════════════════════════════════════════════

def _invoice_details(sale_bill, project_code):
    """Booked / received / balance of an approved invoice, row by row."""
    invoice_no = sale_bill.sale_bill_no
    og_so = sale_bill.og_so

    # ── BASIC items (from SaleBillItem, grouped by CC code) ───
    cc_map = {}
    for item in sale_bill.items:
        cc = item.cc_code or "GENERAL"
        if cc not in cc_map:
            cc_map[cc] = {"ccName": item.cc_name or "General", "description": item.description, "basicAmount": Decimal("0")}
        cc_map[cc]["basicAmount"] += Decimal(str(item.basic_amount or 0))

    result_items = []
    for sl_no, (cc_code, g) in enumerate(cc_map.items(), 1):
        booked = g["basicAmount"]
        received = Decimal(str(
            db.session.query(func.sum(SaleReceiptItem.current_amount))
            .join(SaleReceiptBillingMaster, SaleReceiptBillingMaster.id == SaleReceiptItem.receipt_id)
            .filter(
                SaleReceiptBillingMaster.invoice_no    == invoice_no,
                SaleReceiptBillingMaster.project_code  == project_code,
                SaleReceiptBillingMaster.workflow_status.notin_(("Rejected", "Cancelled")),
                SaleReceiptItem.cc_code                == cc_code,
            )
            .scalar() or 0
        ))
        result_items.append({
            "slNo":           sl_no,
            "ccCode":         cc_code,
            "ccName":         g["ccName"],
            "description":    g.get("description"),
            "bookedAmount":   float(booked),
            "receivedAmount": float(received),
            "balanceAmount":  float(booked - received),
            "currentAmount":  0,
        })

    # ── GST lines (from SaleBillGst) ──────────────────────────
    result_gst = []
    for row in sale_bill.gst_lines:
        booked_gst = Decimal(str(row.gst_amount or 0))
        received_gst = Decimal(str(
            db.session.query(func.sum(SaleReceiptGst.current_amount))
            .join(SaleReceiptBillingMaster, SaleReceiptBillingMaster.id == SaleReceiptGst.receipt_id)
            .filter(
                SaleReceiptBillingMaster.invoice_no    == invoice_no,
                SaleReceiptBillingMaster.project_code  == project_code,
                SaleReceiptBillingMaster.workflow_status.notin_(("Rejected", "Cancelled")),
                SaleReceiptGst.gst_type               == row.gst_type,
            )
            .scalar() or 0
        ))
        result_gst.append({
            "gstType":        row.gst_type,
            "ccCode":         row.cc_code or "",
            "ccName":         row.cc_name or "",
            "percent":        float(row.percent or 0),
            "bookedAmount":   float(booked_gst),
            "receivedAmount": float(received_gst),
            "balanceAmount":  float(booked_gst - received_gst),
            "currentAmount":  0,
            "isSelected":     bool(row.is_selected),
        })

    if not result_gst:
        output_ccs = _resolve_output_gst_ccs()
        igst_cc, igst_name = output_ccs.get("IGST", ("IGST", "Output-IGST"))
        cgst_cc, cgst_name = output_ccs.get("CGST", ("CGST", "Output-CGST"))
        sgst_cc, sgst_name = output_ccs.get("SGST", ("SGST", "Output-SGST"))
        for gst_type, cc_code, cc_name in [
            ("IGST", igst_cc, igst_name),
            ("CGST", cgst_cc, cgst_name),
            ("SGST", sgst_cc, sgst_name),
        ]:
            result_gst.append({
                "gstType": gst_type, "ccCode": cc_code, "ccName": cc_name,
                "percent": 0, "bookedAmount": 0, "receivedAmount": 0,
                "balanceAmount": 0, "currentAmount": 0, "isSelected": False,
            })

    # ── Distribute invoice discount proportionally across basic items ──
    invoice_discount = Decimal(str(sale_bill.discount or 0))
    if invoice_discount > 0 and result_items:
        raw_basic_total = sum(Decimal(str(it["bookedAmount"])) for it in result_items)
        if raw_basic_total > 0:
            running = Decimal("0")
            for it in result_items[:-1]:
                share = (Decimal(str(it["bookedAmount"])) * invoice_discount / raw_basic_total).quantize(Decimal("0.01"))
                it["bookedAmount"] = float(Decimal(str(it["bookedAmount"])) - share)
                it["balanceAmount"] = float(Decimal(str(it["bookedAmount"])) - Decimal(str(it["receivedAmount"])))
                running += share
            last = result_items[-1]
            last_share = invoice_discount - running
            last["bookedAmount"] = float(Decimal(str(last["bookedAmount"])) - last_share)
            last["balanceAmount"] = float(Decimal(str(last["bookedAmount"])) - Decimal(str(last["receivedAmount"])))

    take_off_rows(sale_bill, result_items, result_gst, project_code)

    debtor_name = og_so.debtor.ledger_name if og_so and og_so.debtor else None

    return {
        "invoiceNo":         sale_bill.sale_bill_no,
        "invoiceDate":       _fmt_date(sale_bill.invoice_date),
        "billToAddress":     sale_bill.bill_to_address,
        "shipToAddress":     sale_bill.ship_to_address,
        "certifiedBillNo":   sale_bill.certified_bill_no or sale_bill.bill_abstract_no or "",
        "certifiedBillDate": _fmt_date(sale_bill.reference_date),
        "certifiedBillId":   sale_bill.certified_bill_id,
        "ogSaleOrderNo":     sale_bill.sale_order_no or (og_so.og_sale_order_erp_no if og_so else None),
        "ogSaleOrderId":     sale_bill.sale_order_id,
        "saleOrderDate":     _fmt_date(og_so.og_sale_order_date) if og_so else None,
        "debtorName":        debtor_name,
        "discount":          float(sale_bill.discount or 0),
        "roundOff":          float(sale_bill.round_off or 0),
        "totalInvoiceAmount": float(sale_bill.total_invoice_amount or 0),
        "items":             result_items,
        "gstLines":          result_gst,
    }


def get_details_by_invoice_no(data):
    """
    Given an Approved sale bill's invoice number, return the sale bill's own
    items/GST lines with booked/received/balance figures — ready to pre-fill
    a new child billing form.  No dependency on BillingMaster.
    """
    try:
        invoice_no   = (data.get("invoiceNo")   or "").strip()
        project_code = (data.get("projectCode") or "").strip()

        if not invoice_no:
            return res("invoiceNo required", [], 400)
        if not project_code:
            return res("projectCode required", [], 400)

        sale_bill = SaleBillMaster.query.filter_by(
            sale_bill_no    = invoice_no,
            project_code    = project_code,
            workflow_status = "Approved",
        ).first()

        if not sale_bill:
            return res("Approved sale bill not found for this invoice number", [], 404)

        return res("Invoice details fetched", _invoice_details(sale_bill, project_code), 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. CREATE CHILD BILLING
# ══════════════════════════════════════════════════════════════════

def _add_srb(parent, sale_bill, data, user_id):
    """A new Draft billing of `parent` on `sale_bill` (not committed). ValueError says why it can't be."""
    project_code, invoice_no = parent.project_code, sale_bill.sale_bill_no
    items = data.get("items", [])
    if not items:
        raise ValueError("At least one BASIC item required")

    gst_lines = data.get("gstLines", [])

    basic_total = sum(Decimal(str(i.get("currentAmount") or 0)) for i in items)
    gst_total   = sum(
        Decimal(str(g.get("currentAmount") or 0))
        for g in gst_lines if g.get("isSelected")
    )
    discount  = Decimal(str(data.get("discount")  or 0))
    round_off = Decimal(str(data.get("roundOff")  or 0))
    total     = basic_total + gst_total - discount + round_off

    srb_no = _generate_srb_no()          # the number first, then the invoice: see utils/row_lock.py
    # locked: a credit note, journal or other receipt can't take the same balance meanwhile
    SaleBillMaster.query.filter_by(id=sale_bill.id).with_for_update().first()
    problem = save_problem(parent, project_code, invoice_no, basic_total + gst_total, total)
    if problem:
        raise ValueError(problem)

    og_so           = sale_bill.og_so
    sale_order_date = og_so.og_sale_order_date if og_so else None

    srb = SaleReceiptBillingMaster(
        srb_no             = srb_no,
        srb_uuid           = str(_uuid.uuid4()),
        srb_date           = parse_entry_date(data.get("srbDate"), "Date") if data.get("srbDate") else None,
        receipt_id         = parent.id,
        erp_no             = sale_bill.sale_order_no,
        og_sale_order_id   = sale_bill.sale_order_id,
        sale_order_date    = sale_order_date,
        certified_bill_id  = sale_bill.certified_bill_id,
        project_code       = project_code,
        invoice_no         = invoice_no,
        invoice_date       = parse_entry_date(data.get("invoiceDate"), "Invoice date"),
        bill_to_address    = data.get("billToAddress"),
        ship_to_address    = data.get("shipToAddress"),
        bill_abstract_no   = data.get("certifiedBillNo"),
        bill_abstract_date = parse_date(data.get("certifiedBillDate"), "certifiedBillDate") if data.get("certifiedBillDate") else None,
        basic_amount         = basic_total,
        gst_amount           = gst_total,
        discount             = discount,
        round_off            = round_off,
        total_invoice_amount = total,
        workflow_status      = "Draft",
        current_level        = 0,
        locked               = False,
        created_by           = user_id,
    )
    db.session.add(srb)
    db.session.flush()

    for idx, row in enumerate(items, start=1):
        db.session.add(SaleReceiptItem(
            receipt_id      = srb.id,
            sl_no           = row.get("slNo") or idx,
            cc_code         = row.get("ccCode"),
            cc_name         = row.get("ccName"),
            booked_amount   = Decimal(str(row.get("bookedAmount")   or 0)),
            received_amount = Decimal(str(row.get("receivedAmount") or 0)),
            balance_amount  = Decimal(str(row.get("balanceAmount")  or 0)),
            current_amount  = Decimal(str(row.get("currentAmount")  or 0)),
        ))

    for g in gst_lines:
        db.session.add(SaleReceiptGst(
            receipt_id      = srb.id,
            gst_type        = g.get("gstType"),
            cc_code         = g.get("ccCode"),
            cc_name         = g.get("ccName"),
            percent         = Decimal(str(g.get("percent")        or 0)),
            booked_amount   = Decimal(str(g.get("bookedAmount")   or 0)),
            received_amount = Decimal(str(g.get("receivedAmount") or 0)),
            balance_amount  = Decimal(str(g.get("balanceAmount")  or 0)),
            current_amount  = Decimal(str(g.get("currentAmount")  or 0)) if g.get("isSelected") else Decimal('0'),
            is_selected     = bool(g.get("isSelected")),
        ))
    db.session.flush()
    return srb


def create_srb(data, user_id):
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)

        allowed = is_creator(project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to create sale receipt billings", [], 403)

        receipt_id = data.get("receiptId")
        if not receipt_id:
            return res("receiptId required", [], 400)

        parent = SaleReceiptMaster.query.get(int(receipt_id))
        if not parent:
            return res("Parent receipt not found", [], 404)
        if parent.project_code != project_code:
            return res("Receipt does not belong to this project", [], 403)

        invoice_no = (data.get("invoiceNo") or "").strip()
        if not invoice_no:
            return res("invoiceNo required", [], 400)

        sale_bill = SaleBillMaster.query.filter_by(
            sale_bill_no    = invoice_no,
            project_code    = project_code,
            workflow_status = "Approved",
        ).first()
        if not sale_bill:
            return res("Approved sale bill not found for this invoice number", [], 404)

        srb = _add_srb(parent, sale_bill, data, user_id)
        db.session.commit()

        return res("Sale receipt billing created", {
            "id":      srb.id,
            "srbNo":   srb.srb_no,
            "srbUuid": srb.srb_uuid,
        }, 201)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4a. ONE RECEIPT AGAINST SEVERAL INVOICES
# ══════════════════════════════════════════════════════════════════

MAX_INVOICES = 50


def _amount(value, what):
    try:
        v = Decimal(str(value or 0))
        if not v.is_finite() or v < 0 or v != d2(v):
            raise InvalidOperation
    except InvalidOperation:
        raise ValueError(f"{what} is not a valid amount")
    return d2(v)


def _spread(rows, amount, what):
    """Put `amount` on the rows as currentAmount, in proportion to what is due on each."""
    due = [max(d2(r["balanceAmount"]), Decimal("0")) for r in rows]
    left, due_left = amount, sum(due, Decimal("0"))
    if left > due_left:
        raise ValueError(f"{what} {left:,.2f} is more than what is due ({due_left:,.2f})")
    for row, own in zip(rows, due):
        part = d2(left * own / due_left) if due_left else Decimal("0")
        row["currentAmount"] = str(part)
        left -= part
        due_left -= own


def create_many(data, user_id):
    """{projectCode, receiptId, srbDate, submit, lines: [{invoiceNo, basicAmount, gstAmount}]}
    One billing per invoice, all or none. The amounts may be a part of what is due."""
    try:
        project_code = (data.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)
        if not is_creator(project_code, _MODULE, user_id):
            return res("You are not authorized to create sale receipt billings", [], 403)

        lines = data.get("lines")
        if not isinstance(lines, list) or not lines or not all(isinstance(x, dict) for x in lines):
            return res("Tick at least one invoice", [], 400)
        if len(lines) > MAX_INVOICES:
            return res(f"Up to {MAX_INVOICES} invoices can be mapped at a time", [], 400)
        numbers = [str(x.get("invoiceNo") or "").strip() for x in lines]
        if len(set(numbers)) != len(numbers):
            return res("The same invoice is ticked twice", [], 400)
        srb_date = parse_entry_date(data.get("srbDate"), "Date")
        if not srb_date:
            return res("Date required", [], 400)

        try:
            receipt_id = int(data.get("receiptId"))
        except (TypeError, ValueError):
            return res("receiptId required", [], 400)
        # locked: two people mapping the same receipt take turns
        parent = SaleReceiptMaster.query.filter_by(id=receipt_id).with_for_update().first()
        if not parent:
            return res("Parent receipt not found", [], 404)
        if parent.project_code != project_code:
            return res("Receipt does not belong to this project", [], 403)

        made = []
        for number, line in zip(numbers, lines):
            try:
                sale_bill = SaleBillMaster.query.filter_by(
                    sale_bill_no=number, project_code=project_code, workflow_status="Approved").first()
                if not sale_bill:
                    raise ValueError("approved invoice not found")
                details = _invoice_details(sale_bill, project_code)
                _spread(details["items"], _amount(line.get("basicAmount"), "Basic amount"), "Basic amount")
                _spread([g for g in details["gstLines"] if g["isSelected"]],
                        _amount(line.get("gstAmount"), "GST amount"), "GST amount")
                srb = _add_srb(parent, sale_bill,
                               {**details, "srbDate": srb_date.isoformat(), "discount": 0, "roundOff": 0}, user_id)
                if data.get("submit") is True:
                    _submit(srb, user_id)
                made.append(srb)
            except ValueError as e:
                raise ValueError(f"Invoice {number or '(blank)'}: {e}")

        answer = [{"id": x.id, "srbNo": x.srb_no, "invoiceNo": x.invoice_no, "workflowStatus": x.workflow_status}
                  for x in made]
        db.session.commit()
        return res(f"{len(answer)} invoice{'' if len(answer) == 1 else 's'} mapped", answer, 201)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 4. LIST CHILD BILLINGS FOR A PARENT
# ══════════════════════════════════════════════════════════════════

def get_srb_list(data):
    try:
        receipt_id   = data.get("receiptId")
        project_code = data.get("projectCode")

        if not receipt_id:
            return res("receiptId required", [], 400)
        if not project_code:
            return res("projectCode required", [], 400)

        query = SaleReceiptBillingMaster.query.filter(
            SaleReceiptBillingMaster.receipt_id   == int(receipt_id),
            SaleReceiptBillingMaster.project_code == project_code,
        )

        if data.get("workflowStatus"):
            query = query.filter(
                SaleReceiptBillingMaster.workflow_status == data.get("workflowStatus")
            )

        rows = paginate_query(query.order_by(SaleReceiptBillingMaster.id.asc()))[0]

        result = [
            {
                "id":                 r.id,
                "srbNo":              r.srb_no,
                "erpDocNumber":      r.erp_no,
                "certifiedBillNo":    r.bill_abstract_no,
                "basicAmount":        float(r.basic_amount         or 0),
                "gstAmount":          float(r.gst_amount           or 0),
                "totalInvoiceAmount": float(r.total_invoice_amount or 0),
                "workflowStatus":     r.workflow_status,
                "createdBy":          r.creator.username if r.creator else None,
                "createdAt":          _fmt_date(r.created_at),
            }
            for r in rows
        ]

        return res("Sale receipt billing list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 5. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_srb_details(srb_id):
    try:
        srb = SaleReceiptBillingMaster.query.get(srb_id)
        if not srb:
            return res("Sale receipt billing not found", [], 404)
        return res("Sale receipt billing details fetched", _build_srb_payload(srb), 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 6. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_srb(srb_id, data, user_id):
    try:
        srb = locked(SaleReceiptBillingMaster, srb_id)
        if not srb:
            return res("Sale receipt billing not found", [], 404)
        if srb.locked:
            return res("Sale receipt billing is locked and cannot be edited", [], 400)
        if srb.workflow_status not in ("Draft", "Reback"):
            return res("Only Draft or Reback records can be edited", [], 400)

        allowed = is_creator(srb.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not authorized to edit this billing", [], 403)

        items = data.get("items", [])
        if not items:
            return res("At least one BASIC item required", [], 400)

        gst_lines = data.get("gstLines", [])

        if data.get("srbDate"):
            srb.srb_date = parse_entry_date(data.get("srbDate"), "Date")

        fields = [
            ("invoiceNo",       "invoice_no"),
            ("invoiceDate",     "invoice_date"),
            ("billToAddress",   "bill_to_address"),
            ("shipToAddress",   "ship_to_address"),
            ("certifiedBillNo", "bill_abstract_no"),
        ]
        for key, attr in fields:
            if data.get(key) is not None:
                setattr(srb, attr, data.get(key) or None)

        if data.get("certifiedBillDate"):
            srb.bill_abstract_date = parse_date(data.get("certifiedBillDate"), "certifiedBillDate")

        SaleReceiptItem.query.filter_by(receipt_id=srb.id).delete()
        SaleReceiptGst.query.filter_by(receipt_id=srb.id).delete()
        db.session.flush()

        basic_total = sum(Decimal(str(i.get("currentAmount") or 0)) for i in items)
        gst_total   = sum(
            Decimal(str(g.get("currentAmount") or 0))
            for g in gst_lines if g.get("isSelected")
        )
        discount  = Decimal(str(data.get("discount")  or 0))
        round_off = Decimal(str(data.get("roundOff")  or 0))

        problem = save_problem(srb.receipt, srb.project_code, srb.invoice_no, basic_total + gst_total,
                               basic_total + gst_total - discount + round_off, exclude_id=srb.id)
        if problem:
            db.session.rollback()
            return res(problem, [], 400)

        for idx, row in enumerate(items, start=1):
            db.session.add(SaleReceiptItem(
                receipt_id      = srb.id,
                sl_no           = row.get("slNo") or idx,
                cc_code         = row.get("ccCode"),
                cc_name         = row.get("ccName"),
                booked_amount   = Decimal(str(row.get("bookedAmount")   or 0)),
                received_amount = Decimal(str(row.get("receivedAmount") or 0)),
                balance_amount  = Decimal(str(row.get("balanceAmount")  or 0)),
                current_amount  = Decimal(str(row.get("currentAmount")  or 0)),
            ))

        for g in gst_lines:
            db.session.add(SaleReceiptGst(
                receipt_id      = srb.id,
                gst_type        = g.get("gstType"),
                cc_code         = g.get("ccCode"),
                cc_name         = g.get("ccName"),
                percent         = Decimal(str(g.get("percent")        or 0)),
                booked_amount   = Decimal(str(g.get("bookedAmount")   or 0)),
                received_amount = Decimal(str(g.get("receivedAmount") or 0)),
                balance_amount  = Decimal(str(g.get("balanceAmount")  or 0)),
                current_amount  = Decimal(str(g.get("currentAmount")  or 0)) if g.get("isSelected") else Decimal('0'),
                is_selected     = bool(g.get("isSelected")),
            ))

        srb.basic_amount         = basic_total
        srb.gst_amount           = gst_total
        srb.discount             = discount
        srb.round_off            = round_off
        srb.total_invoice_amount = basic_total + gst_total - discount + round_off

        if srb.workflow_status == "Reback":
            srb.correction_sent_at = None

        srb.updated_by = user_id
        srb.updated_at = datetime.utcnow()

        db.session.commit()
        return res("Sale receipt billing updated", {"id": srb.id, "srbNo": srb.srb_no}, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 7. SUBMIT
# ══════════════════════════════════════════════════════════════════

def _submit(srb, user_id):
    """Send for approval, or approve and post when the project has no approver (not committed)."""
    if not srb.items:
        raise ValueError("Sale receipt billing has no items")

    if srb.workflow_status == "Reback":
        srb.current_level = 0

    first_level = get_first_approver(srb.project_code, _MODULE)

    if not first_level:
        srb.workflow_status   = "Approved"
        srb.locked            = True
        srb.approved_by       = user_id
        srb.submitted_at      = datetime.utcnow()
        srb.final_approved_at = datetime.utcnow()
    else:
        srb.workflow_status = f"Pending_L{first_level.level_no}"
        srb.current_level   = first_level.level_no
        srb.locked          = True
        srb.submitted_at    = datetime.utcnow()

    create_history(
        project_code = srb.project_code,
        module_code  = _MODULE,
        record_id    = srb.id,
        level_no     = srb.current_level,
        action       = "SUBMIT",
        action_by    = user_id,
    )

    srb.submitted_by = user_id
    srb.updated_by   = user_id
    srb.updated_at   = datetime.utcnow()

    if srb.workflow_status == "Approved":
        db.session.flush()
        from app.modules.finance.accounting import post_or_error
        err = post_or_error("sale_receipt_billing", srb.id, user_id)
        if err:
            raise ValueError(err)


def submit_srb(srb_id, user_id):
    try:
        srb = locked(SaleReceiptBillingMaster, srb_id)
        if not srb:
            return res("Sale receipt billing not found", [], 404)
        if srb.workflow_status not in ("Draft", "Reback"):
            return res("Sale receipt billing already submitted", [], 400)
        _submit(srb, user_id)
        db.session.commit()

        return res("Sale receipt billing submitted", {
            "id":             srb.id,
            "workflowStatus": srb.workflow_status,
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

def approve_srb(srb_id, approved_by, comments=None):
    try:
        srb = locked(SaleReceiptBillingMaster, srb_id)
        if not srb:
            return res("Sale receipt billing not found", [], 404)
        if not srb.workflow_status.startswith("Pending"):
            return res("Sale receipt billing is not pending approval", [], 400)

        allowed = is_current_approver(srb.project_code, _MODULE, srb.current_level, approved_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        gap = get_gap_level(srb.project_code, _MODULE, srb.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(srb.project_code, _MODULE, srb.current_level)

        if next_level:
            create_history(
                project_code = srb.project_code, module_code = _MODULE,
                record_id    = srb.id, level_no = srb.current_level,
                action       = "APPROVE", action_by = approved_by, comments = comments,
            )
            srb.current_level   = next_level.level_no
            srb.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code = srb.project_code, module_code = _MODULE,
                record_id    = srb.id, level_no = srb.current_level,
                action       = "FINAL_APPROVE", action_by = approved_by, comments = comments,
            )
            srb.workflow_status   = "Approved"
            srb.locked            = True
            srb.approved_by       = approved_by
            srb.final_approved_at = datetime.utcnow()

        srb.updated_by = approved_by
        srb.updated_at = datetime.utcnow()

        if srb.workflow_status == "Approved":
            db.session.flush()
            from app.modules.finance.accounting import post_or_error
            err = post_or_error("sale_receipt_billing", srb.id, approved_by)
            if err:
                db.session.rollback()
                return res(err, [], 400)

        db.session.commit()

        return res("Sale receipt billing approved", {
            "id":             srb.id,
            "workflowStatus": srb.workflow_status,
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

def reback_srb(srb_id, reback_by, comments=None):
    try:
        srb = locked(SaleReceiptBillingMaster, srb_id)
        if not srb:
            return res("Sale receipt billing not found", [], 404)
        if not srb.workflow_status.startswith("Pending"):
            return res("Sale receipt billing is not pending", [], 400)
        if not comments:
            return res("Comments required for reback", [], 400)

        allowed = is_current_approver(srb.project_code, _MODULE, srb.current_level, reback_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        srb.workflow_status    = "Reback"
        srb.locked             = False
        srb.correction_sent_at = datetime.utcnow()
        srb.updated_by         = reback_by
        srb.updated_at         = datetime.utcnow()

        create_history(
            project_code = srb.project_code, module_code = _MODULE,
            record_id    = srb.id, level_no = srb.current_level,
            action       = "REBACK", action_by = reback_by, comments = comments,
        )

        db.session.commit()

        return res("Sale receipt billing sent for correction", {
            "id":             srb.id,
            "workflowStatus": srb.workflow_status,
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

def reject_srb(srb_id, rejected_by, comments=None):
    try:
        srb = locked(SaleReceiptBillingMaster, srb_id)
        if not srb:
            return res("Sale receipt billing not found", [], 404)
        if not srb.workflow_status.startswith("Pending"):
            return res("Sale receipt billing is not pending", [], 400)
        if not comments:
            return res("Comments required for rejection", [], 400)

        allowed = is_current_approver(srb.project_code, _MODULE, srb.current_level, rejected_by)
        if not allowed:
            return res("You are not the current approver", [], 403)

        srb.workflow_status = "Rejected"
        srb.locked          = True
        srb.rejected_at     = datetime.utcnow()
        srb.rejected_by     = rejected_by
        srb.status          = "Inactive"
        srb.updated_by      = rejected_by
        srb.updated_at      = datetime.utcnow()

        create_history(
            project_code = srb.project_code, module_code = _MODULE,
            record_id    = srb.id, level_no = srb.current_level,
            action       = "REJECT", action_by = rejected_by, comments = comments,
        )

        db.session.commit()

        return res("Sale receipt billing rejected", {
            "id":             srb.id,
            "workflowStatus": srb.workflow_status,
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

def get_srb_history(srb_id):
    try:
        srb = SaleReceiptBillingMaster.query.get(srb_id)
        if not srb:
            return res("Sale receipt billing not found", [], 404)

        rows = get_history(_MODULE, srb.id)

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

        steps = get_approval_steps(srb.project_code, _MODULE, srb, rows)

        return res("History fetched", {
            "workflowStatus": srb.workflow_status,
            "currentLevel":   srb.current_level,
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

def get_srb_my_approval_status(srb_id, user_id):
    try:
        srb = SaleReceiptBillingMaster.query.get(srb_id)
        if not srb:
            return res("Sale receipt billing not found", [], 404)
        data = get_my_approval_status(srb.project_code, _MODULE, srb, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 13. UUID LOOKUP (public)
# ══════════════════════════════════════════════════════════════════

def get_srb_by_uuid(srb_uuid):
    try:
        srb = SaleReceiptBillingMaster.query.filter_by(srb_uuid=srb_uuid).first()
        if not srb:
            return res("Sale receipt billing not found", [], 404)
        return res("Sale receipt billing details fetched", _build_srb_payload(srb), 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def delete_sale_receipt_billing(srb_id):
    try:
        srb = locked(SaleReceiptBillingMaster, srb_id)
        if not srb:
            return res("Sale Receipt Billing not found", [], 404)
        if srb.locked:
            return res("Only draft Sale Receipt Billing can be deleted", [], 400)
        from app.modules.finance.accounting.deletion_guard import check_posted_before_delete
        can_delete, msg = check_posted_before_delete("SaleReceiptBillingMaster", srb_id)
        if not can_delete:
            return res(msg, [], 400)
        SaleReceiptGst.query.filter_by(receipt_id=srb.id).delete()
        SaleReceiptItem.query.filter_by(receipt_id=srb.id).delete()
        db.session.delete(srb)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("SALE_RECEIPT_BILLING", srb_id)
        return res("Sale Receipt Billing deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def get_srb_list_by_project(params):
    """List all Sale Receipt Billings for a project (no receiptId required). Used for adjustment bill reference lookup."""
    try:
        project_code = (params.get("projectCode") or "").strip()
        if not project_code:
            return res("projectCode required", [], 400)

        query = SaleReceiptBillingMaster.query.filter(
            SaleReceiptBillingMaster.project_code == project_code,
        )

        if params.get("workflowStatus"):
            query = query.filter(
                SaleReceiptBillingMaster.workflow_status == params["workflowStatus"]
            )

        if params.get("search"):
            term = f"%{params['search']}%"
            query = query.filter(
                SaleReceiptBillingMaster.erp_no.ilike(term) |
                SaleReceiptBillingMaster.srb_no.ilike(term)
            )

        rows = paginate_query(query.order_by(SaleReceiptBillingMaster.id.desc()))[0]

        result = [
            {
                "id":                 r.id,
                "srbNo":              r.srb_no,
                "erpDocNumber":       r.erp_no,
                "certifiedBillNo":    r.bill_abstract_no,
                "basicAmount":        float(r.basic_amount         or 0),
                "gstAmount":          float(r.gst_amount           or 0),
                "totalInvoiceAmount": float(r.total_invoice_amount or 0),
                "workflowStatus":     r.workflow_status,
                "createdAt":          _fmt_date(r.created_at),
            }
            for r in rows
        ]

        return res("Sale receipt billing list fetched", result, 200)

    except Exception as e:
        return res(str(e), [], 500)
