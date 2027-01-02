"""
Module-specific posting rules.

Each function receives a source_id (PK of the master table) and returns:
  (header_data, lines_data)

header_data = {
    "posting_date": date,
    "voucher_no": str,
    "project_code": str | None,
    "remarks": str | None,
}

lines_data = [
    {
        "account_type": "CC" | "Vendor" | "BankCash",
        "cc_id": int | None,
        "vendor_id": int | None,
        "bank_cash_id": int | None,
        "dr_cr": "Dr" | "Cr",
        "amount": Decimal,
        "project_code": str | None,
        "cost_centre_code": str | None,
        "gst_type": str | None,
        "gst_rate": Decimal | None,
        "source_line_id": int | None,
        "narration": str | None,
    },
    ...
]
"""

from decimal import Decimal

from app.models.cc_code import CCCode


def _resolve_gst_cc(direction, gst_type):
    """
    Resolve the dedicated GST CC code for accounting posting.
    direction: "Input" (purchases/expenses) or "Output" (sales/revenue)
    gst_type:  "SGST", "CGST", or "IGST"
    Returns the cc_code string (e.g. "GST8") or None.

    Primary: looks up by CCCode.gst_account_type (e.g. "INPUT_SGST").
    Fallback: pattern-matches cc_name (e.g. "%Input%SGST%").
    Read fresh every time: the server runs several processes, and a remembered
    code kept posting to the old account after the master was changed.
    """
    gst_account_type = f"{direction.upper()}_{gst_type.upper()}"
    cc = (CCCode.query.filter_by(gst_account_type=gst_account_type)
          .order_by(CCCode.id).first())
    if not cc:
        pattern = f"%{direction}%{gst_type.upper()}%"
        cc = CCCode.query.filter(CCCode.cc_name.ilike(pattern)).order_by(CCCode.id).first()
    return cc.cc_code if cc else None


def _resolve_cc_id(cc_code_str):
    """Resolve a CC-code string to cc_codes.id. Returns (cc_id, cc_code_str)."""
    if not cc_code_str:
        return None, None
    cc = CCCode.query.filter(CCCode.cc_code == cc_code_str.upper().strip()).first()
    return (cc.id if cc else None), cc_code_str.upper().strip()


def _d(val):
    """Safe Decimal conversion."""
    if val is None:
        return Decimal("0")
    return Decimal(str(val))


def _cc_line(cc_code_str, dr_cr, amount, project_code=None, gst_type=None, gst_rate=None, source_line_id=None, narration=None):
    cc_id, cc_code = _resolve_cc_id(cc_code_str)
    if cc_id is None:
        from .posting_engine import PostingError
        raise PostingError(f"CC code '{cc_code_str}' not found in cc_codes master — cannot post")
    return {
        "account_type": "CC",
        "cc_id": cc_id,
        "dr_cr": dr_cr,
        "amount": amount,
        "project_code": project_code,
        "cost_centre_code": cc_code,
        "gst_type": gst_type,
        "gst_rate": gst_rate,
        "source_line_id": source_line_id,
        "narration": narration,
    }


def _signed_cc_line(cc_code_str, dr_cr, amount, **kw):
    """A line whose amount may be negative: then it goes to the other side."""
    if amount < 0:
        dr_cr, amount = "Cr" if dr_cr == "Dr" else "Dr", -amount
    return _cc_line(cc_code_str, dr_cr, amount, **kw)


def _vendor_line(vendor_id, dr_cr, amount, project_code=None, source_line_id=None, narration=None,
                 cost_centre_code=None):
    return {
        "account_type": "Vendor",
        "vendor_id": vendor_id,
        "dr_cr": dr_cr,
        "amount": amount,
        "project_code": project_code,
        "cost_centre_code": cost_centre_code,   # CC tag (dimension) — payments only
        "source_line_id": source_line_id,
        "narration": narration,
    }


def _bank_line(bank_cash_id, dr_cr, amount, project_code=None, source_line_id=None, narration=None):
    return {
        "account_type": "BankCash",
        "bank_cash_id": bank_cash_id,
        "dr_cr": dr_cr,
        "amount": amount,
        "project_code": project_code,
        "source_line_id": source_line_id,
        "narration": narration,
    }


# ---------------------------------------------------------------------------
# 1. Purchase Bill
# ---------------------------------------------------------------------------

def _is_proforma(mode):
    return "proforma" in (mode or "").lower()


def _split_by_weight(total, rows):
    """Split `total` over [(key, weight)] in proportion to weight, to the
    paisa; the last row takes the rounding so the parts add up exactly."""
    rows = [(k, w) for k, w in rows if w > 0]
    weight = sum((w for _, w in rows), Decimal("0"))
    if not rows or weight <= 0 or total == 0:
        return []
    parts, used = [], Decimal("0")
    for i, (k, w) in enumerate(rows):
        amt = total - used if i == len(rows) - 1 else (total * w / weight).quantize(Decimal("0.01"))
        used += amt
        if amt != 0:
            parts.append((k, amt))
    return parts


def _pb_material_split(item_rows, grn_value):
    """
    Material bill under perpetual inventory.

    item_rows : [(cc_code, basic_amount, source_line_id)] of the bill
    grn_value : what the billed GRNs put on GRN Clearing (billing_qty x PO
                rate), or None when no posted GRN could be traced

    Returns (grnc_amount, [(cc_code, signed_variance, source_line_id)]).
    The bill clears GRN Clearing by the GRN value; any price difference is a
    purchase price variance on the bill's own CCs (positive = extra cost,
    negative = saving). Untraceable bills clear GRN Clearing in full, as
    before, so the unmatched amount stays visible on GRNC.
    """
    basic_total = sum((a for _, a, _ in item_rows if a > 0), Decimal("0"))
    if grn_value is None or grn_value <= 0:
        return basic_total, []
    variance = basic_total - grn_value
    by_line = {sid: cc for cc, _, sid in item_rows}
    parts = _split_by_weight(variance, [(sid, a) for _, a, sid in item_rows])
    return grn_value, [(by_line[sid], amt, sid) for sid, amt in parts]


def _billed_grn_value(brr):
    """
    GRN Clearing value of the GRN quantities this BRR bills:
    sum(billing_qty x order rate) over the approved BRBs' GRN lines whose GRN
    accrues its cost (posted, or an approved purchase receipt). None if
    nothing traceable.
    """
    from app.models.brbMaster import BrbMaster, BrbItem
    from app.models.grnMaster import GrnItem
    from app.models.orderMaster import OrderItem
    from .posting_engine import active_posting

    brb_ids = [b.id for b in BrbMaster.query.filter(
        BrbMaster.brr_id == brr.id, BrbMaster.workflow_status == "Approved").all()]
    if not brb_ids:
        return None
    rows = BrbItem.query.filter(BrbItem.brb_id.in_(brb_ids), BrbItem.grn_item_id.isnot(None)).all()
    if not rows:
        return None
    grn_items = {g.id: g for g in GrnItem.query.filter(
        GrnItem.id.in_([r.grn_item_id for r in rows])).all()}
    oi_ids = [g.order_item_id for g in grn_items.values() if g.order_item_id]
    rates = {o.id: _d(o.rate) for o in OrderItem.query.filter(OrderItem.id.in_(oi_ids)).all()} if oi_ids else {}

    # A GRN "accrues" its cost when it is in the ledger OR when it is an
    # approved purchase receipt (its own posting books Dr cost / Cr GRNC,
    # whenever that happens). Checking only "already posted" made the result
    # depend on posting order: a bill posted before its GRN charged the cost
    # itself and the GRN charged it again — a double count.
    from app.models.grnMaster import GrnMaster
    from .perpetual_inventory_config import normalise_category, GRN_PURCHASE_CATEGORIES
    accrues = {}
    total, traced = Decimal("0"), False
    for r in rows:
        gi = grn_items.get(r.grn_item_id)
        if not gi or not gi.order_item_id:
            continue
        grn_id = r.grn_id or gi.grn_id
        if grn_id not in accrues:
            g = GrnMaster.query.get(grn_id)
            accrues[grn_id] = active_posting("grn", grn_id) is not None or bool(
                g and g.workflow_status == "Approved"
                and normalise_category(g.received_category) in GRN_PURCHASE_CATEGORIES)
        if not accrues[grn_id]:
            continue
        traced = True
        total += (_d(r.billing_qty) * rates.get(gi.order_item_id, Decimal("0"))).quantize(Decimal("0.01"))
    return total if traced else None


