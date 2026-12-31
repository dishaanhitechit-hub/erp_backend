# app/modules/suggestions/providers.py
"""
One function per suggestion context. Each takes (params, access) and returns
the dict described in common.py. Queries join header + line + vendor in one
statement and stop at `limit` rows; summaries use one aggregate query — no
per-row lookups.
"""

from datetime import date, timedelta

from sqlalchemy import and_, func, desc, or_

from app.extensions import db
from app.models.item import Item
from app.models.vendor import Vendor
from app.models.cc_code import CCCode
from app.models.indent_master import IndentMaster
from app.models.indent_item import IndentItem
from app.models.orderMaster import OrderMaster, OrderItem
from app.models.ORDER_projectwork import ProjectWorkOrderMaster, ProjectWorkOrderItem
from app.models.grnMaster import GrnMaster, GrnItem
from app.models.srnMaster import SrnMaster, SrnItem
from app.models.brbMaster import BrbMaster, BrbItem
from app.models.bvsMaster import BvsMaster, BvsItem
from app.models.bssMaster import BssMaster, BssItem
from app.models.brrMaster import BrrMaster
from app.models.stockLedger import StockLedger
from app.models.paymentVoucher import PaymentVoucherMaster, PaymentVoucherItem
from app.models.purchaseBill import PurchaseBillMaster, PurchaseBillItem
from app.models.pettyCashDocketVoucher import PettyCashDocketVoucher, PettyCashDocketVoucherDetail
from app.models.journalEntry import JournalEntryMaster, JournalEntryLine
from app.models.ogSaleOrder import OgSaleOrderMaster, OgSaleOrderItem, OgSaleOrderBoqItem
from app.models.billingMaster import BillingMaster, BillingItem, BillingBoqItem

from app.modules.suggestions.common import (
    alive, apply, project_condition, num, day, col, stat, section, rate_stats,
)

# Page codes guarding each document type — same codes as traceability/registry.py
# and middleware/project_guard.py.
P_INDENT = ("indent",)
P_ORDER = ("order",)
P_GRN = ("goods_received_note",)
P_SRN = ("service_received_note", "goods_received_note")
P_BILL = ("bill_receive_register",)
P_STOCK = ("stock", "goods_issue_note", "goods_received_note", "delivery_challan")
P_PAYMENT = ("payment",)
P_PURCHASE = ("purchases",)
P_PETTY = ("petty_cash",)
P_JOURNAL = ("journal",)
P_SALE_ORDER = ("sale_order", "og_sale_order")
P_CLIENT_BILL = ("sale_claim_bill", "sale_certified_bill", "billing")


def _item_subject(item_code):
    if not item_code:
        return None
    row = (db.session.query(Item.id, Item.item_code, Item.item_name, Item.unit_id)
           .filter(Item.item_code == item_code).first())
    if not row:
        return {"code": item_code, "name": None, "unit": None, "id": None}
    unit = None
    if row.unit_id:
        from app.models.unit import Unit
        unit = db.session.query(Unit.unit_name).filter(Unit.id == row.unit_id).scalar()
    return {"id": row.id, "code": row.item_code, "name": row.item_name, "unit": unit}


def _vendor_name(vendor_id):
    if not vendor_id:
        return None
    return db.session.query(Vendor.ledger_name).filter(Vendor.id == vendor_id).scalar()


def _need(value, what):
    if not value:
        raise ValueError(f"{what} is required")


# ═════════════════════════════════════════════════════════════════
# Purchase rate history (Material PO, Indent, Enquiry, GIN …)
# ═════════════════════════════════════════════════════════════════

RATE_COLUMNS = [
    col("docNo", "Order No"), col("date", "Date", "date"), col("project", "Project"),
    col("vendor", "Vendor"), col("qty", "Qty", "qty", "right"), col("rate", "Rate", "money", "right"),
    col("gstPercent", "GST %", "percent", "right"), col("amount", "Amount", "money", "right"),
]


