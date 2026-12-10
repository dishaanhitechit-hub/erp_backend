"""
Project analysis columns for the Central Accounting P&L (Budget vs Actual).

For every P&L account (CC code) — READ ONLY, each figure from its own module:

  income accounts (revenue CCs)
    budget    approved sale orders, value EXCL. GST, per order-row revenue CC
              (approved amendments already update the sale order)
    workDone  certified value (approved Certified Bills), put on the sale
              order's revenue CC in proportion to the order rows
    billed    Sale Invoice rows, basic value (proforma excluded)
  expense accounts
    budget    latest APPROVED budget per sale order (direct CC lines +
              project / employee overheads), or its latest draft when none
              is approved (flagged in meta); not date-filtered — a budget
              covers the whole contract
    workDone  cost incurred = ledger actual + services received on SRN but
              not yet billed (material is already costed on receipt)
    billed    vendor bills (basic, per bill row CC, proforma excluded)
              + costs booked directly: petty-cash dockets, journals,
              payment vouchers, debit notes (ledger)
    stock     material received and not yet issued per stock ledger (memo,
              as of to_date)

Actual stays the ledger figure computed by get_profit_loss.
"""

from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func, case

from app.extensions import db


def _d(v):
    return Decimal(str(v or 0))


def _f(v):
    v = round(float(v or 0), 2)
    return v if v else None


def _budget_maps(project_code):
    """{cc: amount} from the latest approved budget per sale order + meta."""
    from app.models.budget import BudgetMaster, BudgetItem, BudgetItemCCCode

    q = BudgetMaster.query.filter(BudgetMaster.status != "Deleted")
    if project_code:
        q = q.filter(BudgetMaster.project_code == project_code)
    budgets = q.order_by(BudgetMaster.budget_date.desc(), BudgetMaster.id.desc()).all()

    # Per sale order: the latest APPROVED budget; when a sale order has none
    # yet, its latest draft / pending one (flagged "draft" — never a
    # rejected or cancelled budget).
    chosen, meta, seen = [], [], set()
    for approved_pass in (True, False):
        for b in budgets:                      # newest first → first per sale order wins
            key = (b.project_code, b.sale_order_id or b.sale_order_no)
            if key in seen:
                continue
            ok = (b.workflow_status == "Approved") if approved_pass else \
                (b.workflow_status not in ("Rejected", "Cancelled", "Deleted"))
            if ok:
                seen.add(key)
                chosen.append(b)
    for b in budgets:
        meta.append({
            "budgetNo": b.budget_no, "projectCode": b.project_code, "saleOrderNo": b.sale_order_no,
            "status": b.workflow_status, "date": b.budget_date.isoformat() if b.budget_date else None,
            "used": ("approved" if b.workflow_status == "Approved" else "draft") if b in chosen else None,
            "total": float(b.grand_total or 0),
        })

    out = defaultdict(Decimal)
    ids = [b.id for b in chosen]
    if ids:
        rows = (db.session.query(BudgetItemCCCode.cc_code, func.sum(BudgetItemCCCode.cc_total))
                .join(BudgetItem, BudgetItem.id == BudgetItemCCCode.budget_item_id)
                .filter(BudgetItem.budget_id.in_(ids))
                .group_by(BudgetItemCCCode.cc_code).all())
        for code, amt in rows:
            # DRCW (Composite Work Charges) is the budget screen's read-only sum
            # of the other direct CCs — adding it would count them twice.
            if code and code.strip().upper() != "DRCW":
                out[code.strip().upper()] += _d(amt)
        for b in chosen:
            od = b.overhead_data or {}
            for e in (od.get("projectOverhead") or []) + (od.get("employeeOverhead") or []):
                code = (e.get("ccCode") or "").strip().upper()
                if code:
                    out[code] += _d(e.get("estimatedCost"))
    return out, meta


def _sale_order_cc_split(project_code):
    """{sale_order_id: {cc: share}} and {cc: order value excl GST}."""
    from app.models.ogSaleOrder import OgSaleOrderMaster
    q = db.session.query(OgSaleOrderMaster.id).filter(
        OgSaleOrderMaster.workflow_status == "Approved", OgSaleOrderMaster.status == "Active")
    if project_code:
        q = q.filter(OgSaleOrderMaster.project_code == project_code)
    so_ids = [r[0] for r in q.all()]
    per_so = defaultdict(lambda: defaultdict(Decimal))
    if so_ids:
        for table in ("og_sale_order_items", "og_sale_order_boq_items"):
            for so_id, cc, amt in db.session.execute(db.text(
                    f"SELECT og_sale_order_id, UPPER(TRIM(cc_code)), SUM(amount) FROM {table} "
                    f"WHERE og_sale_order_id = ANY(:ids) AND cc_code IS NOT NULL GROUP BY 1, 2"),
                    {"ids": so_ids}).all():
                per_so[so_id][cc] += _d(amt)
    budget = defaultdict(Decimal)
    shares = {}
    for so_id, ccs in per_so.items():
        tot = sum(ccs.values(), Decimal("0"))
        shares[so_id] = {cc: (v / tot) for cc, v in ccs.items()} if tot else {}
        for cc, v in ccs.items():
            budget[cc] += v
    return shares, budget


