from datetime import datetime
from decimal import Decimal
from sqlalchemy import func, case, literal_column, and_

from app.extensions import db
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.budget import BudgetMaster, BudgetItem, BudgetItemCCCode
from app.models.accounting import AccountingLedger, AccountingLedgerLine
from app.models.cc_code import CCCode

from app.models.purchaseBill import PurchaseBillMaster, PurchaseBillItem
from app.response import res


def _parse_date(val):
    if not val:
        return None
    try:
        return datetime.strptime(str(val).strip(), "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


# ── Approved PL_Format rows → real COA codes ───────────────────────────────
# The business format (frontend profitLoss.config.js) still uses the original
# row codes (IR* / IO* / CR*); the COA was later renamed (PO* / EO* / OF*).
# Each format row reads the CCs listed here, so the statement keeps its
# approved layout while every value comes from a real ledger account.
# Any P&L CC with activity that is not mapped lands on OTHX / OTHI, so the
# statement always ties to the accounting P&L.
_FORMAT_MAP = {
    # A. Sale — actual = invoiced revenue (Sale Invoice), never orders/claims
    "CRIN": ["SRCW", "OPMT", "SMCR", "SMSP", "SPMC"],
    "CRHL": [], "CRAP": [], "UCAP": [], "WIPS": [], "INOC": [],
    "OTHI": [],   # other income: filled with every unmapped income CC
    # B.1 Direct
    "DRCW": ["DRCW"], "DRMC": ["DRMC"], "DRFD": ["DRFD"], "DRMH": ["DRMH"],
    "DRUS": ["DRUS"], "DRMR": ["DRMR"], "DRLC": ["DRLC"], "DRLS": ["DRLS"],
    "DRMS": ["DRMS"],
    # B.2.1 Project overhead
    "IRDC": ["PODC"], "IRAD": ["POAD"], "IRLE": ["POLE"], "IRFS": ["POFS"],
    "IRMR": ["POMR"], "IRLU": ["POLU"], "IRMT": ["POMT"], "IRPS": ["POPS"],
    "IRSD": ["POSD"], "IRIM": ["POIM"], "IRIL": ["POIL"], "IRFM": ["POFM"],
    "IRTT": ["POTT"], "IRLH": ["POLH"], "IRLM": ["POLM"], "IRLT": ["POLT"],
    # B.2.2 Employee overhead
    "IOFM": ["EOFM"], "IOHR": ["EOHR"], "IOME": ["EOME"], "IOMS": ["EOMS"],
    "IOMB": ["EOMB"], "IOSS": ["EOSS"], "IOVR": ["EOVR"], "IOTV": ["EOTV"],
    # B.2.3 Office overhead
    "IOCR": ["IOCR", "EOCR"], "CRBC": ["OFBC"], "CRBD": ["OFBP"], "CRCC": ["OFCF"],
    "CRDR": ["OFDR"], "CRES": ["OFPF"], "CRIC": ["INSC", "OFIN"], "CRIP": ["OFIP"],
    "CRLC": ["EOLC"], "CRPF": ["EPFE"], "CRIT": ["CRIT"],
    "OTHX": [],   # other expenses: every unmapped expense CC (round-off, discounts …)
}

_SALE_CODES = {"CRIN", "CRHL", "CRAP", "UCAP", "WIPS", "INOC", "OTHI"}
_MEMO_SALE_CODES = {"CRHL", "CRAP", "UCAP", "WIPS"}   # pipeline only — never revenue
_ALL_CODES = list(_FORMAT_MAP.keys())

_UA_HOLD_FIELDS = {
    "CRAP": ("certified_hold_amendment_pending",),
    "UCAP": ("non_boq_items_rate",),
    "CRHL": ("hold_work", "hold_for_full_work_not_completed"),
}


def _pl_cc_index():
    """{cc_code: is_income} for every P&L account (pl_linked or in a P&L group)."""
    from app.models.category_group import GroupMaster
    groups = {g.id: g for g in GroupMaster.query.all()}

    def income(g):
        if g is None:
            return False
        if g.pl_section:
            return g.pl_section == "Income"
        return any(k in (g.group_name or "").lower() for k in ("revenue", "income", "sales"))

    out = {}
    for cc in CCCode.query.all():
        g = groups.get(cc.pl_group_id) if cc.pl_linked else groups.get(cc.group_id)
        if cc.pl_linked or (g is not None and g.head_under == "Profit & Loss"):
            out[cc.cc_code.upper()] = income(g)
    return out


def _ledger_net_by_cc(project_code=None, from_date=None, to_date=None):
    """{cc_code: Dr - Cr} from the central ledger (cancelled pairs excluded)."""
    q = (
        db.session.query(
            func.upper(CCCode.cc_code),
            func.coalesce(func.sum(case(
                (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
                else_=-AccountingLedgerLine.amount,
            )), 0),
        )
        .join(CCCode, AccountingLedgerLine.cc_id == CCCode.id)
        .join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id)
        .filter(
            AccountingLedgerLine.account_type == "CC",
            and_(AccountingLedger.is_reversal.is_(False), AccountingLedger.is_reversed.is_(False)),
        )
        .group_by(func.upper(CCCode.cc_code))
    )
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)
    if from_date:
        q = q.filter(AccountingLedger.posting_date >= from_date)
    if to_date:
        q = q.filter(AccountingLedger.posting_date <= to_date)
    return {code: float(net or 0) for code, net in q.all()}