def _rate_history(params, access, M, L, pages, doc_type, title, exclude_field="excludeId"):
    """Shared by material orders (order_items) and service orders (pw_order_items)."""
    _need(params.item_code, "itemCode")
    base_cond = [L.item_code == params.item_code, *alive(M)]
    proj = project_condition(M.project_code, access, pages, params)
    exclude = M.id != params.exclude_id if params.exclude_id else None
    vendor_cond = M.vendor_id == params.vendor_id if (params.vendor_only and params.vendor_id) else None

    q = (db.session.query(
            M.id, M.order_no, M.order_date, M.project_code, M.vendor_id,
            Vendor.ledger_name, L.qty, L.rate, L.gst_percent, L.amount)
         .join(L, L.order_id == M.id)
         .outerjoin(Vendor, Vendor.id == M.vendor_id))
    q = apply(q, *base_cond, proj, exclude, vendor_cond)
    rows = q.order_by(desc(M.order_date), desc(M.id)).limit(params.limit).all()

    agg = apply(db.session.query(func.count(L.id), func.min(L.rate), func.max(L.rate), func.avg(L.rate))
                .join(M, L.order_id == M.id), *base_cond, proj, exclude, vendor_cond).first()

    vendor_last = None
    if params.vendor_id and not params.vendor_only:
        vendor_last = apply(db.session.query(L.rate).join(M, L.order_id == M.id),
                            *base_cond, proj, exclude, M.vendor_id == params.vendor_id) \
            .order_by(desc(M.order_date), desc(M.id)).limit(1).scalar()

    data = [{
        "docType": doc_type, "docId": r.id, "docNo": r.order_no, "date": day(r.order_date),
        "project": r.project_code, "vendorId": r.vendor_id, "vendor": r.ledger_name,
        "qty": num(r.qty), "rate": num(r.rate), "gstPercent": num(r.gst_percent), "amount": num(r.amount),
    } for r in rows]

    return {
        "title": title,
        "subject": _item_subject(params.item_code),
        "compareKey": "rate",
        "stats": rate_stats(agg, data[0]["rate"] if data else None, vendor_last),
        "sections": [section("orders", f"Last {params.limit} approved orders", RATE_COLUMNS, data)],
        "filters": ["scope", "vendorOnly"],
    }


def item_purchase(params, access):
    return _rate_history(params, access, OrderMaster, OrderItem, P_ORDER, "ORDER", "Purchase rate history")


def item_work_order(params, access):
    return _rate_history(params, access, ProjectWorkOrderMaster, ProjectWorkOrderItem, P_ORDER,
                         "PW_ORDER", "Service / work order rate history")


# ═════════════════════════════════════════════════════════════════
# Indent: earlier indents of the item + last purchase rates
# ═════════════════════════════════════════════════════════════════

def item_indent(params, access):
    _need(params.item_code, "itemCode")
    proj = project_condition(IndentMaster.project_code, access, P_INDENT, params)
    exclude = IndentMaster.id != params.exclude_id if params.exclude_id else None
    rows = apply(
        db.session.query(IndentMaster.id, IndentMaster.indent_no, IndentMaster.indent_date,
                         IndentMaster.project_code, IndentMaster.order_status,
                         IndentItem.qty, IndentItem.location)
        .join(IndentItem, IndentItem.indent_id == IndentMaster.id),
        IndentItem.item_code == params.item_code, *alive(IndentMaster), proj, exclude,
    ).order_by(desc(IndentMaster.indent_date), desc(IndentMaster.id)).limit(params.limit).all()

    indents = [{
        "docType": "INDENT", "docId": r.id, "docNo": r.indent_no, "date": day(r.indent_date),
        "project": r.project_code, "qty": num(r.qty), "location": r.location, "orderStatus": r.order_status,
    } for r in rows]

    # purchase rates are the useful number for an indent — reuse the PO provider,
    # but don't exclude by indent id (it's a different document type)
    params_po = _copy(params, exclude_id=None)
    po = item_purchase(params_po, access)
    stock = _stock_balance(params, access)

    stats = po["stats"][:]
    stats.append(stat("stock", "Stock in hand", stock["total"], "qty"))
    return {
        "title": "Indent history",
        "subject": po["subject"],
        "compareKey": "qty",
        "stats": stats,
        "sections": [
            section("indents", f"Last {params.limit} approved indents of this item", [
                col("docNo", "Indent No"), col("date", "Date", "date"), col("project", "Project"),
                col("qty", "Qty", "qty", "right"), col("location", "Location"), col("orderStatus", "Order status"),
            ], indents),
            {**po["sections"][0], "key": "orders", "title": "Last purchase orders (rates)"},
            section("stock", "Stock in hand by location", STOCK_COLUMNS, stock["rows"],
                    "No stock of this item in your projects."),
        ],
        "filters": ["scope"],
    }


def _copy(params, **changes):
    import copy
    p = copy.copy(params)
    for k, v in changes.items():
        setattr(p, k, v)
    return p


# ═════════════════════════════════════════════════════════════════
# Enquiry: who supplied this before, at what rate
# ═════════════════════════════════════════════════════════════════

def item_enquiry(params, access):
    po = item_purchase(_copy(params, exclude_id=None, vendor_only=False), access)
    _need(params.item_code, "itemCode")
    proj = project_condition(OrderMaster.project_code, access, P_ORDER, params)
    vendors = apply(
        db.session.query(OrderMaster.vendor_id, Vendor.ledger_name,
                         func.count(OrderItem.id), func.min(OrderItem.rate),
                         func.max(OrderMaster.order_date))
        .join(OrderItem, OrderItem.order_id == OrderMaster.id)
        .join(Vendor, Vendor.id == OrderMaster.vendor_id),
        OrderItem.item_code == params.item_code, *alive(OrderMaster), proj,
    ).group_by(OrderMaster.vendor_id, Vendor.ledger_name) \
        .order_by(desc(func.max(OrderMaster.order_date))).limit(params.limit).all()

    vrows = [{"vendorId": v[0], "vendor": v[1], "orders": int(v[2]), "bestRate": num(v[3]),
              "lastOrder": day(v[4])} for v in vendors]
    return {
        **po,
        "title": "Enquiry suggestions",
        "sections": [
            section("vendors", "Vendors who supplied this item", [
                col("vendor", "Vendor"), col("orders", "Orders", "count", "right"),
                col("bestRate", "Lowest rate", "money", "right"), col("lastOrder", "Last order", "date"),
            ], vrows),
            po["sections"][0],
        ],
        "filters": ["scope"],
    }