def _certified_by_cc(project_code, from_date, to_date, shares):
    from app.models.billingMaster import BillingMaster
    q = db.session.query(BillingMaster.og_sale_order_id, func.sum(BillingMaster.this_bill_claim)).filter(
        BillingMaster.mode == "sale_certified_bill", BillingMaster.workflow_status == "Approved")
    if project_code:
        q = q.filter(BillingMaster.project_code == project_code)
    if from_date:
        q = q.filter(BillingMaster.billing_date >= from_date)
    if to_date:
        q = q.filter(BillingMaster.billing_date <= to_date)
    out, unassigned = defaultdict(Decimal), Decimal("0")
    for so_id, amt in q.group_by(BillingMaster.og_sale_order_id).all():
        sh = shares.get(so_id)
        if not sh:
            unassigned += _d(amt)
            continue
        for cc, s in sh.items():
            out[cc] += _d(amt) * s
    return out, unassigned


def _sale_billed_by_cc(project_code, from_date, to_date):
    from app.models.saleBill import SaleBillMaster, SaleBillItem
    q = (db.session.query(func.upper(SaleBillItem.cc_code), func.sum(SaleBillItem.basic_amount))
         .join(SaleBillMaster, SaleBillMaster.id == SaleBillItem.sale_bill_id)
         .filter(SaleBillMaster.workflow_status == "Approved", ~SaleBillMaster.mode.ilike("%proforma%")))
    if project_code:
        q = q.filter(SaleBillMaster.project_code == project_code)
    if from_date:
        q = q.filter(SaleBillMaster.invoice_date >= from_date)
    if to_date:
        q = q.filter(SaleBillMaster.invoice_date <= to_date)
    return {cc: _d(a) for cc, a in q.group_by(func.upper(SaleBillItem.cc_code)).all() if cc}