def _actual_from_ledger(project_code=None, from_date=None, to_date=None):
    """
    Actual column, per format row: NET ledger amount in its natural sign
    (income = Cr - Dr, expense = Dr - Cr) — so credit notes, vendor returns
    and price savings reduce the figure instead of being ignored.
    """
    net = _ledger_net_by_cc(project_code, from_date, to_date)
    pl_index = _pl_cc_index()
    mapped = {c for codes in _FORMAT_MAP.values() for c in codes}
    result = {}

    # Revenue at certification: held amounts from approved uncertified
    # statements are recognised (Dr hold CC / Cr Uncertified Sale income), so
    # the format's hold rows show the ledger hold balances as revenue, and the
    # Uncertified Sale income CC is not repeated under Other Income.
    from app.modules.finance.accounting.revenue_policy import revenue_at_certification
    if revenue_at_certification():
        # hold CCs are income (credit balance = recognised uncertified sale)
        hold_rows = {"CRAP": ["SAMD"], "UCAP": ["SNBQ"], "CRHL": ["SUSW", "SFWN"]}
        for row, codes in hold_rows.items():
            vals = [net[c] for c in codes if c in net]
            if vals:
                result[row] = -sum(vals)
            mapped |= set(codes)

    for row, codes in _FORMAT_MAP.items():
        if row in _MEMO_SALE_CODES:
            continue
        sign = -1 if row in _SALE_CODES else 1
        vals = [net[c] for c in codes if c in net]
        if vals:
            result[row] = sign * sum(vals)
    # every P&L account with activity that the format does not list
    for code, value in net.items():
        if code in mapped or code not in pl_index or not value:
            continue
        key = "OTHI" if pl_index[code] else "OTHX"
        result[key] = result.get(key, 0.0) + (-value if pl_index[code] else value)
    return result


def _work_done_memo(project_code=None, from_date=None, to_date=None):
    """
    Sale-side Work Done (memo — NOT revenue): the billing pipeline.
      CRIN  certified value (approved Certified Bills)
      CRAP / UCAP / CRHL  held amounts justified on approved Uncertified
            Statements (amendment pending / non-BOQ / hold & incomplete)
      WIPS  claimed but neither certified, held nor marked as over-billing
    Totals to the amount claimed less over-billing. Revenue (Actual) comes
    only from invoices.
    """
    from app.models.billingMaster import BillingMaster
    from app.models.uncertainAllocation import UncertainAllocationMaster

    def _sum(mode):
        q = db.session.query(func.coalesce(func.sum(BillingMaster.this_bill_claim), 0)).filter(
            BillingMaster.mode == mode, BillingMaster.workflow_status == "Approved")
        if project_code:
            q = q.filter(BillingMaster.project_code == project_code)
        if from_date:
            q = q.filter(BillingMaster.billing_date >= from_date)
        if to_date:
            q = q.filter(BillingMaster.billing_date <= to_date)
        return float(q.scalar() or 0)

    claimed, certified = _sum("sale_claim_bill"), _sum("sale_certified_bill")

    holds = {k: 0.0 for k in _UA_HOLD_FIELDS}
    uq = UncertainAllocationMaster.query.filter(UncertainAllocationMaster.workflow_status == "Approved")
    if project_code:
        uq = uq.filter(UncertainAllocationMaster.project_code == project_code)
    if from_date:
        uq = uq.filter(UncertainAllocationMaster.ua_date >= from_date)
    if to_date:
        uq = uq.filter(UncertainAllocationMaster.ua_date <= to_date)
    for ua in uq.all():
        for line in ua.lines:
            rate = float(line.unit_rate or 0)
            for key, fields in _UA_HOLD_FIELDS.items():
                holds[key] += sum(float(getattr(line, f, 0) or 0) for f in fields) * rate

    # Over-billing / calculation mistakes on the statement are claimed amounts
    # that were wrong — not work done, so they are not work in progress.
    overbilled = 0.0
    for ua in uq.all():
        for line in ua.lines:
            overbilled += float(line.over_billing_calculation_mistake or 0) * float(line.unit_rate or 0)

    # holds since certified through a bill raised from the statement are in
    # "certified" now — take them off the hold rows so they are not shown twice
    from app.modules.finance.accounting.posting_rules import _release_table_ready
    if _release_table_ready():
        field_row = {f: row for row, fields in _UA_HOLD_FIELDS.items() for f in fields}
        rq = db.session.execute(db.text(
            "SELECT r.hold_field, SUM(r.qty * r.rate) FROM uncertified_hold_release r "
            "JOIN billing_master b ON b.id = r.certified_bill_id AND b.workflow_status = 'Approved' "
            "WHERE (:p IS NULL OR b.project_code = :p) GROUP BY 1"), {"p": project_code}).all()
        for field, amt in rq:
            row = field_row.get(field)
            if row:
                holds[row] = max(holds[row] - float(amt or 0), 0.0)

    out = {"CRIN": certified, **holds}
    out["WIPS"] = max(claimed - certified - sum(holds.values()) - overbilled, 0.0)
    return {k: v for k, v in out.items() if v}