# ═════════════════════════════════════════════════════════════════
# GRN / SRN: what was ordered and already received on this order line
# ═════════════════════════════════════════════════════════════════

RECEIPT_COLUMNS = [
    col("docNo", "Receipt No"), col("date", "Date", "date"), col("challanNo", "Challan / Bill"),
    col("qty", "Received", "qty", "right"), col("location", "Store location"),
]


def po_line_receipts(params, access):
    line_id = params.int("orderItemId")
    _need(line_id, "orderItemId")
    head = (db.session.query(OrderItem, OrderMaster.order_no, OrderMaster.order_date, OrderMaster.project_code,
                             OrderMaster.vendor_id)
            .join(OrderMaster, OrderMaster.id == OrderItem.order_id)
            .filter(OrderItem.id == line_id).first())
    if not head or not access.can_view(P_GRN + P_ORDER, [head.project_code]):
        return _empty("Order line receipts", "You can't see this order line.")
    oi = head[0]

    exclude = GrnMaster.id != params.exclude_id if params.exclude_id else None
    rows = apply(
        db.session.query(GrnMaster.id, GrnMaster.grn_no, GrnMaster.grn_date, GrnMaster.challan_no,
                         GrnMaster.party_bill_no, GrnItem.current_received_qty, GrnItem.store_location)
        .join(GrnItem, GrnItem.grn_id == GrnMaster.id),
        GrnItem.order_item_id == line_id, *alive(GrnMaster), exclude,
    ).order_by(desc(GrnMaster.grn_date), desc(GrnMaster.id)).all()

    received = sum(num(r.current_received_qty) or 0 for r in rows)
    ordered = (num(oi.qty) or 0) + (num(oi.amend_qty) or 0)
    data = [{
        "docType": "GRN", "docId": r.id, "docNo": r.grn_no, "date": day(r.grn_date),
        "challanNo": r.challan_no or r.party_bill_no, "qty": num(r.current_received_qty),
        "location": r.store_location,
    } for r in rows[:params.limit]]

    return {
        "title": "Order line — received so far",
        "subject": {**(_item_subject(oi.item_code) or {}), "docNo": head.order_no},
        "compareKey": "qty",
        "stats": [
            stat("ordered", "Ordered qty", ordered, "qty"),
            stat("received", "Received (approved)", received, "qty"),
            stat("balance", "Balance", round(ordered - received, 3), "qty"),
            stat("rate", "PO rate", num(oi.rate)),
            stat("orderDate", "PO date", day(head.order_date), "text"),
        ],
        "sections": [section("receipts", f"Approved GRNs on PO {head.order_no}", RECEIPT_COLUMNS, data,
                             "Nothing received on this order line yet.")],
        "links": {"itemTrace": oi.indent_item_id, "vendor360": head.vendor_id},
    }


def pw_line_receipts(params, access):
    line_id = params.int("pwOrderItemId")
    _need(line_id, "pwOrderItemId")
    M, L = ProjectWorkOrderMaster, ProjectWorkOrderItem
    head = (db.session.query(L, M.order_no, M.order_date, M.project_code, M.vendor_id)
            .join(M, M.id == L.order_id).filter(L.id == line_id).first())
    if not head or not access.can_view(P_SRN + P_ORDER, [head.project_code]):
        return _empty("Work order line receipts", "You can't see this order line.")
    li = head[0]
    exclude = SrnMaster.id != params.exclude_id if params.exclude_id else None
    rows = apply(
        db.session.query(SrnMaster.id, SrnMaster.srn_no, SrnMaster.srn_date, SrnMaster.challan_no,
                         SrnMaster.party_bill_no, SrnItem.current_received_qty, SrnItem.store_location)
        .join(SrnItem, SrnItem.srn_id == SrnMaster.id),
        SrnItem.pw_order_item_id == line_id, *alive(SrnMaster), exclude,
    ).order_by(desc(SrnMaster.srn_date), desc(SrnMaster.id)).all()

    received = sum(num(r.current_received_qty) or 0 for r in rows)
    ordered = (num(li.qty) or 0) + (num(li.amend_qty) or 0)
    data = [{
        "docType": "SRN", "docId": r.id, "docNo": r.srn_no, "date": day(r.srn_date),
        "challanNo": r.challan_no or r.party_bill_no, "qty": num(r.current_received_qty),
        "location": r.store_location,
    } for r in rows[:params.limit]]
    return {
        "title": "Work order line — received so far",
        "subject": {**(_item_subject(li.item_code) or {}), "docNo": head.order_no},
        "compareKey": "qty",
        "stats": [
            stat("ordered", "Ordered qty", ordered, "qty"),
            stat("received", "Received (approved)", received, "qty"),
            stat("balance", "Balance", round(ordered - received, 3), "qty"),
            stat("rate", "Order rate", num(li.rate)),
        ],
        "sections": [section("receipts", f"Approved SRNs on {head.order_no}", RECEIPT_COLUMNS, data,
                             "Nothing received on this order line yet.")],
        "links": {"vendor360": head.vendor_id},
    }