def _purchase_billed_by_cc(project_code, from_date, to_date):
    """Vendor bills (basic per row CC) + costs booked directly in the ledger."""
    from app.models.purchaseBill import PurchaseBillMaster, PurchaseBillItem
    from app.models.accounting import AccountingLedger, AccountingLedgerLine
    from app.models.cc_code import CCCode

    out = defaultdict(Decimal)
    q = (db.session.query(func.upper(PurchaseBillItem.cc_code), func.sum(PurchaseBillItem.basic_amount))
         .join(PurchaseBillMaster, PurchaseBillMaster.id == PurchaseBillItem.purchase_bill_id)
         .filter(PurchaseBillMaster.workflow_status == "Approved", ~PurchaseBillMaster.mode.ilike("%proforma%")))
    if project_code:
        q = q.filter(PurchaseBillMaster.project_code == project_code)
    if from_date:
        q = q.filter(PurchaseBillMaster.processing_date >= from_date)
    if to_date:
        q = q.filter(PurchaseBillMaster.processing_date <= to_date)
    for cc, amt in q.group_by(func.upper(PurchaseBillItem.cc_code)).all():
        if cc:
            out[cc] += _d(amt)

    net = func.sum(case((AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
                        else_=-AccountingLedgerLine.amount))
    lq = (db.session.query(func.upper(CCCode.cc_code), net)
          .join(CCCode, CCCode.id == AccountingLedgerLine.cc_id)
          .join(AccountingLedger, AccountingLedger.id == AccountingLedgerLine.posting_id)
          .filter(AccountingLedgerLine.account_type == "CC",
                  AccountingLedger.is_reversal.is_(False), AccountingLedger.is_reversed.is_(False),
                  AccountingLedger.source_type.in_(
                      ("petty_cash_docket", "journal_entry", "payment_voucher", "debit_note"))))
    if project_code:
        lq = lq.filter(AccountingLedger.project_code == project_code)
    if from_date:
        lq = lq.filter(AccountingLedger.posting_date >= from_date)
    if to_date:
        lq = lq.filter(AccountingLedger.posting_date <= to_date)
    for cc, amt in lq.group_by(func.upper(CCCode.cc_code)).all():
        out[cc] += _d(amt)
    return out


def _services_unbilled_by_cc(project_code, from_date, to_date):
    """SRN value (qty x work-order rate) received but not yet on an approved bill."""
    sql = """
        SELECT UPPER(c.cc_code) cc,
               SUM((si.current_received_qty - COALESCE(b.billed, 0)) * COALESCE(pi.rate, 0)) v
        FROM srn_items si
        JOIN srn_master s ON s.id = si.srn_id AND s.workflow_status = 'Approved'
        LEFT JOIN pw_order_items pi ON pi.id = si.pw_order_item_id
        LEFT JOIN items it ON it.item_code = pi.item_code
        LEFT JOIN cc_codes c ON c.id = it.cc_code_id
        LEFT JOIN (SELECT bi.srn_item_id, SUM(bi.billing_qty) billed FROM brb_items bi
                   JOIN brb_master bm ON bm.id = bi.brb_id AND bm.workflow_status = 'Approved'
                   JOIN purchase_bill_master pb ON pb.brr_id = bm.brr_id AND pb.workflow_status = 'Approved'
                   GROUP BY bi.srn_item_id) b ON b.srn_item_id = si.id
        WHERE 1 = 1 {p} {f} {t}
        GROUP BY 1"""
    params = {}
    p = f = t = ""
    if project_code:
        p, params["p"] = "AND s.project_code = :p", project_code
    if from_date:
        f, params["f"] = "AND s.srn_date >= :f", from_date
    if to_date:
        t, params["t"] = "AND s.srn_date <= :t", to_date
    out = {}
    for cc, v in db.session.execute(db.text(sql.format(p=p, f=f, t=t)), params).all():
        if cc and v and float(v) > 0:
            out[cc] = _d(v)
    return out


def _stock_by_cc(project_code, to_date):
    from app.models.stockLedger import StockLedger as SL
    from app.models.item import Item
    from app.models.cc_code import CCCode
    sq = db.session.query(func.max(SL.id).label("max_id"))
    if project_code:
        sq = sq.filter(SL.project_code == project_code)
    if to_date:
        sq = sq.filter(SL.transaction_date <= to_date)
    sq = sq.group_by(SL.item_id, SL.project_code, SL.location_id).subquery()
    rows = (db.session.query(SL.item_code, SL.running_value)
            .join(sq, SL.id == sq.c.max_id).filter(SL.running_qty > 0).all())
    codes = {r.item_code for r in rows if r.item_code}
    item_cc = {}
    if codes:
        for code, cc in (db.session.query(Item.item_code, CCCode.cc_code)
                         .join(CCCode, CCCode.id == Item.cc_code_id)
                         .filter(Item.item_code.in_(list(codes))).all()):
            item_cc[code] = cc.upper()
    out = defaultdict(Decimal)
    for r in rows:
        out[item_cc.get(r.item_code, "DRMC")] += _d(r.running_value)
    return out


def get_pl_analysis(project_code, from_date, to_date, actual_by_cc, income_ccs):
    """
    {cc_code: {budget, workDone, billed, stock}} for P&L rows, plus meta.
    actual_by_cc: {cc_code: natural-side actual} from the P&L itself.
    income_ccs:   set of income CC codes.
    """
    exp_budget, budgets = _budget_maps(project_code)
    shares, sale_budget = _sale_order_cc_split(project_code)
    certified, cert_unassigned = _certified_by_cc(project_code, from_date, to_date, shares)
    sale_billed = _sale_billed_by_cc(project_code, from_date, to_date)
    pur_billed = _purchase_billed_by_cc(project_code, from_date, to_date)
    srn_open = _services_unbilled_by_cc(project_code, from_date, to_date)
    stock = _stock_by_cc(project_code, to_date)

    out = {}
    codes = set(actual_by_cc) | set(exp_budget) | set(sale_budget) | set(certified) | set(sale_billed) \
        | set(pur_billed) | set(srn_open) | set(stock)
    for cc in codes:
        if cc in income_ccs:
            out[cc] = {"budget": _f(sale_budget.get(cc)), "workDone": _f(certified.get(cc)),
                       "billed": _f(sale_billed.get(cc)), "stock": None}
        else:
            work = _d(actual_by_cc.get(cc)) + srn_open.get(cc, Decimal("0"))
            out[cc] = {"budget": _f(exp_budget.get(cc)), "workDone": _f(work),
                       "billed": _f(pur_billed.get(cc)), "stock": _f(stock.get(cc))}
    meta = {
        "budgets": budgets,
        "budgetsApprovedUsed": sum(1 for b in budgets if b["used"] == "approved"),
        "budgetsDraftUsed": [b["budgetNo"] for b in budgets if b["used"] == "draft"],
        "certifiedWithoutRevenueCc": _f(cert_unassigned),
        "note": ("Budget: latest approved budget per sale order — or its latest draft when none is "
                 "approved yet (flagged) — for the whole contract, not date-filtered. "
                 "Sale budget = approved sale orders excl. GST. Work Done: income = certified, "
                 "expense = cost incurred incl. services received not yet billed. Billed: invoices / "
                 "vendor bills + directly booked costs. Stock: material not yet issued (memo)."),
    }
    return out, meta