def _to_format(by_real_code):
    """Re-key {real CC code: value} onto format rows; unmapped → OTHX."""
    reverse = {c: row for row, codes in _FORMAT_MAP.items() for c in codes}
    out = {}
    for code, val in by_real_code.items():
        if not val:
            continue
        row = reverse.get(code) or (code if code in _FORMAT_MAP else "OTHX")
        out[row] = out.get(row, 0.0) + val
    return out


def _stock_from_ledger(project_code=None, from_date=None, to_date=None):
    """
    Stock column (memo): value of material still on hand per the stock
    ledger as of to_date (received - issued, at weighted average cost),
    on the row of the item's material CC. It is only as good as the GIN
    entries: material consumed but never issued on a GIN still shows here.
    Closing stock is a balance, so from_date does not apply.
    """
    from app.models.stockLedger import StockLedger as SL
    from app.models.item import Item

    sq = db.session.query(func.max(SL.id).label("max_id"))
    if project_code:
        sq = sq.filter(SL.project_code == project_code)
    if to_date:
        sq = sq.filter(SL.transaction_date <= to_date)
    sq = sq.group_by(SL.item_id, SL.project_code, SL.location_id).subquery()
    rows = (db.session.query(SL.item_code, SL.running_value)
            .join(sq, SL.id == sq.c.max_id)
            .filter(SL.running_qty > 0).all())
    codes = {r.item_code for r in rows if r.item_code}
    item_cc = {}
    if codes:
        for it, cc in (db.session.query(Item.item_code, CCCode.cc_code)
                       .join(CCCode, CCCode.id == Item.cc_code_id)
                       .filter(Item.item_code.in_(list(codes))).all()):
            item_cc[it] = cc.upper()
    by_cc = {}
    for r in rows:
        cc = item_cc.get(r.item_code, "DRMC")
        by_cc[cc] = by_cc.get(cc, 0.0) + float(r.running_value or 0)
    return _to_format(by_cc)