# ═════════════════════════════════════════════════════════════════
# Vendor bills (BRB / BVS / BSS): PO rate vs earlier bills on the line
# ═════════════════════════════════════════════════════════════════

BILL_COLUMNS = [
    col("docNo", "Bill No"), col("date", "Date", "date"), col("partyBillNo", "Party bill"),
    col("qty", "Billed qty", "qty", "right"), col("rate", "Rate", "money", "right"),
    col("diff", "vs order rate", "money", "right"), col("amount", "Amount", "money", "right"),
]


def _bill_rows(q_parts, order_rate):
    rows = []
    for doc_type, q in q_parts:
        for r in q.all():
            rate = num(r.rate)
            rows.append({
                "docType": doc_type, "docId": r.id, "docNo": r.no, "date": day(r.dt),
                "partyBillNo": r.party_bill_no, "qty": num(r.billing_qty), "rate": rate,
                "diff": round(rate - order_rate, 2) if rate is not None and order_rate is not None else None,
                "amount": num(r.amount),
            })
    rows.sort(key=lambda x: (x["date"] or "", x["docId"]), reverse=True)
    return rows


def grn_line_billing(params, access):
    grn_item_id = params.int("grnItemId")
    srn_item_id = params.int("srnItemId")
    if not grn_item_id and not srn_item_id:
        raise ValueError("grnItemId or srnItemId is required")

    if grn_item_id:
        head = (db.session.query(GrnItem, GrnMaster.grn_no, GrnMaster.project_code, OrderItem.rate,
                                 OrderItem.item_code)
                .join(GrnMaster, GrnMaster.id == GrnItem.grn_id)
                .outerjoin(OrderItem, OrderItem.id == GrnItem.order_item_id)
                .filter(GrnItem.id == grn_item_id).first())
        received = num(head[0].current_received_qty) if head else None
        receipt_no = head.grn_no if head else None
    else:
        head = (db.session.query(SrnItem, SrnMaster.srn_no, SrnMaster.project_code, ProjectWorkOrderItem.rate,
                                 ProjectWorkOrderItem.item_code)
                .join(SrnMaster, SrnMaster.id == SrnItem.srn_id)
                .outerjoin(ProjectWorkOrderItem, ProjectWorkOrderItem.id == SrnItem.pw_order_item_id)
                .filter(SrnItem.id == srn_item_id).first())
        received = num(head[0].current_received_qty) if head else None
        receipt_no = head.srn_no if head else None

    if not head or not access.can_view(P_BILL, [head.project_code]):
        return _empty("Billing on this receipt line", "You can't see this receipt line.")
    order_rate = num(head.rate)

    parts = []
    if grn_item_id:
        parts.append(("BRB", _bill_query(BrbMaster, BrbItem, BrbItem.brb_id, "brb_no", "brb_date",
                                         BrbItem.grn_item_id == grn_item_id, params)))
        parts.append(("BVS", _bill_query(BvsMaster, BvsItem, BvsItem.bvs_id, "bvs_no", "bvs_date",
                                         BvsItem.grn_item_id == grn_item_id, params, party="party_bill_no")))
    else:
        parts.append(("BRB", _bill_query(BrbMaster, BrbItem, BrbItem.brb_id, "brb_no", "brb_date",
                                         BrbItem.srn_item_id == srn_item_id, params)))
        parts.append(("BSS", _bill_query(BssMaster, BssItem, BssItem.bss_id, "bss_no", "bss_date",
                                         BssItem.srn_item_id == srn_item_id, params, party="party_bill_no")))

    rows = _bill_rows(parts, order_rate)
    billed = sum(r["qty"] or 0 for r in rows)
    return {
        "title": "Billing on this receipt line",
        "subject": {**(_item_subject(head.item_code) or {}), "docNo": receipt_no},
        "compareKey": "rate",
        "stats": [
            stat("orderRate", "Order rate", order_rate),
            stat("received", "Received qty", received, "qty"),
            stat("billed", "Billed so far (approved)", billed, "qty"),
            stat("balance", "Left to bill", round((received or 0) - billed, 3), "qty"),
        ],
        "sections": [section("bills", "Approved bills on this line", BILL_COLUMNS, rows[:params.limit],
                             "No approved bill on this line yet.")],
    }