def _post_purchase_bill(source_id):
    """
    Purchase Bill posting — what the bill buys decides where its cost goes.

    Services (BRR order_type SRN: Work / Hire / Job Contract orders):
      Dr item CC (service expense, per bill row) / Cr Vendor.
      A service is consumed when rendered — there is no stock and the SRN
      posts nothing, so the bill is where the expense is recognised.

    Materials, perpetual mode (GRN already did Dr STIH / Cr GRNC):
      Dr GRNC (the billed GRN value) [+/- price variance on the row CCs]
      / Cr Vendor. Expense is recognised later, on consumption (GIN).

    Materials, legacy mode (before the perpetual cutoff):
      Dr item CC / Cr Vendor (direct expense).

    Site_Transfer_Order / Customer_Supply_Order: no posting (no payable).
    GST, discount and round-off post in every case.
    """
    from app.models.purchaseBill import PurchaseBillMaster
    from app.modules.billing.constants import SRN_CATEGORIES
    from .perpetual_inventory_config import (
        is_perpetual_active,
        GRNC_CC_CODE,
        PB_NO_VENDOR_PAYABLE_CATEGORIES,
    )

    bill = PurchaseBillMaster.query.get(source_id)
    if not bill:
        from .posting_engine import PostingError
        raise PostingError(f"PurchaseBill {source_id} not found")

    # Resolve order_category from the linked BRR (single source of truth)
    order_category = ""
    if bill.brr and bill.brr.order_category:
        order_category = bill.brr.order_category.strip()

    # Site transfers and customer supply should NOT create vendor payable
    if order_category in PB_NO_VENDOR_PAYABLE_CATEGORIES:
        return None, []

    # A proforma invoice is not a tax invoice: no liability, no GST credit.
    # Money paid against it is a vendor advance (the payment posts that).
    if _is_proforma(bill.mode):
        return None, []

    from .perpetual_inventory_config import material_cost_on_receipt
    is_service = order_category in SRN_CATEGORIES or (
        bill.brr is not None and (bill.brr.order_type or "").upper() == "SRN")
    on_receipt = material_cost_on_receipt()
    # Material bills clear the GRN accrual (GRNC) in both material models
    perpetual = (on_receipt or is_perpetual_active(bill.processing_date)) and not is_service

    lines = []

    if perpetual:
        grnc_cc_id, grnc_cc_code = _resolve_cc_id(GRNC_CC_CODE)
        if grnc_cc_id is None:
            from .posting_engine import PostingError
            raise PostingError(
                f"GRN Clearing CC '{GRNC_CC_CODE}' not found. "
                "Create it before enabling perpetual inventory."
            )

        item_rows = [(item.cc_code, _d(item.basic_amount), item.id)
                     for item in bill.items if _d(item.basic_amount) > 0]
        grn_value = _billed_grn_value(bill.brr) if bill.brr else None
        if grn_value is None and on_receipt:
            # No posted GRN behind this bill: its cost was never accrued, so
            # the bill itself charges the row CCs (nothing to clear on GRNC).
            grn_value = Decimal("0")
            grnc_amt = Decimal("0")
            variances = [(cc, amt, sid) for cc, amt, sid in item_rows]
        else:
            grnc_amt, variances = _pb_material_split(item_rows, grn_value)

        if grnc_amt > 0:
            lines.append(_cc_line(
                grnc_cc_code, "Dr", grnc_amt,
                project_code=bill.project_code,
                narration=f"GRN Clearing settled: PB {bill.purchase_bill_no}",
            ))
        for cc, amt, sid in variances:
            lines.append(_cc_line(
                cc, "Dr" if amt > 0 else "Cr", abs(amt),
                project_code=bill.project_code,
                source_line_id=sid,
                narration=(f"PB cost (no GRN accrual traced): {cc}" if grnc_amt == 0
                           else f"Purchase price variance vs GRN: PB {bill.purchase_bill_no}"),
            ))
    else:
        # Service bill, or legacy direct-expense material bill:
        # Dr item.cc_code for each row
        label = "PB service expense" if is_service else "PB expense"
        for item in bill.items:
            amt = _d(item.basic_amount)
            if amt > 0:
                lines.append(_cc_line(
                    item.cc_code, "Dr", amt,
                    project_code=bill.project_code,
                    source_line_id=item.id,
                    narration=f"{label}: {item.cc_code}",
                ))

    # GST lines (both modes)
    for gst in bill.gst_lines:
        if gst.is_selected and _d(gst.gst_amount) > 0:
            gst_cc = _resolve_gst_cc("Input", gst.gst_type) or gst.cc_code
            lines.append(_cc_line(
                gst_cc, "Dr", _d(gst.gst_amount),
                project_code=bill.project_code,
                gst_type=gst.gst_type,
                gst_rate=_d(gst.percent),
                source_line_id=gst.id,
                narration=f"GST Input {gst.gst_type}",
            ))

    # Discount (both modes)
    discount = _d(bill.discount)
    if discount > 0:
        lines.append(_cc_line(
            "DSCR", "Cr", discount,
            project_code=bill.project_code,
            narration=f"PB discount: {bill.purchase_bill_no}",
        ))

    # Round-off (both modes)
    round_off = _d(bill.round_off)
    if round_off != 0:
        lines.append(_cc_line(
            "ROFE" if round_off > 0 else "ROFI",
            "Dr" if round_off > 0 else "Cr", abs(round_off),
            project_code=bill.project_code,
            narration=f"PB round off: {bill.purchase_bill_no}",
        ))

    # Vendor payable (both modes — the amount includes GST/discount/round-off)
    total = _d(bill.total_invoice_amount)
    if total > 0 and bill.vendor_id:
        lines.append(_vendor_line(
            bill.vendor_id, "Cr", total,
            project_code=bill.project_code,
            narration=f"Vendor payable: PB {bill.purchase_bill_no}",
        ))

    header = {
        "posting_date": bill.processing_date,
        "voucher_no": bill.purchase_bill_no,
        "project_code": bill.project_code,
        "remarks": bill.remarks,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 2. Payment Voucher
# ---------------------------------------------------------------------------

def _post_payment_voucher(source_id):
    from app.models.paymentVoucher import PaymentVoucherMaster

    pv = PaymentVoucherMaster.query.get(source_id)
    if not pv:
        from .posting_engine import PostingError
        raise PostingError(f"PaymentVoucher {source_id} not found")

    lines = []

    for item in pv.items:
        amt = _d(item.current_amount)
        if amt > 0:
            lines.append(_cc_line(
                item.cc_code, "Dr", amt,
                project_code=pv.project_code,
                source_line_id=item.id,
                narration=f"PV expense: {item.cc_code}",
            ))

    for gst in pv.gst_lines:
        if gst.is_selected and _d(gst.current_amount) > 0:
            gst_cc = _resolve_gst_cc("Input", gst.gst_type) or gst.cc_code
            lines.append(_cc_line(
                gst_cc, "Dr", _d(gst.current_amount),
                project_code=pv.project_code,
                gst_type=gst.gst_type,
                source_line_id=gst.id,
                narration=f"GST Input {gst.gst_type}",
            ))

    discount = _d(pv.discount)
    if discount > 0:
        lines.append(_cc_line(
            "DSCR", "Cr", discount,
            project_code=pv.project_code,
            narration=f"PV discount: {pv.payment_vouch_no}",
        ))

    round_off = _d(pv.round_off)
    if round_off != 0:
        lines.append(_cc_line(
            "ROFE" if round_off > 0 else "ROFI",
            "Dr" if round_off > 0 else "Cr", abs(round_off),
            project_code=pv.project_code,
            narration=f"PV round off: {pv.payment_vouch_no}",
        ))

    bank_cash_id = pv.bank_ac_id if pv.payment_mode == "Bank" else pv.cash_ac_id
    total = _d(pv.total_invoice_amount)
    if total > 0 and bank_cash_id:
        lines.append(_bank_line(
            bank_cash_id, "Cr", total,
            project_code=pv.project_code,
            narration=f"PV payment: {pv.payment_vouch_no}",
        ))

    header = {
        "posting_date": pv.payment_date,
        "voucher_no": pv.payment_vouch_no,
        "project_code": pv.project_code,
        "remarks": pv.payment_remarks,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 3. Bill Payment Receipt (bill mode) — settles PB vendor liability
# ---------------------------------------------------------------------------

# ── CC tagging of the payment's Dr Vendor line ──────────────────────────────
# The expense already hit each CC when the bill was booked (Dr CC / Cr Vendor).
# A payment only settles the vendor, so it must NOT debit CCs again. Instead
# its Dr Vendor line is split per CC row and each part carries that CC in
# cost_centre_code. Totals are unchanged (Dr Vendor total / Cr Bank total).

def _gst_tag(gst_type, fallback):
    key = (gst_type or "").split(":", 1)[-1]
    return (_resolve_gst_cc("Input", key) if key else None) or fallback


def _receipt_cc_rows(bpr, skip_ids=()):
    """[(cc_code, amount)] from a bill / voucher payment's own rows."""
    rows = [(i.cc_code, _d(i.current_amount)) for i in bpr.items
            if _d(i.current_amount) > 0 and i.id not in skip_ids]
    for g in bpr.gst_lines:
        if g.is_selected and _d(g.current_amount) > 0:
            rows.append((_gst_tag(g.gst_type, g.cc_code) or g.cc_code, _d(g.current_amount)))
    return rows


def _fit_cc_parts(rows, total):
    """Merge rows by CC and make them add up to `total` exactly. A shortfall
    (discount / round-off / unallocated advance) goes on an untagged part; an
    excess is taken off the last parts."""
    merged = {}
    for cc, amt in rows:
        merged[cc] = merged.get(cc, Decimal("0")) + amt
    parts = [[cc, amt] for cc, amt in merged.items() if amt > 0]
    diff = total - sum((a for _, a in parts), Decimal("0"))
    if diff > 0:
        parts.append([None, diff])
    while diff < 0 and parts:
        cut = min(parts[-1][1], -diff)
        parts[-1][1] -= cut
        diff += cut
        if parts[-1][1] <= 0:
            parts.pop()
    return [(cc, amt) for cc, amt in parts if amt > 0] or [(None, total)]


def _direct_payment_rows(bpr):
    """
    [(cc_code, amount, item id)] of the rows that pay a SINGLE ENTRY journal
    (Dr lines only). Such a journal has no creditor and posted nothing, so its
    payment books the expense itself: Dr expense CC / Cr bank — never Dr vendor,
    which left the expense out of the P&L and a false debit on the vendor.
    A Bulk Docket's rows clear Docket Clearing (the docket booked the expense).
    """
    if bpr.payment_type != "voucher":
        return []
    from app.models.journalEntry import JournalEntryLine, JournalEntryMaster
    line_ids = [i.je_line_id for i in bpr.items if i.je_line_id]
    if not line_ids:
        return []
    jes = {l.id: l.journal_id for l in JournalEntryLine.query.filter(JournalEntryLine.id.in_(line_ids)).all()}
    single = {}
    for je in JournalEntryMaster.query.filter(JournalEntryMaster.id.in_(set(jes.values()))).all():
        if not any(l.dr_cr == "Cr" for l in je.lines):
            single[je.id] = je.entry_mode
    out = []
    for i in bpr.items:
        je_id = jes.get(i.je_line_id)
        if je_id in single and _d(i.current_amount) > 0:
            cc = DOCKET_CLEARING_CC if single[je_id] == "bulk_docket" else i.cc_code
            out.append((cc, _d(i.current_amount), i.id))
    return out


def _post_bill_payment_bill(source_id):
    from app.models.billPaymentReceipt import BillPaymentReceiptMaster

    bpr = BillPaymentReceiptMaster.query.get(source_id)
    if not bpr:
        from .posting_engine import PostingError
        raise PostingError(f"BillPaymentReceipt {source_id} not found")

    lines = []
    total     = _d(bpr.total_invoice_amount)      # what leaves the bank / cash
    discount  = _d(bpr.discount)
    round_off = _d(bpr.round_off)
    # The vendor is settled for the full bill amount paid off (basic + GST):
    # total = gross - discount + round_off  →  gross = total + discount - round_off
    #   Dr Vendor   gross   (split per CC, tagged)
    #   Cr DSCR         discount (discount received)
    #   Dr ROFE/Cr ROFI round off (Dr when we paid more, Cr when less)
    #   Cr Bank     total
    gross = total + discount - round_off

    direct = _direct_payment_rows(bpr)
    for cc, amt, item_id in direct:
        lines.append(_cc_line(
            cc, "Dr", amt,
            project_code=bpr.project_code,
            source_line_id=item_id,
            narration=f"Journal expense paid: {bpr.receipt_no}",
        ))
    gross -= sum((amt for _, amt, _ in direct), Decimal("0"))

    if gross > 0 and bpr.vendor_id:
        kind = "advance" if bpr.payment_type == "advance" else "bill"
        if kind == "advance":
            # Advance sits on CAAV (Current Asset: Advance to Vendors) until adjusted
            lines.append(_cc_line(
                "CAAV", "Dr", gross,
                project_code=bpr.project_code,
                narration=f"BPR advance payment: {bpr.receipt_no}",
            ))
        else:
            direct_ids = {item_id for _, _, item_id in direct}
            cc_rows = _receipt_cc_rows(bpr, direct_ids)
            for cc, amt in _fit_cc_parts(cc_rows, gross):
                lines.append(_vendor_line(
                    bpr.vendor_id, "Dr", amt,
                    project_code=bpr.project_code,
                    cost_centre_code=cc,
                    narration=f"BPR bill payment: {bpr.receipt_no}" + (f" | CC {cc}" if cc else ""),
                ))

    if discount > 0:
        lines.append(_cc_line(
            "DSCR", "Cr", discount,
            project_code=bpr.project_code,
            narration=f"BPR discount received: {bpr.receipt_no}",
        ))

    if round_off != 0:
        lines.append(_cc_line(
            "ROFE" if round_off > 0 else "ROFI",
            "Dr" if round_off > 0 else "Cr", abs(round_off),
            project_code=bpr.project_code,
            narration=f"BPR round off: {bpr.receipt_no}",
        ))

    bank_cash_id = bpr.bank_ac_id if bpr.payment_mode == "Bank" else bpr.cash_ac_id
    if total > 0 and bank_cash_id:
        lines.append(_bank_line(
            bank_cash_id, "Cr", total,
            project_code=bpr.project_code,
            narration=f"BPR payment: {bpr.receipt_no}",
        ))

    header = {
        "posting_date": bpr.payment_date,
        "voucher_no": bpr.receipt_no,
        "project_code": bpr.project_code,
        "remarks": bpr.payment_remarks,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 4. Bill Payment Receipt (voucher mode) — settles JE vendor liability
# ---------------------------------------------------------------------------

def _post_bill_payment_voucher(source_id):
    # Same posting structure as bill mode: Dr Vendor, Cr Bank
    return _post_bill_payment_bill(source_id)


# ---------------------------------------------------------------------------
# 5. Bill Payment Receipt — dispatcher
# ---------------------------------------------------------------------------

def _post_bill_payment_receipt(source_id):
    from app.models.billPaymentReceipt import BillPaymentReceiptMaster
    bpr = BillPaymentReceiptMaster.query.get(source_id)
    if not bpr:
        from .posting_engine import PostingError
        raise PostingError(f"BillPaymentReceipt {source_id} not found")

    if bpr.payment_type == "voucher":
        return _post_bill_payment_voucher(source_id)
    return _post_bill_payment_bill(source_id)


# ---------------------------------------------------------------------------
# 5b. Advance Adjustment — settles an outstanding advance against a bill
#     Dr Vendor per bill row, tagged with the row's CC
#     Cr CAAV (clears the advance asset)
# ---------------------------------------------------------------------------

def _post_advance_adjustment(source_id):
    from app.models.advanceAdjustment import AdvanceAdjustmentMaster
    a = AdvanceAdjustmentMaster.query.get(source_id)
    if not a:
        from .posting_engine import PostingError
        raise PostingError(f"AdvanceAdjustment {source_id} not found")
    total = _d(a.amount)
    if total <= 0 or a.workflow_status != "Approved":
        return None, []
    rows = []
    for l in a.lines:
        amt = _d(l.amount)
        if amt <= 0:
            continue
        cc = _gst_tag(l.gst_type, l.cc_code) if l.line_type == "gst" else l.cc_code
        rows.append((cc, amt))
    lines = []
    pr_no = a.payment_request.pr_no if a.payment_request else ""
    for cc, amt in _fit_cc_parts(rows, total):
        lines.append(_vendor_line(
            a.vendor_id, "Dr", amt, project_code=a.project_code, cost_centre_code=cc,
            narration=f"Advance adjusted: {a.adjustment_no} | {a.bill_no}" + (f" | CC {cc}" if cc else ""),
        ))
    lines.append(_cc_line(
        "CAAV", "Cr", total, project_code=a.project_code,
        narration=f"Advance {pr_no} adjusted against {a.bill_no}: {a.adjustment_no}",
    ))
    header = {
        "posting_date": a.adjustment_date,
        "voucher_no": a.adjustment_no,
        "project_code": a.project_code,
        "remarks": a.remarks or f"Advance {pr_no} adjusted against {a.bill_no}",
    }
    return header, lines


# ---------------------------------------------------------------------------
# 6. Sale Bill (Sale Invoice / Tax Invoice) — the revenue event
#    Dr Customer / Cr revenue CCs (invoice rows) + Cr GST Output
#    Rows whose claim was already recognised under the old claim-bill policy
#    clear UWIP instead, so that revenue is not counted twice
#    (see revenue_policy.py).
# ---------------------------------------------------------------------------

def _claim_posted_for_certified(cert_bill_id, cache):
    """True when the claim behind this certified bill has an active revenue
    posting (it was recognised at claim stage under the old policy)."""
    if not cert_bill_id:
        return False
    if cert_bill_id not in cache:
        from app.models.billingMaster import BillingMaster
        from .posting_engine import active_posting
        cert = BillingMaster.query.get(cert_bill_id)
        claim_id = cert.claim_bill_id if cert else None
        cache[cert_bill_id] = bool(claim_id) and active_posting("sale_claim_bill", claim_id) is not None
    return cache[cert_bill_id]


def _revenue_booked_before_invoice(cert_bill_id, cache):
    """
    True when this certified bill's value is already revenue (so the invoice
    must clear UWIP, not book revenue again):
      • revenue at certification — the certified bill is approved (its own
        posting books Dr UWIP / Cr revenue, whenever that happens; checking
        "already posted" would depend on posting order)
      • or its claim was recognised under the old claim-bill policy
    """
    if not cert_bill_id:
        return False
    key = ("cert", cert_bill_id)
    if key not in cache:
        from app.models.billingMaster import BillingMaster
        from .revenue_policy import revenue_at_certification
        cert = BillingMaster.query.get(cert_bill_id)
        cache[key] = bool(
            revenue_at_certification() and cert and cert.mode == "sale_certified_bill"
            and cert.workflow_status == "Approved"
        ) or _claim_posted_for_certified(cert_bill_id, cache)
    return cache[key]


def _sale_bill_credit_rows(item_rows, legacy_source_ids, at_invoice=True):
    """
    item_rows: [(cc_code, basic_amount, item_id, source_key)]
    legacy_source_ids: source keys whose claim was recognised at claim stage
    Returns (uwip_amount, [(cc_code, amount, item_id)]) — the basic-side credits.
    """
    uwip = Decimal("0")
    revenue = []
    for cc, amt, item_id, src in item_rows:
        if not amt:                 # negative: a deduction line of the certified bill
            continue
        if not at_invoice or src in legacy_source_ids:
            uwip += amt
        else:
            revenue.append((cc, amt, item_id))
    return uwip, revenue


def _post_sale_bill(source_id):
    from app.models.saleBill import SaleBillMaster
    from app.models.ogSaleOrder import OgSaleOrderMaster

    sb = SaleBillMaster.query.get(source_id)
    if not sb:
        from .posting_engine import PostingError
        raise PostingError(f"SaleBill {source_id} not found")

    # A proforma is a request for payment, not a tax invoice: no receivable,
    # no revenue, no GST output. Money received against it is a customer
    # advance until the tax invoice is raised.
    if _is_proforma(sb.mode):
        return None, []

    from .posting_engine import PostingError

    lines = []

    # Resolve customer (debtor) via sale_order → OgSaleOrder.debtor_id
    debtor_vendor_id = None
    if sb.sale_order_id:
        so = OgSaleOrderMaster.query.get(sb.sale_order_id)
        if so:
            debtor_vendor_id = so.debtor_id
    if not debtor_vendor_id:
        raise PostingError(
            f"Sale bill {sb.sale_bill_no}: no debtor linked "
            f"(sale_order_id={sb.sale_order_id}, check sale order has debtor set)"
        )

    total = _d(sb.total_invoice_amount)

    # Dr Customer receivable
    if total > 0:
        lines.append(_vendor_line(
            debtor_vendor_id, "Dr", total,
            project_code=sb.project_code,
            narration=f"Customer receivable: SB {sb.sale_bill_no}",
        ))

    # Basic side: rows whose revenue was already recognised — at certification
    # (current policy) or at the claim (old) — clear UWIP; any other row (no
    # certified bill behind it) books its revenue here.
    cache = {}
    src_cert = {s.id: s.certified_bill_id for s in (sb.sources or [])}
    item_rows, legacy = [], set()
    for item in sb.items:
        src_key = item.source_id if item.source_id in src_cert else None
        cert_id = src_cert.get(item.source_id) if src_key else sb.certified_bill_id
        if _revenue_booked_before_invoice(cert_id, cache):
            legacy.add(src_key)
        item_rows.append((item.cc_code, _d(item.basic_amount), item.id, src_key))

    from .revenue_policy import REVENUE_RECOGNITION_EVENT
    uwip_amt, revenue_rows = _sale_bill_credit_rows(
        item_rows, legacy, REVENUE_RECOGNITION_EVENT != "claim_bill")
    if uwip_amt:
        lines.append(_signed_cc_line(
            "UWIP", "Cr", uwip_amt,
            project_code=sb.project_code,
            narration=f"SB invoices certified work (clears unbilled revenue): {sb.sale_bill_no}",
        ))
    for cc, amt, item_id in revenue_rows:
        if not cc:
            raise PostingError(
                f"Sale bill {sb.sale_bill_no}: row {item_id} has no revenue CC code")
        lines.append(_signed_cc_line(
            cc, "Cr", amt,
            project_code=sb.project_code,
            source_line_id=item_id,
            narration=f"Sales revenue: SB {sb.sale_bill_no}",
        ))

    # Cr GST Output
    for gst in sb.gst_lines:
        if gst.is_selected and _d(gst.gst_amount) > 0:
            gst_cc = _resolve_gst_cc("Output", gst.gst_type) or gst.cc_code
            lines.append(_cc_line(
                gst_cc, "Cr", _d(gst.gst_amount),
                project_code=sb.project_code,
                gst_type=gst.gst_type,
                gst_rate=_d(gst.percent),
                source_line_id=gst.id,
                narration=f"GST Output {gst.gst_type}",
            ))

    discount = _d(sb.discount)
    if discount > 0:
        lines.append(_cc_line(
            "DSCA", "Dr", discount,
            project_code=sb.project_code,
            narration=f"SB discount: {sb.sale_bill_no}",
        ))

    # total = basic + GST - discount + round_off, so on a sale a positive
    # round-off is extra income (Cr ROFI) and a negative one a cost (Dr ROFE)
    round_off = _d(sb.round_off)
    if round_off != 0:
        lines.append(_cc_line(
            "ROFI" if round_off > 0 else "ROFE",
            "Cr" if round_off > 0 else "Dr", abs(round_off),
            project_code=sb.project_code,
            narration=f"SB round off: {sb.sale_bill_no}",
        ))

    header = {
        "posting_date": sb.invoice_date,
        "voucher_no": sb.sale_bill_no,
        "project_code": sb.project_code,
        "remarks": None,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 7. Sale Receipt Billing (SRB) — settles customer receivable
# ---------------------------------------------------------------------------

def _post_sale_receipt_billing(source_id):
    from app.models.saleReceiptBilling import SaleReceiptBillingMaster
    from app.models.saleReceipt import SaleReceiptMaster
    from app.models.ogSaleOrder import OgSaleOrderMaster

    srb = SaleReceiptBillingMaster.query.get(source_id)
    if not srb:
        from .posting_engine import PostingError
        raise PostingError(f"SaleReceiptBilling {source_id} not found")

    lines = []
    total = _d(srb.total_invoice_amount)
    basic_total = _d(srb.basic_amount)
    gst_total = _d(srb.gst_amount)
    discount = _d(srb.discount)
    round_off = _d(srb.round_off)
    customer_settle = basic_total + gst_total

    # Bank/Cash from parent SaleReceipt
    receipt = SaleReceiptMaster.query.get(srb.receipt_id) if srb.receipt_id else None
    bank_cash_id = None
    if receipt:
        bank_cash_id = receipt.bank_ac_id if receipt.payment_mode == "Bank" else receipt.cash_ac_id

    # Dr Bank: actual cash received
    if total > 0 and bank_cash_id:
        lines.append(_bank_line(
            bank_cash_id, "Dr", total,
            project_code=srb.project_code,
            narration=f"SRB receipt: {srb.srb_no}",
        ))

    # Dr DSCA: cash discount allowed on receipt
    if discount > 0:
        lines.append(_cc_line(
            "DSCA", "Dr", discount,
            project_code=srb.project_code,
            narration=f"Cash discount on SRB {srb.srb_no}",
        ))

    # Dr ROFE / Cr ROFI: round-off on receipt
    if round_off < 0:
        lines.append(_cc_line(
            "ROFE", "Dr", abs(round_off),
            project_code=srb.project_code,
            narration=f"Round-off expense on SRB {srb.srb_no}",
        ))
    elif round_off > 0:
        lines.append(_cc_line(
            "ROFI", "Cr", round_off,
            project_code=srb.project_code,
            narration=f"Round-off income on SRB {srb.srb_no}",
        ))

    # Cr Customer (debtor) — gross settlement (basic + GST before discount/round-off)
    debtor_vendor_id = None
    if srb.og_sale_order_id:
        so = OgSaleOrderMaster.query.get(srb.og_sale_order_id)
        if so:
            debtor_vendor_id = so.debtor_id

    if customer_settle > 0 and debtor_vendor_id:
        lines.append(_vendor_line(
            debtor_vendor_id, "Cr", customer_settle,
            project_code=srb.project_code,
            narration=f"Customer receipt: SRB {srb.srb_no}",
        ))

    header = {
        "posting_date": srb.srb_date or (receipt.entry_date if receipt else None),
        "voucher_no": srb.srb_no,
        "project_code": srb.project_code,
        "remarks": None,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 8. Journal Entry — a bulk_docket journal's CC (expense) lines post to Docket
#    Clearing: the expense was already booked by the Expense Dockets.
# ---------------------------------------------------------------------------

def _post_journal_entry(source_id):
    from app.models.journalEntry import JournalEntryMaster

    je = JournalEntryMaster.query.get(source_id)
    if not je:
        from .posting_engine import PostingError
        raise PostingError(f"JournalEntry {source_id} not found")

    from .posting_engine import PostingError

    # Single entry (no Cr line): no creditor yet — booked by its payment
    # (_direct_payment_rows).
    if je.lines and not any(l.dr_cr == "Cr" for l in je.lines):
        return None, []

    lines = []

    is_bulk_docket = je.entry_mode == "bulk_docket"
    from app.modules.finance.invoices.balance import get_invoice, invoice_no
    from app.modules.finance.invoices.journal_link import KIND
    kind = KIND.get(je.ref_bill_type)
    invoice = get_invoice(kind, je.ref_bill_id) if kind and je.ref_bill_id else None
    what = f"JE: {je.voucher_no}" + (f", invoice {invoice_no(kind, invoice)}" if invoice else "")

    for jel in je.lines:
        if is_bulk_docket and jel.account_type == "CC" and jel.cc_id:
            orig = jel.cc.cc_code if getattr(jel, "cc", None) else str(jel.cc_id)
            for side, amt in (("Dr", _d(jel.debit_amount)), ("Cr", _d(jel.credit_amount))):
                if amt > 0:
                    lines.append(_cc_line(
                        DOCKET_CLEARING_CC, side, amt,
                        project_code=je.project_code,
                        source_line_id=jel.id,
                        narration=f"JB {je.voucher_no}: docket expense {orig} reimbursed (booked on the docket)",
                    ))
            continue
        if jel.account_type == "CC" and jel.cc_id:
            if _d(jel.debit_amount) > 0:
                lines.append({
                    "account_type": "CC",
                    "cc_id": jel.cc_id,
                    "dr_cr": "Dr",
                    "amount": _d(jel.debit_amount),
                    "project_code": je.project_code,
                    "source_line_id": jel.id,
                    "narration": what,
                })
            if _d(jel.credit_amount) > 0:
                lines.append({
                    "account_type": "CC",
                    "cc_id": jel.cc_id,
                    "dr_cr": "Cr",
                    "amount": _d(jel.credit_amount),
                    "project_code": je.project_code,
                    "source_line_id": jel.id,
                    "narration": what,
                })

        elif jel.account_type == "Vendor" and jel.vendor_id:
            if _d(jel.debit_amount) > 0:
                lines.append(_vendor_line(
                    jel.vendor_id, "Dr", _d(jel.debit_amount),
                    project_code=je.project_code,
                    source_line_id=jel.id,
                    narration=what,
                ))
            if _d(jel.credit_amount) > 0:
                lines.append(_vendor_line(
                    jel.vendor_id, "Cr", _d(jel.credit_amount),
                    project_code=je.project_code,
                    source_line_id=jel.id,
                    narration=what,
                ))

        else:
            # a line without an account (or an old free-text client line) can't
            # be in the books: say so instead of leaving the voucher unposted
            raise PostingError(
                f"Journal {je.voucher_no}, line {jel.sl_no}: no CC code or vendor selected"
                + (f" (client '{jel.customer_ref}')" if jel.customer_ref else ""))

    header = {
        "posting_date": je.entry_date,
        "voucher_no": je.voucher_no,
        "project_code": je.project_code,
        "remarks": je.remarks,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 9. Contra Entry
# ---------------------------------------------------------------------------

def _post_contra_entry(source_id):
    from app.models.contraEntry import ContraEntryMaster

    ce = ContraEntryMaster.query.get(source_id)
    if not ce:
        from .posting_engine import PostingError
        raise PostingError(f"ContraEntry {source_id} not found")

    lines = []

    for line in ce.lines:
        if line.dr_cr == "Dr" and _d(line.debit_amount) > 0:
            lines.append(_bank_line(
                line.account_id, "Dr", _d(line.debit_amount),
                project_code=ce.project_code,
                source_line_id=line.id,
                narration=f"CE transfer: {ce.voucher_no}",
            ))
        elif line.dr_cr == "Cr" and _d(line.credit_amount) > 0:
            lines.append(_bank_line(
                line.account_id, "Cr", _d(line.credit_amount),
                project_code=ce.project_code,
                source_line_id=line.id,
                narration=f"CE transfer: {ce.voucher_no}",
            ))

    header = {
        "posting_date": ce.entry_date,
        "voucher_no": ce.voucher_no,
        "project_code": ce.project_code,
        "remarks": ce.remarks,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 10. Debit Note — reduces vendor payable
# ---------------------------------------------------------------------------

def _returned_then_billed(bill, exclude_note):
    """
    Value of goods on this bill that went back to the vendor BEFORE billing and were billed all the same.

    Their cost was already taken back when they were returned (GIN: Dr GRNC / Cr cost), so GRN Clearing
    holds them until the vendor's debit note comes. What earlier debit notes cleared is taken off.
    """
    from sqlalchemy import func
    from app.extensions import db
    from app.models.accounting import AccountingLedger as L, AccountingLedgerLine as LL
    from app.models.brbMaster import BrbItem, BrbMaster
    from app.models.cc_code import CCCode
    from app.models.debitNote import DebitNoteMaster
    from app.models.ginMaster import GinItem, GinMaster
    from app.models.grnMaster import GrnItem, GrnMaster
    from app.models.orderMaster import OrderItem
    from app.models.purchaseBill import PurchaseBillMaster as PB
    from .perpetual_inventory_config import GRNC_CC_CODE

    if not bill or not bill.brr_id:
        return Decimal("0")
    value = func.sum(BrbItem.billing_qty * func.coalesce(OrderItem.rate, 0))
    billed = (db.session.query(GrnItem.order_item_id, value)
              .join(BrbItem, BrbItem.grn_item_id == GrnItem.id).join(OrderItem, OrderItem.id == GrnItem.order_item_id)
              .join(BrbMaster, BrbMaster.id == BrbItem.brb_id).filter(BrbMaster.workflow_status == "Approved")
              .group_by(GrnItem.order_item_id))
    here = {i: _d(v) for i, v in billed.filter(BrbMaster.brr_id == bill.brr_id)}
    if not here:
        return Decimal("0")
    in_books = (L.is_reversal.is_(False), L.is_reversed.is_(False))
    returned = {i: _d(v) for i, v in db.session.query(GinItem.order_item_id, func.sum(LL.amount))
                .join(LL, LL.source_line_id == GinItem.id).join(L, L.id == LL.posting_id)
                .join(GinMaster, GinMaster.id == GinItem.gin_id)
                .filter(L.source_type == "gin", L.source_id == GinMaster.id, *in_books, LL.dr_cr == "Cr",
                        GinMaster.issue_category == "Return_to_Vendor", GinItem.order_item_id.in_(list(here)))
                .group_by(GinItem.order_item_id)}
    if not returned:                                     # nearly every note ends here
        return Decimal("0")
    received = {i: _d(v) for i, v in db.session.query(
                    GrnItem.order_item_id, func.sum(GrnItem.current_received_qty * func.coalesce(OrderItem.rate, 0)))
                .join(GrnMaster, GrnMaster.id == GrnItem.grn_id).join(OrderItem, OrderItem.id == GrnItem.order_item_id)
                .filter(GrnItem.order_item_id.in_(list(returned)), GrnMaster.workflow_status == "Approved")
                .group_by(GrnItem.order_item_id)}
    tax_bills = (PB.workflow_status == "Approved", ~PB.mode.ilike("%proforma%"))
    everywhere = {i: _d(v) for i, v in billed.join(PB, PB.brr_id == BrbMaster.brr_id)
                  .filter(GrnItem.order_item_id.in_(list(returned)), *tax_bills)}
    zero = Decimal("0")
    # returned, less what the vendor still has not billed
    open_ = {i: max(r - max(received.get(i, zero) - everywhere.get(i, zero), zero), zero) for i, r in returned.items()}
    bills = {b for b, in db.session.query(PB.id).join(BrbMaster, BrbMaster.brr_id == PB.brr_id)
             .join(BrbItem, BrbItem.brb_id == BrbMaster.id).join(GrnItem, GrnItem.id == BrbItem.grn_item_id)
             .filter(GrnItem.order_item_id.in_(list(returned)))}
    cleared = {b: _d(v) for b, v in db.session.query(DebitNoteMaster.purchase_bill_id, func.sum(LL.amount))
               .join(L, db.and_(L.source_type == "debit_note", L.source_id == DebitNoteMaster.id))
               .join(LL, LL.posting_id == L.id).join(CCCode, CCCode.id == LL.cc_id)
               .filter(*in_books, LL.dr_cr == "Cr", CCCode.cc_code == GRNC_CC_CODE,
                       DebitNoteMaster.purchase_bill_id.in_(bills), DebitNoteMaster.id != exclude_note)
               .group_by(DebitNoteMaster.purchase_bill_id)}
    of_bill = sum((min(v, here[i]) for i, v in open_.items()), zero) - cleared.get(bill.id, zero)
    of_all = sum(open_.values(), zero) - sum(cleared.values(), zero)
    return max(min(of_bill, of_all), zero).quantize(Decimal("0.01"))


def _post_debit_note(source_id):
    from app.models.debitNote import DebitNoteMaster
    from app.modules.finance.invoices.reasons import MATERIAL_RETURN
    from .perpetual_inventory_config import GRNC_CC_CODE, material_cost_on_receipt

    dn = DebitNoteMaster.query.get(source_id)
    if not dn:
        from .posting_engine import PostingError
        raise PostingError(f"DebitNote {source_id} not found")

    lines = []

    # Dr Vendor (reduce payable)
    total = _d(dn.total_amount)
    if total > 0 and dn.vendor_id:
        lines.append(_vendor_line(
            dn.vendor_id, "Dr", total,
            project_code=dn.project_code,
            narration=f"Debit note {dn.debit_note_no}"
                      + (f", invoice {dn.purchase_bill.purchase_bill_no}" if dn.purchase_bill else ""),
        ))

    # Cr CC-code (expense reversal) per item. Goods returned before they were billed already left the
    # cost: that part clears GRN Clearing instead, or the cost would go down twice.
    on_clearing = (_returned_then_billed(dn.purchase_bill, dn.id)
                   if material_cost_on_receipt() and any(i.reason_code == MATERIAL_RETURN for i in dn.items) else Decimal("0"))
    for item in dn.items:
        amt = _d(item.basic_amount)
        part = min(amt, on_clearing) if item.reason_code == MATERIAL_RETURN else Decimal("0")
        if part > 0:
            on_clearing -= part
            amt -= part
            lines.append(_cc_line(
                GRNC_CC_CODE, "Cr", part,
                project_code=dn.project_code,
                source_line_id=item.id,
                narration=f"Debit note {dn.debit_note_no}: {item.reason}, returned before billing",
            ))
        if amt > 0:
            lines.append(_cc_line(
                item.cc_code, "Cr", amt,
                project_code=dn.project_code,
                source_line_id=item.id,
                narration=f"Debit note {dn.debit_note_no}: {item.reason or item.cc_code}",
            ))

    # Cr GST Input reversal
    for gst in dn.gst_lines:
        if gst.is_selected and _d(gst.gst_amount) > 0:
            gst_cc = _resolve_gst_cc("Input", gst.gst_type) or gst.cc_code
            lines.append(_cc_line(
                gst_cc, "Cr", _d(gst.gst_amount),
                project_code=dn.project_code,
                gst_type=gst.gst_type,
                source_line_id=gst.id,
                narration=f"DN GST reversal {gst.gst_type}",
            ))

    header = {
        "posting_date": dn.entry_date,
        "voucher_no": dn.debit_note_no,
        "project_code": dn.project_code,
        "remarks": dn.remarks,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 11. Credit Note — reduces customer receivable
# ---------------------------------------------------------------------------

def _post_credit_note(source_id):
    from app.models.creditNote import CreditNoteMaster

    cn = CreditNoteMaster.query.get(source_id)
    if not cn:
        from .posting_engine import PostingError
        raise PostingError(f"CreditNote {source_id} not found")

    lines = []

    # Dr CC-code (revenue reversal) per item
    for item in cn.items:
        amt = _d(item.basic_amount)
        if amt > 0:
            lines.append(_cc_line(
                item.cc_code, "Dr", amt,
                project_code=cn.project_code,
                source_line_id=item.id,
                narration=f"Credit note {cn.credit_note_no}: {item.reason or item.cc_code}",
            ))

    # Dr GST Output reversal
    for gst in cn.gst_lines:
        if gst.is_selected and _d(gst.gst_amount) > 0:
            gst_cc = _resolve_gst_cc("Output", gst.gst_type) or gst.cc_code
            lines.append(_cc_line(
                gst_cc, "Dr", _d(gst.gst_amount),
                project_code=cn.project_code,
                gst_type=gst.gst_type,
                source_line_id=gst.id,
                narration=f"CN GST reversal {gst.gst_type}",
            ))

    # Cr Customer (reduce receivable) — vendor_id IS the customer (debtor)
    total = _d(cn.total_amount)
    if total > 0 and cn.vendor_id:
        lines.append(_vendor_line(
            cn.vendor_id, "Cr", total,
            project_code=cn.project_code,
            narration=f"Credit note {cn.credit_note_no}"
                      + (f", invoice {cn.sale_bill.sale_bill_no}" if cn.sale_bill else ""),
        ))

    header = {
        "posting_date": cn.entry_date,
        "voucher_no": cn.credit_note_no,
        "project_code": cn.project_code,
        "remarks": cn.remarks,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 12. Petty Cash Docket Voucher
# ---------------------------------------------------------------------------

# Expense Docket → P&L. The docket books the expense (Dr expense CC / Cr Docket
# Clearing); the Bulk Docket journal (entry_mode bulk_docket) books
# Dr Docket Clearing / Cr staff — so the expense is counted once, on the docket.
DOCKET_CLEARING_CC = "DCLR"


def _post_petty_cash_docket(source_id):
    from app.models.pettyCashDocketVoucher import PettyCashDocketVoucher

    pcdv = PettyCashDocketVoucher.query.get(source_id)
    if not pcdv:
        from .posting_engine import PostingError
        raise PostingError(f"PCDV {source_id} not found")

    lines = []

    for detail in pcdv.details:
        amt = _d(detail.amount)
        if amt > 0:
            lines.append(_cc_line(
                detail.cc_code, "Dr", amt,
                project_code=pcdv.project_code,
                source_line_id=detail.id,
                narration=f"PCDV expense: {detail.cc_code}",
            ))

    # Staff spent the money and is reimbursed later through the Bulk Docket
    # journal (Cr staff) + Bill Payment. Until then the amount waits on the
    # Docket Clearing account; the bulk-docket journal debits it back.
    expense = sum((l["amount"] for l in lines), Decimal("0"))
    if expense > 0:
        lines.append(_cc_line(
            DOCKET_CLEARING_CC, "Cr", expense,
            project_code=pcdv.project_code,
            narration=f"Docket expense awaiting reimbursement: {pcdv.voucher_no} ({pcdv.expenses_by})",
        ))

    header = {
        "posting_date": pcdv.voucher_date,
        "voucher_no": pcdv.voucher_no,
        "project_code": pcdv.project_code,
        "remarks": None,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 13. Sale Claim Bill
#     Policy "sale_invoice" (current): no posting — a claim is not revenue.
#     Policy "claim_bill" (old): Dr UWIP / Cr Revenue CCs (per item).
# ---------------------------------------------------------------------------

def _post_sale_claim_bill(source_id):
    from .revenue_policy import REVENUE_RECOGNITION_EVENT, revenue_at_certification
    from app.models.billingMaster import BillingMaster, BillingBoqItem
    if revenue_at_certification():
        # a claim is not revenue. One made from an uncertified statement takes its work off
        # the hold: from here it waits for the client like any other claim.
        bill = BillingMaster.query.get(source_id)
        lines = _hold_release_lines(bill, "Held work claimed again") if bill else []
        return ({"posting_date": bill.billing_date, "voucher_no": bill.erp_no, "project_code": bill.project_code,
                 "remarks": bill.note}, lines) if lines else (None, [])
    if REVENUE_RECOGNITION_EVENT != "claim_bill":
        return None, []

    bill = BillingMaster.query.get(source_id)
    if not bill:
        from .posting_engine import PostingError
        raise PostingError(f"BillingMaster (claim) {source_id} not found")

    from .posting_engine import PostingError

    lines = []
    total = _d(bill.this_bill_claim)

    if total > 0:
        lines.append(_cc_line(
            "UWIP", "Dr", total,
            project_code=bill.project_code,
            narration=f"Claim bill WIP: {bill.erp_no}",
        ))

        # Cr Revenue per item CC (BillingItem + BillingBoqItem)
        revenue_total = Decimal("0")
        for item in bill.items:
            amt = _d(item.amount)
            if amt > 0 and item.cc_code:
                lines.append(_cc_line(
                    item.cc_code, "Cr", amt,
                    project_code=bill.project_code,
                    source_line_id=item.id,
                    narration=f"Claim revenue: {bill.erp_no}",
                ))
                revenue_total += amt

        boq_items = BillingBoqItem.query.filter_by(billing_id=bill.id).all()
        for item in boq_items:
            amt = _d(item.amount)
            if amt > 0 and item.cc_code:
                lines.append(_cc_line(
                    item.cc_code, "Cr", amt,
                    project_code=bill.project_code,
                    source_line_id=item.id,
                    narration=f"Claim revenue (BOQ): {bill.erp_no}",
                ))
                revenue_total += amt

        # If item CCs don't cover the full claim total, post remainder to UWIP
        # (self-balancing fallback — should not happen with well-formed bills)
        diff = total - revenue_total
        if diff > Decimal("0.01"):
            lines.append(_cc_line(
                "UWIP", "Cr", diff,
                project_code=bill.project_code,
                narration=f"Claim unallocated balance: {bill.erp_no}",
            ))

    header = {
        "posting_date": bill.billing_date,
        "voucher_no": bill.erp_no,
        "project_code": bill.project_code,
        "remarks": bill.note,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 14. Sale Certified Bill — revenue is recognised here (policy "certified_bill")
#     Dr UWIP (unbilled revenue) / Cr revenue CC, certified value excl. GST.
#     The Sale Invoice later moves it to the customer (Dr Customer / Cr UWIP).
# ---------------------------------------------------------------------------

def _so_revenue_split(so_id):
    """{revenue cc: share} from the sale order rows (items + BOQ items)."""
    from app.extensions import db
    if not so_id:
        return {}
    tot = {}
    for table in ("og_sale_order_items", "og_sale_order_boq_items"):
        for cc, amt in db.session.execute(db.text(
                f"SELECT UPPER(TRIM(cc_code)), SUM(amount) FROM {table} "
                f"WHERE og_sale_order_id = :so AND cc_code IS NOT NULL GROUP BY 1"), {"so": so_id}).all():
            tot[cc] = tot.get(cc, Decimal("0")) + _d(amt)
    tot = {cc: v for cc, v in tot.items() if v > 0}
    total = sum(tot.values(), Decimal("0"))
    return {cc: v / total for cc, v in tot.items()}


def _certified_revenue_rows(bill):
    """
    [(cc, amount, source_line_id)] for a certified bill's value. A row's own
    CC is used when it carries one; rows without a CC (most BOQ rows) take
    the sale order's revenue CCs in proportion to the order rows.
    Negative rows (deductions) take their amount off again, so a CC can be negative.
    """
    from app.models.billingMaster import BillingBoqItem
    from .posting_engine import PostingError
    rows = [(i.cc_code, _d(i.amount), i.id) for i in bill.items]
    rows += [(i.cc_code, _d(i.amount), i.id) for i in BillingBoqItem.query.filter_by(billing_id=bill.id).all()]
    out, untagged = {}, Decimal("0")
    for cc, amt, _sid in rows:
        if not amt:
            continue
        if cc:
            k = cc.strip().upper()
            out[k] = out.get(k, Decimal("0")) + amt
        else:
            untagged += amt
    if untagged:
        split = _so_revenue_split(bill.og_sale_order_id)
        if not split:
            raise PostingError(
                f"Certified bill {bill.erp_no}: rows without a revenue CC and sale order "
                f"{bill.og_sale_order_erp_no or bill.og_sale_order_id} has no revenue CC on its rows")
        parts = _split_by_weight(untagged, list(split.items()))
        for cc, amt in parts:
            out[cc] = out.get(cc, Decimal("0")) + amt
    return [(cc, amt) for cc, amt in out.items() if amt]


def _hold_releases_for_bill(bill):
    """
    {hold cc: amount} this bill takes off the held work. A row is never released for more
    than the bill's own qty of that line (certified bills made the old way could be edited).
    """
    from app.models.uncertainAllocation import UncertainAllocationLine, UncertifiedHoldRelease
    from app.models.billingMaster import BillingBoqItem
    from app.modules.project_mgmt.custom_billing.signed_qty import clamp
    from .revenue_policy import UA_HOLD_FIELDS
    rels = (UncertifiedHoldRelease.query.filter_by(bill_id=bill.id)
            .join(UncertainAllocationLine, UncertainAllocationLine.id == UncertifiedHoldRelease.ua_line_id)
            .with_entities(UncertifiedHoldRelease, UncertainAllocationLine.boq_sl_no)
            .order_by(UncertifiedHoldRelease.id).all())
    if not rels:
        return {}
    left = {}
    for typ, rows in (("item", bill.items), ("boq_item", BillingBoqItem.query.filter_by(billing_id=bill.id).all())):
        for i in rows:
            left[(typ, i.sl_no)] = left.get((typ, i.sl_no), Decimal("0")) + _d(i.claim_qty)
    out = {}
    for r, sl_no in rels:
        k = (r.item_type or "item", sl_no)
        qty = clamp(_d(r.qty), left.get(k, Decimal("0")))
        left[k] = left.get(k, Decimal("0")) - qty
        amt = (qty * _d(r.rate)).quantize(Decimal("0.01"))
        cc = UA_HOLD_FIELDS.get(r.hold_field)
        if cc and amt:
            out[cc] = out.get(cc, Decimal("0")) + amt
    return {cc: amt for cc, amt in out.items() if amt}


def _hold_release_lines(bill, why):
    """Dr hold CCs / Cr UHLD: the held work on this bill is no longer on hold."""
    from .revenue_policy import UNCERTIFIED_HELD_CC
    released = _hold_releases_for_bill(bill)
    if not released:
        return []
    total = sum(released.values(), Decimal("0"))
    return [_signed_cc_line(cc, "Dr", amt, project_code=bill.project_code, narration=f"{why}: {bill.erp_no}")
            for cc, amt in released.items()] + ([
        _signed_cc_line(UNCERTIFIED_HELD_CC, "Cr", total, project_code=bill.project_code,
                        narration=f"Uncertified hold released: {bill.erp_no}")] if total else [])


def _post_sale_certified_bill(source_id):
    from app.models.billingMaster import BillingMaster
    from .revenue_policy import revenue_at_certification
    if not revenue_at_certification():
        return None, []
    bill = BillingMaster.query.get(source_id)
    if not bill:
        from .posting_engine import PostingError
        raise PostingError(f"Certified bill {source_id} not found")

    revenue = _certified_revenue_rows(bill)
    total = sum((a for _, a in revenue), Decimal("0"))
    if not revenue:
        return None, []
    # a bill that is negative as a whole takes certified work back: Cr UWIP / Dr revenue
    lines = [_signed_cc_line(
        "UWIP", "Dr", total, project_code=bill.project_code,
        narration=f"Certified work, not yet invoiced: {bill.erp_no}",
    )] if total else []
    for cc, amt in revenue:
        lines.append(_signed_cc_line(
            cc, "Cr", amt, project_code=bill.project_code,
            narration=f"Revenue on certification: {bill.erp_no}",
        ))

    # Certified straight from an uncertified statement's holds (before 31-12-2026): the held
    # amounts were already revenue (Uncertified Sale), so it MOVES to certified sale.
    # Held work now comes back on a new claim, which releases the hold itself.
    lines += _hold_release_lines(bill, "Hold certified (moves to certified sale)")
    header = {
        "posting_date": bill.billing_date,
        "voucher_no": bill.erp_no,
        "project_code": bill.project_code,
        "remarks": bill.note,
    }
    return header, lines


# ---------------------------------------------------------------------------
# 15. Uncertified Statement — reclassify UWIP → hold CCs
# ---------------------------------------------------------------------------

def _post_uncertified_holds(source_id, hold_fields):
    """
    Revenue-at-certification: the statement explains the uncertified part of
    each certified bill line. Amounts held (qty × rate per field) are
    recognised as uncertified sale, each on its own CC:
        Dr UHLD (uncertified work held, asset)
        Cr SAMD / SNBQ / SUSW / SFWN (P&L: Revenue › Uncertified Sale)
    Over-billing / calculation mistakes are not revenue — not posted.
    """
    from app.models.uncertainAllocation import UncertainAllocationMaster
    ua = UncertainAllocationMaster.query.get(source_id)
    if not ua:
        from .posting_engine import PostingError
        raise PostingError(f"UncertifiedStatement {source_id} not found")

    totals = {cc: Decimal("0") for cc in hold_fields.values()}
    for line in ua.lines:
        rate = _d(line.unit_rate)
        for field, cc in hold_fields.items():
            qty = _d(getattr(line, field, 0))
            if qty and rate > 0:        # negative: a deduction that is held, it lowers the uncertified sale
                totals[cc] += (qty * rate).quantize(Decimal("0.01"))
    total = sum(totals.values(), Decimal("0"))
    if not any(totals.values()):
        return None, []
    from .revenue_policy import UNCERTIFIED_HELD_CC
    lines = [_signed_cc_line(UNCERTIFIED_HELD_CC, "Dr", total, project_code=ua.project_code,
                             narration=f"Uncertified work held: {ua.ua_no}")] if total else []
    lines += [_signed_cc_line(cc, "Cr", amt, project_code=ua.project_code,
                              narration=f"Uncertified sale: {ua.ua_no}")
              for cc, amt in totals.items() if amt]
    header = {
        "posting_date": ua.ua_date,
        "voucher_no": ua.ua_no,
        "project_code": ua.project_code,
        "remarks": ua.remarks,
    }
    return header, lines


_UA_FIELD_TO_CC = {
    "certified_hold_amendment_pending":  "SAMD",
    "non_boq_items_rate":                "SNBQ",
    "hold_work":                         "SUSW",
    "hold_for_full_work_not_completed":  "SFWN",
}

def _post_uncertified_statement(source_id):
    from .revenue_policy import REVENUE_RECOGNITION_EVENT, revenue_at_certification, UA_HOLD_FIELDS
    if revenue_at_certification():
        return _post_uncertified_holds(source_id, UA_HOLD_FIELDS)
    if REVENUE_RECOGNITION_EVENT != "claim_bill":
        return None, []
    from app.models.uncertainAllocation import (
        UncertainAllocationMaster, UncertainAllocationLine,
    )

    ua = UncertainAllocationMaster.query.get(source_id)
    if not ua:
        from .posting_engine import PostingError
        raise PostingError(f"UncertifiedStatement {source_id} not found")

    lines = []
    cc_totals = {cc: Decimal("0") for cc in _UA_FIELD_TO_CC.values()}

    for line in ua.lines:
        rate = _d(line.unit_rate)
        for field, cc_code in _UA_FIELD_TO_CC.items():
            qty = _d(getattr(line, field, 0))
            if qty > 0 and rate > 0:
                cc_totals[cc_code] += qty * rate

    total_reclassified = Decimal("0")
    for cc_code, amount in cc_totals.items():
        if amount > 0:
            lines.append(_cc_line(
                cc_code, "Dr", amount,
                project_code=ua.project_code,
                narration=f"US reclassify from UWIP: {ua.ua_no}",
            ))
            total_reclassified += amount

    if total_reclassified > 0:
        # Guard: total reclassified must not exceed the UA's own declared difference
        ua_difference = _d(ua.total_difference)
        if ua_difference > 0 and total_reclassified > ua_difference:
            from .posting_engine import PostingError
            raise PostingError(
                f"UA {ua.ua_no}: total reclassified ({total_reclassified}) exceeds "
                f"UA difference ({ua_difference}). Justification fields sum too high."
            )

        lines.append(_cc_line(
            "UWIP", "Cr", total_reclassified,
            project_code=ua.project_code,
            narration=f"US reclassify to hold CCs: {ua.ua_no}",
        ))

    header = {
        "posting_date": ua.ua_date,
        "voucher_no": ua.ua_no,
        "project_code": ua.project_code,
        "remarks": ua.remarks,
    }
    return header, lines


# ---------------------------------------------------------------------------
# Registry
# ---------------------------------------------------------------------------

def _post_grn(source_id):
    from .stock_posting_rules import post_grn_accounting
    return post_grn_accounting(source_id)


def _post_gin(source_id):
    from .stock_posting_rules import post_gin_accounting
    return post_gin_accounting(source_id)


_POSTING_RULES = {
    "purchase_bill": _post_purchase_bill,
    "payment_voucher": _post_payment_voucher,
    "bill_payment": _post_bill_payment_receipt,
    "advance_adjustment": _post_advance_adjustment,
    "sale_bill": _post_sale_bill,
    "sale_receipt_billing": _post_sale_receipt_billing,
    "journal_entry": _post_journal_entry,
    "contra_entry": _post_contra_entry,
    "debit_note": _post_debit_note,
    "credit_note": _post_credit_note,
    "petty_cash_docket": _post_petty_cash_docket,   # expense in P&L from the docket (Cr Docket Clearing)
    "grn": _post_grn,
    "gin": _post_gin,
    "sale_claim_bill": _post_sale_claim_bill,
    "sale_certified_bill": _post_sale_certified_bill,
    "uncertified_statement": _post_uncertified_statement,
    "asset_disposal": lambda source_id: _post_asset_disposal(source_id),
    # item loans on the inter-project loan GIN: cost moves through ITRC (asset_management/item_loans.py)
    "asset_receipt": lambda source_id: _item_loan_rule("receipt_lines", source_id),
    "asset_loan_return": lambda source_id: _item_loan_rule("return_lines", source_id),
}


def _item_loan_rule(fn, source_id):
    from app.modules.asset_management import item_loans
    return getattr(item_loans, fn)(source_id)


def _post_asset_disposal(source_id):
    """Asset disposal at batch cost: Dr disposal-loss CC / Cr Asset Code CC
    (rule lives with the asset module: asset_management/disposals.py)."""
    from app.modules.asset_management.disposals import posting_lines
    return posting_lines(source_id)


def get_posting_rules(source_type):
    return _POSTING_RULES.get(source_type)


# All supported source types
SOURCE_TYPES = list(_POSTING_RULES.keys())