def get_pl_report(args):
    try:
        project_code = args.get("projectCode")
        from_date    = _parse_date(args.get("fromDate"))
        to_date      = _parse_date(args.get("toDate"))

        # ── A. SALE — total approved sale order amount → placed under CRIN ──
        so_query = OgSaleOrderMaster.query.filter(
            OgSaleOrderMaster.workflow_status == "Approved",
            OgSaleOrderMaster.status          == "Active",
        )
        if project_code:
            so_query = so_query.filter(OgSaleOrderMaster.project_code == project_code)
        if from_date:
            so_query = so_query.filter(OgSaleOrderMaster.og_sale_order_date >= from_date)
        if to_date:
            so_query = so_query.filter(OgSaleOrderMaster.og_sale_order_date <= to_date)

        sale_total = so_query.with_entities(
            db.func.coalesce(db.func.sum(OgSaleOrderMaster.total_amount), 0)
        ).scalar()
        sale_order_value = float(sale_total or 0)

        # ── B. EXPENSES — sum cc_total grouped by cc_code from approved budgets ──
        cc_query = (
            db.session.query(
                BudgetItemCCCode.cc_code,
                db.func.sum(BudgetItemCCCode.cc_total).label("total"),
            )
            .join(BudgetItem,   BudgetItemCCCode.budget_item_id == BudgetItem.id)
            .join(BudgetMaster, BudgetItem.budget_id            == BudgetMaster.id)
            .filter(
                BudgetMaster.workflow_status == "Approved",
                BudgetMaster.status          == "Active",
            )
        )
        if project_code:
            cc_query = cc_query.filter(BudgetMaster.project_code == project_code)
        if from_date:
            cc_query = cc_query.filter(BudgetMaster.budget_date >= from_date)
        if to_date:
            cc_query = cc_query.filter(BudgetMaster.budget_date <= to_date)

        cc_rows = cc_query.group_by(BudgetItemCCCode.cc_code).all()
        cc_map  = {row.cc_code.strip().upper(): float(row.total or 0) for row in cc_rows}


        # ── B2. Overhead CC codes — estimated costs from BudgetMaster.overhead_data ──
        bm_filter = BudgetMaster.query.filter(
            BudgetMaster.workflow_status == "Approved",
            BudgetMaster.status          == "Active",
        )
        if project_code:
            bm_filter = bm_filter.filter(BudgetMaster.project_code == project_code)
        if from_date:
            bm_filter = bm_filter.filter(BudgetMaster.budget_date >= from_date)
        if to_date:
            bm_filter = bm_filter.filter(BudgetMaster.budget_date <= to_date)

        for bm in bm_filter.with_entities(BudgetMaster.overhead_data).all():
            od = bm.overhead_data or {}
            for entry in od.get("projectOverhead", []) + od.get("employeeOverhead", []):
                code = (entry.get("ccCode") or "").strip().upper()
                if code:
                    cc_map[code] = cc_map.get(code, 0) + float(entry.get("estimatedCost") or 0)

        # ── C. BOOKED — approved Purchase Bill items grouped by cc_code ──
        pb_query = (
            db.session.query(
                PurchaseBillItem.cc_code,
                db.func.sum(PurchaseBillItem.basic_amount).label("total"),
            )
            .join(PurchaseBillMaster, PurchaseBillItem.purchase_bill_id == PurchaseBillMaster.id)
            .filter(PurchaseBillMaster.workflow_status == "Approved")
        )
        if project_code:
            pb_query = pb_query.filter(PurchaseBillMaster.project_code == project_code)
        if from_date:
            pb_query = pb_query.filter(PurchaseBillMaster.processing_date >= from_date)
        if to_date:
            pb_query = pb_query.filter(PurchaseBillMaster.processing_date <= to_date)

        pb_rows   = pb_query.group_by(PurchaseBillItem.cc_code).all()
        booked_map = {
            row.cc_code.strip().upper(): float(row.total or 0)
            for row in pb_rows
            if row.cc_code
        }

        # ── D. ACTUAL — net posted amounts from the accounting ledger ──
        actual_map = _actual_from_ledger(project_code, from_date, to_date)

        # ── E. WORK DONE — expenses: as actual; sale: billing pipeline memo ──
        work_done_map = {k: v for k, v in actual_map.items() if k not in _SALE_CODES}
        work_done_map.update(_work_done_memo(project_code, from_date, to_date))

        # ── F. STOCK — closing stock values from accounting ledger ──
        stock_map = _stock_from_ledger(project_code, from_date, to_date)

        # Budgets and bills are keyed by real CC codes → re-key onto the format
        cc_map = _to_format(cc_map)
        booked_map = _to_format(booked_map)

        # ── Build rows ──
        rows = []
        for code in _ALL_CODES:
            if code in _SALE_CODES:
                order_val  = sale_order_value if code == "CRIN" else None
                booked_val = None
            else:
                order_val  = cc_map.get(code)
                booked_val = booked_map.get(code)

            rows.append({
                "code":     code,
                "order":    order_val,
                "workDone": work_done_map.get(code),
                "booked":   booked_val,
                "stock":    stock_map.get(code),
                "actual":   actual_map.get(code),
            })

        return res("Profit & Loss fetched", {"rows": rows}, 200)

    except Exception as e:
        return res(str(e), [], 500)