def _bill_query(M, L, fk, no, dt, match, params, party="party_bill_no"):
    # excludeId is the E-Reconcile bill (BRB) being edited — ids of BVS / BSS are another sequence
    exclude = M.id != params.exclude_id if (params.exclude_id and M is BrbMaster) else None
    party_col = getattr(M, party, None)
    return apply(
        db.session.query(M.id, getattr(M, no).label("no"), getattr(M, dt).label("dt"),
                         (party_col if party_col is not None else getattr(M, "party_bill_no")).label("party_bill_no"),
                         L.billing_qty, L.rate, L.amount)
        .join(L, fk == M.id),
        match, *alive(M), exclude,
    )


# ═════════════════════════════════════════════════════════════════
# Stock: balance per location, last movements, consumption
# ═════════════════════════════════════════════════════════════════

STOCK_COLUMNS = [
    col("project", "Project"), col("location", "Location"),
    col("qty", "In hand", "qty", "right"), col("value", "Value", "money", "right"),
]


def _stock_balance(params, access):
    if not params.item_code:
        return {"rows": [], "total": 0}
    proj = project_condition(StockLedger.project_code, access, P_STOCK, params)
    rows = apply(
        db.session.query(StockLedger.project_code, StockLedger.location_id,
                         func.sum(StockLedger.quantity), func.sum(StockLedger.amount)),
        StockLedger.item_code == params.item_code, proj,
    ).group_by(StockLedger.project_code, StockLedger.location_id).all()
    data = [{"project": r[0], "location": r[1] or "—", "qty": round(num(r[2]) or 0, 3), "value": num(r[3])}
            for r in rows if abs(num(r[2]) or 0) > 1e-9]
    data.sort(key=lambda x: (x["project"] or "", x["location"] or ""))
    return {"rows": data, "total": round(sum(r["qty"] for r in data), 3)}


def item_stock(params, access):
    _need(params.item_code, "itemCode")
    bal = _stock_balance(params, access)
    proj = project_condition(StockLedger.project_code, access, P_STOCK, params)

    moves = apply(
        db.session.query(StockLedger.transaction_date, StockLedger.source_type, StockLedger.project_code,
                         StockLedger.location_id, StockLedger.quantity, StockLedger.rate),
        StockLedger.item_code == params.item_code, proj,
    ).order_by(desc(StockLedger.transaction_date), desc(StockLedger.id)).limit(params.limit).all()

    since = date.today() - timedelta(days=90)
    out_qty = apply(
        db.session.query(func.coalesce(func.sum(StockLedger.quantity), 0)),
        StockLedger.item_code == params.item_code, proj,
        StockLedger.quantity < 0, StockLedger.transaction_date >= since,
        or_(StockLedger.is_reversal.is_(None), StockLedger.is_reversal.is_(False)),
    ).scalar()
    monthly = round(abs(num(out_qty) or 0) / 3, 3)

    mrows = [{
        "date": day(m.transaction_date), "type": m.source_type, "project": m.project_code,
        "location": m.location_id, "inQty": num(m.quantity) if (num(m.quantity) or 0) > 0 else None,
        "outQty": -num(m.quantity) if (num(m.quantity) or 0) < 0 else None, "rate": num(m.rate),
    } for m in moves]

    return {
        "title": "Stock & movements",
        "subject": _item_subject(params.item_code),
        "compareKey": "qty",
        "stats": [
            stat("stock", "Stock in hand", bal["total"], "qty"),
            stat("monthly", "Avg monthly issue (90 days)", monthly, "qty"),
            stat("cover", "Months of cover", round(bal["total"] / monthly, 1) if monthly else None, "text"),
        ],
        "sections": [
            section("stock", "In hand by location", STOCK_COLUMNS, bal["rows"], "No stock in your projects."),
            section("moves", f"Last {params.limit} movements", [
                col("date", "Date", "date"), col("type", "Source"), col("project", "Project"),
                col("location", "Location"), col("inQty", "In", "qty", "right"),
                col("outQty", "Out", "qty", "right"), col("rate", "Rate", "money", "right"),
            ], mrows, "No stock movement in your projects."),
        ],
        "filters": ["scope"],
    }


# ═════════════════════════════════════════════════════════════════
# Vendor: recent bills, payments, decisions on their orders
# ═════════════════════════════════════════════════════════════════

def vendor_summary(params, access):
    vid = params.vendor_id
    _need(vid, "vendorId")
    lim = params.limit

    bill_proj = project_condition(BrrMaster.project_code, access, P_BILL, params)
    bills = apply(
        db.session.query(BrrMaster.id, BrrMaster.brr_no, BrrMaster.brr_date, BrrMaster.project_code,
                         BrrMaster.party_bill_no, BrrMaster.total_amount),
        BrrMaster.vendor_id == vid, *alive(BrrMaster), bill_proj,
        BrrMaster.id != params.exclude_id if params.exclude_id else None,
    ).order_by(desc(BrrMaster.brr_date), desc(BrrMaster.id)).limit(lim).all()

    pay_proj = project_condition(PaymentVoucherMaster.project_code, access, P_PAYMENT, params)
    pays = apply(
        db.session.query(PaymentVoucherMaster.id, PaymentVoucherMaster.payment_vouch_no,
                         PaymentVoucherMaster.payment_date, PaymentVoucherMaster.project_code,
                         PaymentVoucherMaster.payment_mode, PaymentVoucherMaster.total_invoice_amount),
        PaymentVoucherMaster.vendor_id == vid, *alive(PaymentVoucherMaster), pay_proj,
    ).order_by(desc(PaymentVoucherMaster.payment_date), desc(PaymentVoucherMaster.id)).limit(lim).all()

    # how this vendor's orders fared in approval over the last 12 months
    ord_proj = project_condition(OrderMaster.project_code, access, P_ORDER, params)
    since = date.today() - timedelta(days=365)
    decisions = dict(apply(
        db.session.query(OrderMaster.workflow_status, func.count(OrderMaster.id)),
        OrderMaster.vendor_id == vid, OrderMaster.order_date >= since, ord_proj,
    ).group_by(OrderMaster.workflow_status).all())
    ord_value = apply(
        db.session.query(func.coalesce(func.sum(OrderMaster.total_amount), 0)),
        OrderMaster.vendor_id == vid, OrderMaster.order_date >= since, ord_proj, *alive(OrderMaster),
    ).scalar()

    return {
        "title": "Vendor history",
        "subject": {"code": None, "name": _vendor_name(vid), "id": vid},
        "stats": [
            stat("ordersApproved", "Orders approved (12 m)", int(decisions.get("Approved", 0)), "count"),
            stat("ordersRejected", "Rejected (12 m)", int(decisions.get("Rejected", 0)), "count"),
            stat("ordersReback", "Sent back (12 m)", int(decisions.get("Reback", 0)), "count"),
            stat("orderValue", "Approved order value (12 m)", num(ord_value)),
        ],
        "sections": [
            section("bills", f"Last {lim} approved bills (BRR)", [
                col("docNo", "BRR No"), col("date", "Date", "date"), col("project", "Project"),
                col("partyBillNo", "Party bill"), col("amount", "Amount", "money", "right"),
            ], [{"docType": "BRR", "docId": b.id, "docNo": b.brr_no, "date": day(b.brr_date),
                 "project": b.project_code, "partyBillNo": b.party_bill_no, "amount": num(b.total_amount)}
                for b in bills]),
            section("payments", f"Last {lim} approved payments", [
                col("docNo", "Voucher No"), col("date", "Date", "date"), col("project", "Project"),
                col("mode", "Mode"), col("amount", "Amount", "money", "right"),
            ], [{"docType": "PAYMENT_VOUCHER", "docId": p.id, "docNo": p.payment_vouch_no,
                 "date": day(p.payment_date), "project": p.project_code, "mode": p.payment_mode,
                 "amount": num(p.total_invoice_amount)} for p in pays]),
        ],
        "links": {"vendor360": vid},
        "filters": ["scope"],
    }


# ═════════════════════════════════════════════════════════════════
# Sales: earlier sale-order rates for the item / BOQ line
# ═════════════════════════════════════════════════════════════════

def item_sale(params, access):
    if not params.item_code and not params.item_name:
        raise ValueError("itemCode or itemName is required")
    M, L = OgSaleOrderMaster, OgSaleOrderItem
    match = L.item_code == params.item_code if params.item_code else func.lower(L.item_name) == params.item_name.lower()
    proj = project_condition(M.project_code, access, P_SALE_ORDER, params)
    exclude = M.id != params.exclude_id if params.exclude_id else None
    debtor = M.debtor_id == params.vendor_id if (params.vendor_only and params.vendor_id) else None

    match = and_(match, L.removed_by_amendment_id.is_(None))

    rows = apply(
        db.session.query(M.id, M.erp_no, M.order_no, M.og_sale_order_date, M.project_code, Vendor.ledger_name,
                         L.unit, L.order_qty, L.rate, L.gst_percent)
        .join(L, L.og_sale_order_id == M.id).outerjoin(Vendor, Vendor.id == M.debtor_id),
        match, *alive(M), proj, exclude, debtor,
    ).order_by(desc(M.og_sale_order_date), desc(M.id)).limit(params.limit).all()
    agg = apply(db.session.query(func.count(L.id), func.min(L.rate), func.max(L.rate), func.avg(L.rate))
                .join(M, L.og_sale_order_id == M.id), match, *alive(M), proj, exclude, debtor).first()

    data = [{"docType": "OG_SALE_ORDER", "docId": r.id, "docNo": r.erp_no or r.order_no,
             "date": day(r.og_sale_order_date), "project": r.project_code, "client": r.ledger_name,
             "unit": r.unit, "qty": num(r.order_qty), "rate": num(r.rate), "gstPercent": num(r.gst_percent)}
            for r in rows]
    return {
        "title": "Sale rate history",
        "subject": {"code": params.item_code, "name": params.item_name},
        "compareKey": "rate",
        "stats": rate_stats(agg, data[0]["rate"] if data else None),
        "sections": [section("orders", f"Last {params.limit} approved sale orders", [
            col("docNo", "Sale Order"), col("date", "Date", "date"), col("project", "Project"),
            col("client", "Client"), col("qty", "Qty", "qty", "right"), col("unit", "Unit"),
            col("rate", "Rate", "money", "right"), col("gstPercent", "GST %", "percent", "right"),
        ], data)],
        "filters": ["scope", "vendorOnly"],
    }


def boq_billing(params, access):
    """
    Earlier client bills on one sale-order line. Accepts the sale-order line id
    the billing forms carry (saleOrderItemId + itemType boq / non-boq), or
    saleOrderId + itemCode.
    """
    boq = (params.str("itemType") or "").lower() == "boq"
    OL = OgSaleOrderBoqItem if boq else OgSaleOrderItem       # order line
    BL = BillingBoqItem if boq else BillingItem               # bill line
    line_id = params.int("saleOrderItemId")
    so_id, item_code = params.int("saleOrderId"), params.item_code
    if line_id:
        ln = db.session.query(OL.og_sale_order_id, OL.item_code).filter(OL.id == line_id).first()
        if ln:
            so_id, item_code = ln.og_sale_order_id, ln.item_code
    _need(so_id, "saleOrderItemId or saleOrderId")
    _need(item_code, "itemCode")
    so = db.session.query(OgSaleOrderMaster.project_code, OgSaleOrderMaster.erp_no) \
        .filter(OgSaleOrderMaster.id == so_id).first()
    if not so or not access.can_view(P_CLIENT_BILL, [so.project_code]):
        return _empty("Billing history of this line", "You can't see this sale order.")

    order_line = db.session.query(func.sum(OL.order_qty), func.max(OL.rate)) \
        .filter(OL.og_sale_order_id == so_id, OL.item_code == item_code).first()
    exclude = BillingMaster.id != params.exclude_id if params.exclude_id else None
    rows = apply(
        db.session.query(BillingMaster.id, BillingMaster.billing_no, BillingMaster.erp_no,
                         BillingMaster.billing_date, BillingMaster.mode, BL.claim_qty, BL.rate, BL.amount)
        .join(BL, BL.billing_id == BillingMaster.id),
        BillingMaster.og_sale_order_id == so_id, BL.item_code == item_code,
        *alive(BillingMaster), exclude,
    ).order_by(desc(BillingMaster.billing_date), desc(BillingMaster.id)).all()

    by_mode = {}
    for r in rows:
        by_mode[r.mode] = by_mode.get(r.mode, 0) + (num(r.claim_qty) or 0)
    ordered = num(order_line[0]) if order_line else None
    data = [{"docType": _BILL_DOC.get(r.mode, "CLAIM_BILL"), "docId": r.id, "docNo": r.erp_no or r.billing_no,
             "date": day(r.billing_date), "mode": _BILL_LABEL.get(r.mode, r.mode), "qty": num(r.claim_qty),
             "rate": num(r.rate), "amount": num(r.amount)}
            for r in rows[:params.limit]]
    stats = [stat("ordered", "Order qty", ordered, "qty"),
             stat("orderRate", "Order rate", num(order_line[1]) if order_line else None)]
    for mode, qty in sorted(by_mode.items(), key=lambda kv: str(kv[0])):
        stats.append(stat(f"billed_{mode}", f"{_BILL_LABEL.get(mode, mode or 'Billed')} to date", round(qty, 3), "qty"))
    return {
        "title": "Billing history of this line",
        "subject": {"code": item_code, "docNo": so.erp_no},
        "compareKey": "qty",
        "stats": stats,
        "sections": [section("bills", "Approved bills on this line", [
            col("docNo", "Bill No"), col("date", "Date", "date"), col("mode", "Type"),
            col("qty", "Qty", "qty", "right"), col("rate", "Rate", "money", "right"),
            col("amount", "Amount", "money", "right"),
        ], data, "No approved bill on this line yet.")],
    }


_BILL_DOC = {"sale_claim_bill": "CLAIM_BILL", "sale_certified_bill": "CERTIFIED_BILL"}
_BILL_LABEL = {"sale_claim_bill": "Claim", "sale_certified_bill": "Certified"}


# ═════════════════════════════════════════════════════════════════
# Finance: earlier entries on the same cost code (duplicate check)
# ═════════════════════════════════════════════════════════════════

CC_COLUMNS = [
    col("source", "Document"), col("docNo", "No"), col("date", "Date", "date"), col("project", "Project"),
    col("narration", "Narration"), col("amount", "Amount", "money", "right"),
]


def cc_entries(params, access):
    cc_code = params.str("ccCode")
    cc_id = params.int("ccId")
    if not cc_code and not cc_id:
        raise ValueError("ccCode or ccId is required")
    cc = db.session.query(CCCode.id, CCCode.cc_code, CCCode.cc_name).filter(
        CCCode.id == cc_id if cc_id else CCCode.cc_code == cc_code).first()
    if not cc:
        return _empty("Earlier entries on this cost code", "Unknown cost code.")
    lim = params.limit
    ex = params.exclude_id
    src = params.str("source")  # the form asking — its own doc id is excluded only there
    rows = []

    M, D = PettyCashDocketVoucher, PettyCashDocketVoucherDetail
    for r in apply(db.session.query(M.id, M.voucher_no, M.voucher_date, M.project_code, D.short_description, D.amount)
                   .join(D, D.voucher_id == M.id), D.cc_code == cc.cc_code, *alive(M),
                   project_condition(M.project_code, access, P_PETTY, params),
                   M.id != ex if (ex and src == "docket") else None) \
            .order_by(desc(M.voucher_date), desc(M.id)).limit(lim).all():
        rows.append({"source": "Docket", "docType": "PETTY_CASH_DOCKET", "docId": r[0], "docNo": r[1],
                     "date": day(r[2]), "project": r[3], "narration": r[4], "amount": num(r[5])})

    M, D = PaymentVoucherMaster, PaymentVoucherItem
    for r in apply(db.session.query(M.id, M.payment_vouch_no, M.payment_date, M.project_code, M.payment_remarks,
                                    D.current_amount)
                   .join(D, D.payment_voucher_id == M.id), D.cc_code == cc.cc_code, *alive(M),
                   project_condition(M.project_code, access, P_PAYMENT, params),
                   M.id != ex if (ex and src == "payment") else None) \
            .order_by(desc(M.payment_date), desc(M.id)).limit(lim).all():
        rows.append({"source": "Payment", "docType": "PAYMENT_VOUCHER", "docId": r[0], "docNo": r[1],
                     "date": day(r[2]), "project": r[3], "narration": r[4], "amount": num(r[5])})

    M, D = PurchaseBillMaster, PurchaseBillItem
    for r in apply(db.session.query(M.id, M.purchase_bill_no, M.processing_date, M.project_code, D.description,
                                    D.basic_amount)
                   .join(D, D.purchase_bill_id == M.id), D.cc_code == cc.cc_code, *alive(M),
                   project_condition(M.project_code, access, P_PURCHASE, params),
                   M.id != ex if (ex and src == "purchase") else None) \
            .order_by(desc(M.processing_date), desc(M.id)).limit(lim).all():
        rows.append({"source": "Purchase bill", "docType": "PURCHASE_BILL", "docId": r[0], "docNo": r[1],
                     "date": day(r[2]), "project": r[3], "narration": r[4], "amount": num(r[5])})

    M, D = JournalEntryMaster, JournalEntryLine
    for r in apply(db.session.query(M.id, M.voucher_no, M.entry_date, M.project_code, M.remarks,
                                    D.debit_amount, D.credit_amount)
                   .join(D, D.journal_id == M.id), D.cc_id == cc.id, *alive(M),
                   project_condition(M.project_code, access, P_JOURNAL, params),
                   M.id != ex if (ex and src == "journal") else None) \
            .order_by(desc(M.entry_date), desc(M.id)).limit(lim).all():
        amt = (num(r[5]) or 0) - (num(r[6]) or 0)
        rows.append({"source": "Journal", "docType": "JOURNAL", "docId": r[0], "docNo": r[1],
                     "date": day(r[2]), "project": r[3], "narration": r[4], "amount": round(amt, 2)})

    rows.sort(key=lambda x: (x["date"] or "", x["docId"]), reverse=True)
    rows = rows[:lim]
    amounts = [r["amount"] for r in rows if r["amount"] is not None]
    return {
        "title": "Earlier entries on this cost code",
        "subject": {"code": cc.cc_code, "name": cc.cc_name},
        "compareKey": "amount",
        "stats": [
            stat("last", "Last amount", amounts[0] if amounts else None),
            stat("avg", "Average (shown)", round(sum(amounts) / len(amounts), 2) if amounts else None),
            stat("count", "Entries shown", len(rows), "count"),
        ],
        "sections": [section("entries", f"Last {lim} approved entries", CC_COLUMNS, rows)],
        "filters": ["scope"],
    }


def _empty(title, message):
    return {"title": title, "subject": None, "stats": [],
            "sections": [section("none", title, [], [], message)]}
