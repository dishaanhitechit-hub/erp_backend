"""
Unified ledger query service.

All ledger views, Trial Balance, P&L and Balance Sheet read from the
accounting_ledger / accounting_ledger_lines tables through this module.
"""

from datetime import datetime, date as date_type
from decimal import Decimal

from sqlalchemy import func, case, and_, or_, literal_column
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.models.accounting import AccountingLedger, AccountingLedgerLine, FinancialYear
from app.models.cc_code import CCCode
from app.models.category_group import GroupMaster, SubGroupMaster
from app.models.vendor import Vendor
from app.models.bankCash import BankCash
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.saleBill import Gstr1Entry, SaleBillMaster, SaleBillSource
from .perpetual_inventory_config import SIH_CC_CODE as SIH_CC


def _parse_date(s):
    if not s:
        return None
    if isinstance(s, date_type):
        return s
    try:
        return datetime.strptime(s, "%Y-%m-%d").date()
    except Exception:
        return None


def _d(val):
    if val is None:
        return Decimal("0")
    return Decimal(str(val))


# ── Cancelled / reversed entries ───────────────────────────────────────────
# A cancelled (or rebacked) document leaves two postings in the ledger: the
# original (is_reversed=TRUE) and its reversal (is_reversal=TRUE). They net to
# zero and share the posting date, so line-level screens hide BOTH by default
# — balances and totals stay correct — and show them (struck through in the
# UI) only when ?include_cancelled=true.

def _include_cancelled(params):
    return str(params.get("include_cancelled") or "").strip().lower() in ("1", "true", "yes")


def _not_cancelled():
    """SQL filter: postings that are in the books (not part of a cancelled pair)."""
    return and_(AccountingLedger.is_reversal.is_(False), AccountingLedger.is_reversed.is_(False))


def _cancelled():
    return or_(AccountingLedger.is_reversal.is_(True), AccountingLedger.is_reversed.is_(True))


def _cancel_flags(is_reversal, is_reversed):
    """(isCancelled, cancelLabel) for one posting."""
    if is_reversal:
        return True, "Reversal entry"
    if is_reversed:
        return True, "Cancelled / reversed"
    return False, None


def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d")
    return d.strftime("%Y-%m-%d")


def _bc_display_name(bc):
    """Bank/Cash display: name (Acc: number) or just name."""
    label = bc.bank_name or bc.bank_holder_name or bc.bank_code or ""
    if bc.bank_account_number:
        return f"{label} (Acc: {bc.bank_account_number})"
    return label


# ── Source type display names ─────────────────────────────────────────────

# ── P&L income / expense group classification ──────────────────────────────
# Groups whose name contains any of these words are treated as income groups.
# Keyword match is intentionally broad to cover Indian-accounting conventions
# (Tally names "Direct Income", "Indirect Income", "Sales A/c", etc.) until a
# `group_nature` column is added to GroupMaster (schema change, pending).
_PL_INCOME_KEYWORDS = frozenset({
    "revenue", "income", "sales", "receipt", "receipts",
    "turnover", "trading", "other income",
})

# ── Balance Sheet asset / liability group classification ───────────────────
# Groups whose name contains any of these words are placed on the asset side.
_BS_ASSET_KEYWORDS = frozenset({
    "asset", "stock", "receivable", "advance paid", "advance given",
    "deposit", "prepaid", "cash", "investment", "loan given",
    "work in progress", "wip", "capital work", "inventory",
    "debtors", "debtor",
})

SOURCE_TYPE_LABELS = {
    "purchase_bill": "Purchase Bill",
    "payment_voucher": "Payment Voucher",
    "bill_payment": "Bill Payment",
    "advance_adjustment": "Advance Adjustment",
    "sale_bill": "Sale Bill",
    "sale_receipt_billing": "Sale Receipt",
    "journal_entry": "Journal Entry",
    "contra_entry": "Contra Entry",
    "debit_note": "Debit Note",
    "credit_note": "Credit Note",
    "petty_cash_docket": "Petty Cash",
    "opening_balance": "Opening Balance",
    "grn": "Goods Received Note",
    "gin": "Goods Issue Note",
    "sale_claim_bill": "Sale Claim Bill",
    "sale_certified_bill": "Sale Certified Bill",
    "uncertified_statement": "Uncertified Statement",
    "asset_disposal": "Asset Disposal",
    "asset_receipt": "Asset / Item Loan Receipt",
    "asset_loan_return": "Loan Return",
}


# Source type → document view page, opened as /<route>/<source_id>. Types
# with no view page of their own (bill_payment, advance_adjustment,
# opening_balance) get no link rather than a wrong one.
SOURCE_DOC_ROUTES = {
    "purchase_bill": "/finance-management/account/purchases/bill",
    "payment_voucher": "/finance-management/account/payment",
    "bill_payment": "/finance-management/account/payment",
    "sale_bill": "/finance-management/account/sale",
    "sale_receipt_billing": "/finance-management/account/receipt-billing",
    "journal_entry": "/finance-management/account/journal",
    "contra_entry": "/finance-management/account/contra",
    "debit_note": "/finance-management/account/debit-note",
    "credit_note": "/finance-management/account/credit-note",
    "petty_cash_docket": "/finance-management/account/petty-cash/expenses-docket",
    "grn": "/resource-management/material/grn",
    "gin": "/resource-management/material/gin",
    "sale_claim_bill": "/project-management/customer-billing/sale-bill-claim",
    "sale_certified_bill": "/project-management/customer-billing/sale-bill-certified",
    "uncertified_statement": "/project-management/customer-billing/uncertified-statement",
    "asset_disposal": "/asset-management/depreciation-disposal",
    "asset_loan_return": "/asset-management/loan-returns",
}


def _doc_link(source_type, source_id):
    route = SOURCE_DOC_ROUTES.get(source_type)
    return f"{route}/{source_id}" if route and source_id else None


# ═══════════════════════════════════════════════════════════════════════════
# GENERAL LEDGER — account-wise with running balance
# ═══════════════════════════════════════════════════════════════════════════

def _build_particulars_map(posting_ids, current_account_type, current_account_id):
    """
    For a set of posting_ids, find the counterparty accounts —
    the OTHER lines in each posting that are not the current account.
    Returns {posting_id: "counterparty name(s)"}.

    This gives the Tally-style "Particulars" column showing what account
    the money went to/from (e.g. "ICICI BANK_XXX912", "TDS on Sale").
    """
    if not posting_ids:
        return {}

    posting_id_list = list(posting_ids)

    # Batch query: all lines for these postings, excluding the current account's lines
    counter_q = db.session.query(
        AccountingLedgerLine.posting_id,
        AccountingLedgerLine.account_type,
        AccountingLedgerLine.cc_id,
        AccountingLedgerLine.vendor_id,
        AccountingLedgerLine.bank_cash_id,
    ).filter(AccountingLedgerLine.posting_id.in_(posting_id_list))

    # Exclude lines belonging to the current account
    if current_account_type == "CC":
        counter_q = counter_q.filter(
            ~((AccountingLedgerLine.account_type == "CC") &
              (AccountingLedgerLine.cc_id == current_account_id))
        )
    elif current_account_type == "Vendor":
        counter_q = counter_q.filter(
            ~((AccountingLedgerLine.account_type == "Vendor") &
              (AccountingLedgerLine.vendor_id == current_account_id))
        )
    elif current_account_type == "BankCash":
        counter_q = counter_q.filter(
            ~((AccountingLedgerLine.account_type == "BankCash") &
              (AccountingLedgerLine.bank_cash_id == current_account_id))
        )

    counter_lines = counter_q.all()

    # Collect unique account references we need to resolve
    cc_ids = set()
    vendor_ids = set()
    bc_ids = set()
    for _, acct_type, cc_id, vendor_id, bc_id in counter_lines:
        if acct_type == "CC" and cc_id:
            cc_ids.add(cc_id)
        elif acct_type == "Vendor" and vendor_id:
            vendor_ids.add(vendor_id)
        elif acct_type == "BankCash" and bc_id:
            bc_ids.add(bc_id)

    # Bulk-load account names
    cc_names = {}
    if cc_ids:
        for cc in CCCode.query.filter(CCCode.id.in_(list(cc_ids))).all():
            cc_names[cc.id] = cc.cc_name

    vendor_names = {}
    if vendor_ids:
        for v in Vendor.query.filter(Vendor.id.in_(list(vendor_ids))).all():
            vendor_names[v.id] = v.ledger_name

    bc_names = {}
    if bc_ids:
        for bc in BankCash.query.filter(BankCash.id.in_(list(bc_ids))).all():
            bc_names[bc.id] = _bc_display_name(bc)

    # Build posting_id → set of unique counterparty names
    posting_counterparties = {}
    for pid, acct_type, cc_id, vendor_id, bc_id in counter_lines:
        name = None
        if acct_type == "CC" and cc_id:
            name = cc_names.get(cc_id)
        elif acct_type == "Vendor" and vendor_id:
            name = vendor_names.get(vendor_id)
        elif acct_type == "BankCash" and bc_id:
            name = bc_names.get(bc_id)
        if name:
            posting_counterparties.setdefault(pid, [])
            if name not in posting_counterparties[pid]:
                posting_counterparties[pid].append(name)

    # Join multiple counterparties with newline/comma
    result = {}
    for pid, names in posting_counterparties.items():
        result[pid] = ", ".join(names) if len(names) <= 3 else f"{names[0]} & {len(names)-1} others"
    return result


def get_general_ledger(params):
    """
    Returns transactions for a specific account with opening balance and
    running balance. Supports all account types: CC, Vendor, BankCash.
    """
    account_type = params.get("account_type")
    account_id = params.get("account_id")
    from_date = _parse_date(params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))
    project_code = params.get("project_code")

    if not account_type or not account_id:
        return {"message": "account_type and account_id required", "data": []}, 400

    account_id = int(account_id)
    include_cancelled = _include_cancelled(params)

    # Build account filter for lines
    def _acct_filter(q):
        if account_type == "CC":
            q = q.filter(AccountingLedgerLine.account_type == "CC", AccountingLedgerLine.cc_id == account_id)
        elif account_type == "Vendor":
            q = q.filter(AccountingLedgerLine.account_type == "Vendor", AccountingLedgerLine.vendor_id == account_id)
        elif account_type == "BankCash":
            q = q.filter(AccountingLedgerLine.account_type == "BankCash", AccountingLedgerLine.bank_cash_id == account_id)
        return q

    def _project_filter(q):
        if project_code:
            q = q.filter(AccountingLedger.project_code == project_code)
        if isinstance(params.get("project_codes"), list):  # from ai/finance_reports.py; never from a URL
            q = q.filter(AccountingLedger.project_code.in_(params["project_codes"]))
        return q

    def _cancel_filter(q):
        # pairs net to zero, so hiding them changes no balance
        return q if include_cancelled else q.filter(_not_cancelled())

    # Opening balance: sum of all transactions BEFORE from_date
    opening_dr = Decimal("0")
    opening_cr = Decimal("0")
    if from_date:
        ob_q = db.session.query(
            func.coalesce(func.sum(case(
                (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
                else_=literal_column("0"),
            )), 0).label("dr_sum"),
            func.coalesce(func.sum(case(
                (AccountingLedgerLine.dr_cr == "Cr", AccountingLedgerLine.amount),
                else_=literal_column("0"),
            )), 0).label("cr_sum"),
        ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id)
        ob_q = _acct_filter(ob_q)
        ob_q = _project_filter(ob_q)
        ob_q = _cancel_filter(ob_q)
        ob_q = ob_q.filter(AccountingLedger.posting_date < from_date)
        result = ob_q.first()
        if result:
            opening_dr = _d(result.dr_sum)
            opening_cr = _d(result.cr_sum)

    opening_balance = float(opening_dr - opening_cr)

    # Transactions in period
    txn_q = db.session.query(
        AccountingLedgerLine,
        AccountingLedger.posting_date,
        AccountingLedger.voucher_no,
        AccountingLedger.source_type,
        AccountingLedger.source_id,
        AccountingLedger.project_code,
        AccountingLedger.remarks,
        AccountingLedger.is_reversal,
        AccountingLedger.is_reversed,
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id)
    txn_q = _acct_filter(txn_q)
    txn_q = _project_filter(txn_q)
    if from_date:
        txn_q = txn_q.filter(AccountingLedger.posting_date >= from_date)
    if to_date:
        txn_q = txn_q.filter(AccountingLedger.posting_date <= to_date)

    # how many cancelled lines the default view hides (for the "show" toggle)
    hidden_q = _project_filter(_acct_filter(
        db.session.query(func.count(AccountingLedgerLine.id))
        .join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id)))
    if from_date:
        hidden_q = hidden_q.filter(AccountingLedger.posting_date >= from_date)
    if to_date:
        hidden_q = hidden_q.filter(AccountingLedger.posting_date <= to_date)
    cancelled_count = hidden_q.filter(_cancelled()).scalar() or 0

    txn_q = _cancel_filter(txn_q)
    txn_q = txn_q.order_by(AccountingLedger.posting_date, AccountingLedger.id, AccountingLedgerLine.sl_no)

    running = Decimal(str(opening_balance))
    raw_entries = []
    posting_ids = set()
    for line, post_date, voucher_no, src_type, src_id, proj, remark, is_rev, is_revd in txn_q.all():
        dr = float(line.amount) if line.dr_cr == "Dr" else 0.0
        cr = float(line.amount) if line.dr_cr == "Cr" else 0.0
        running += Decimal(str(dr)) - Decimal(str(cr))
        posting_ids.add(line.posting_id)
        is_cancelled, cancel_label = _cancel_flags(is_rev, is_revd)
        raw_entries.append({
            "isCancelled": is_cancelled,
            "cancelLabel": cancel_label,
            "posting_id": line.posting_id,
            "line_id": line.id,
            "date": _fmt_date(post_date),
            "voucherNo": voucher_no,
            "sourceType": src_type,
            "sourceTypeLabel": SOURCE_TYPE_LABELS.get(src_type, src_type),
            "sourceId": src_id,
            "projectCode": proj,
            "narration": line.narration or remark or "",
            "debit": dr,
            "credit": cr,
            "balance": float(running),
        })

    # Bulk-load counterparty names from the other lines in each posting
    particulars_map = _build_particulars_map(
        posting_ids, account_type, account_id
    )

    entries = []
    for e in raw_entries:
        e["particulars"] = particulars_map.get(e["posting_id"], "")
        del e["posting_id"]
        del e["line_id"]
        entries.append(e)

    # Account name
    account_name = _get_account_name(account_type, account_id)

    closing_balance = float(running)

    return {
        "message": "OK",
        "data": {
            "accountType": account_type,
            "accountId": account_id,
            "accountName": account_name,
            "fromDate": _fmt_date(from_date),
            "toDate": _fmt_date(to_date),
            "projectCode": project_code,
            "openingBalance": opening_balance,
            "closingBalance": closing_balance,
            "totalDebit": float(sum(Decimal(str(e["debit"])) for e in entries)),
            "totalCredit": float(sum(Decimal(str(e["credit"])) for e in entries)),
            "includeCancelled": include_cancelled,
            "cancelledCount": cancelled_count,
            "entries": entries,
        },
    }, 200


def _get_account_name(account_type, account_id):
    if account_type == "CC":
        cc = CCCode.query.get(account_id)
        return f"{cc.cc_code} - {cc.cc_name}" if cc else str(account_id)
    elif account_type == "Vendor":
        v = Vendor.query.get(account_id)
        return f"{v.ledger_code} - {v.ledger_name}" if v else str(account_id)
    elif account_type == "BankCash":
        bc = BankCash.query.get(account_id)
        return f"{bc.bank_code} - {_bc_display_name(bc)}" if bc else str(account_id)
    return str(account_id)


# ═══════════════════════════════════════════════════════════════════════════
# TRIAL BALANCE
# ═══════════════════════════════════════════════════════════════════════════

def _fy_start(day):
    """First day of the financial year `day` falls in (1 April when that year
    is not in the master)."""
    fy = FinancialYear.query.filter(FinancialYear.start_date <= day, FinancialYear.end_date >= day).first()
    return fy.start_date if fy else date_type(day.year if day.month >= 4 else day.year - 1, 4, 1)


def _pl_cc_ids():
    """CCs reported in the Profit & Loss: P&L-linked, or in a P&L group."""
    groups = db.session.query(GroupMaster.id).filter(GroupMaster.head_under == "Profit & Loss")
    return {i for (i,) in db.session.query(CCCode.id).filter(
        or_(CCCode.pl_linked.is_(True), CCCode.group_id.in_(groups)))}


def get_trial_balance(params):
    """
    Trial Balance: all accounts with debit/credit totals.

    Income and expense accounts start every financial year from zero: with a
    From date, what they carried from earlier years is shown on one row,
    "Profit & Loss A/c — brought forward", and not on each account again.
    """
    from_date = _parse_date(params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))
    project_code = params.get("project_code")

    # Query grouped by account_type + account_id
    q = db.session.query(
        AccountingLedgerLine.account_type,
        AccountingLedgerLine.cc_id,
        AccountingLedgerLine.vendor_id,
        AccountingLedgerLine.bank_cash_id,
        func.coalesce(func.sum(case(
            (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
            else_=literal_column("0"),
        )), 0).label("total_dr"),
        func.coalesce(func.sum(case(
            (AccountingLedgerLine.dr_cr == "Cr", AccountingLedgerLine.amount),
            else_=literal_column("0"),
        )), 0).label("total_cr"),
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id).filter(
        _not_cancelled(),
    )

    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)
    group_cols = (
        AccountingLedgerLine.account_type,
        AccountingLedgerLine.cc_id,
        AccountingLedgerLine.vendor_id,
        AccountingLedgerLine.bank_cash_id,
    )

    # Opening = everything before from_date. A trial balance lists CLOSING
    # balances (opening + period), not the period movement alone.
    opening = {}
    pl_brought = Decimal("0")          # Dr − Cr of the P&L accounts, earlier years
    if from_date:
        for r in q.filter(AccountingLedger.posting_date < from_date).group_by(*group_cols).all():
            opening[(r[0], r[1], r[2], r[3])] = (_d(r[4]), _d(r[5]))
        pl_ids = _pl_cc_ids()
        for r in q.filter(AccountingLedger.posting_date < _fy_start(from_date)).group_by(*group_cols).all():
            k = (r[0], r[1], r[2], r[3])
            if r[0] != "CC" or r[1] not in pl_ids:
                continue
            dr, cr = opening[k]
            opening[k] = (dr - _d(r[4]), cr - _d(r[5]))
            pl_brought += _d(r[4]) - _d(r[5])

    if from_date:
        q = q.filter(AccountingLedger.posting_date >= from_date)
    if to_date:
        q = q.filter(AccountingLedger.posting_date <= to_date)

    period = {(r[0], r[1], r[2], r[3]): (_d(r[4]), _d(r[5])) for r in q.group_by(*group_cols).all()}
    raw_rows = [
        k + (opening.get(k, (Decimal("0"), Decimal("0"))), period.get(k, (Decimal("0"), Decimal("0"))))
        for k in set(opening) | set(period)
    ]

    # Bulk-load all lookup tables to avoid N+1 queries
    tb_cc_ids = {r[1] for r in raw_rows if r[0] == "CC" and r[1]}
    tb_vendor_ids = {r[2] for r in raw_rows if r[0] == "Vendor" and r[2]}
    tb_bc_ids = {r[3] for r in raw_rows if r[0] == "BankCash" and r[3]}

    cc_cache = {}
    if tb_cc_ids:
        for cc in CCCode.query.filter(CCCode.id.in_(list(tb_cc_ids))).all():
            cc_cache[cc.id] = cc
    group_cache = {g.id: g for g in GroupMaster.query.all()}

    vendor_cache = {}
    if tb_vendor_ids:
        for v in Vendor.query.filter(Vendor.id.in_(list(tb_vendor_ids))).all():
            vendor_cache[v.id] = v

    bc_cache = {}
    if tb_bc_ids:
        for bc in BankCash.query.filter(BankCash.id.in_(list(tb_bc_ids))).all():
            bc_cache[bc.id] = bc

    def _cached_name(acct_type, acct_id):
        if acct_type == "CC":
            cc = cc_cache.get(acct_id)
            return f"{cc.cc_code} - {cc.cc_name}" if cc else str(acct_id)
        elif acct_type == "Vendor":
            v = vendor_cache.get(acct_id)
            return f"{v.ledger_code} - {v.ledger_name}" if v else str(acct_id)
        elif acct_type == "BankCash":
            bc = bc_cache.get(acct_id)
            return f"{bc.bank_code} - {_bc_display_name(bc)}" if bc else str(acct_id)
        return str(acct_id)

    rows = []
    grand_dr = Decimal("0")       # sum of closing debit balances
    grand_cr = Decimal("0")       # sum of closing credit balances
    period_dr = Decimal("0")      # period turnover
    period_cr = Decimal("0")

    for acct_type, cc_id, vendor_id, bc_id, (op_dr, op_cr), (dr_total, cr_total) in raw_rows:
        op_net = op_dr - op_cr
        net = op_net + dr_total - cr_total
        if net == 0 and dr_total == 0 and cr_total == 0:
            continue

        if acct_type == "CC":
            acct_id = cc_id
        elif acct_type == "Vendor":
            acct_id = vendor_id
        elif acct_type == "BankCash":
            acct_id = bc_id
        else:
            acct_id = None

        name = _cached_name(acct_type, acct_id) if acct_id else "Unknown"

        # where the account is reported: a P&L-linked CC sits in its P&L group
        group_name = head_under = grp = None
        if acct_type == "CC" and cc_cache.get(cc_id):
            cc = cc_cache[cc_id]
            grp = group_cache.get(cc.pl_group_id if cc.pl_linked and cc.pl_group_id else cc.group_id)
            head_under = "Profit & Loss" if cc.pl_linked else None
        elif acct_type == "Vendor":
            v = vendor_cache.get(vendor_id)
            group_name = "Sundry Debtors" if v is not None and v.is_debtor else "Sundry Creditors"
            head_under = "Balance Sheet"
        elif acct_type == "BankCash":
            bc = bc_cache.get(bc_id)
            grp = group_cache.get(bc.group_id) if bc else None
            group_name = "Cash-in-Hand" if bc and (bc.type or "").upper() == "CASH" else "Bank Accounts"
            head_under = "Balance Sheet"
        if grp:
            group_name, head_under = grp.group_name, head_under or grp.head_under

        closing_dr = net if net > 0 else Decimal("0")
        closing_cr = -net if net < 0 else Decimal("0")

        rows.append({
            "accountType": acct_type,
            "accountId": acct_id,
            "accountName": name,
            "groupName": group_name,
            "headUnder": head_under,
            "openingDebit": float(op_net) if op_net > 0 else 0.0,
            "openingCredit": float(-op_net) if op_net < 0 else 0.0,
            "debit": float(dr_total),
            "credit": float(cr_total),
            "closingDebit": float(closing_dr),
            "closingCredit": float(closing_cr),
        })

        grand_dr += closing_dr
        grand_cr += closing_cr
        period_dr += dr_total
        period_cr += cr_total

    rows.sort(key=lambda r: (r["accountType"], r["accountName"]))
    if pl_brought:
        dr, cr = max(pl_brought, Decimal("0")), max(-pl_brought, Decimal("0"))
        rows.append({
            "accountType": "P&L", "accountId": None,
            "accountName": "Profit & Loss A/c — brought forward (earlier years)",
            "groupName": "Equity", "headUnder": "Balance Sheet",
            "openingDebit": float(dr), "openingCredit": float(cr), "debit": 0.0, "credit": 0.0,
            "closingDebit": float(dr), "closingCredit": float(cr),
        })
        grand_dr += dr
        grand_cr += cr

    return {
        "message": "OK",
        "data": {
            "fromDate": _fmt_date(from_date),
            "toDate": _fmt_date(to_date),
            "projectCode": project_code,
            # Totals of the closing columns (what the report rows show); they
            # are equal whenever every posting balances.
            "grandTotalDebit": float(grand_dr),
            "grandTotalCredit": float(grand_cr),
            "periodTotalDebit": float(period_dr),
            "periodTotalCredit": float(period_cr),
            "rows": rows,
        },
    }, 200


# ═══════════════════════════════════════════════════════════════════════════
# PROFIT & LOSS
# ═══════════════════════════════════════════════════════════════════════════

# ── Shared Group → Sub Group tree (P&L and Balance Sheet) ─────────────────
# Order always follows the Category-Group master: groups by (sort_order, id),
# sub-groups by (sort_order, id) within their parent. Every Active group and
# sub-group is shown even when it has no CC code; an Inactive one is shown
# only when an account under it has postings in the period, so nothing that
# moves the totals is ever hidden.

def _master_key(obj):
    return (obj.sort_order or 0, obj.id)


def _is_active(obj):
    return (obj.status or "Active") == "Active"


def _load_groups(group_filter):
    """One query, already in master order."""
    return GroupMaster.query.filter(group_filter).order_by(
        GroupMaster.sort_order, GroupMaster.id
    ).all()


def _load_subgroups_by_group(group_ids):
    """One query for all sub-groups of these groups → {group_id: [sg, ...]} in master order."""
    out = {}
    if not group_ids:
        return out
    rows = SubGroupMaster.query.filter(SubGroupMaster.group_id.in_(list(group_ids))).order_by(
        SubGroupMaster.sort_order, SubGroupMaster.id
    ).all()
    for sg in rows:
        out.setdefault(sg.group_id, []).append(sg)
    return out


def _cc_balances(from_date=None, to_date=None, project_code=None):
    """One aggregate query: {cc_id: (dr, cr)} for every CC with postings (cancelled pairs excluded)."""
    q = db.session.query(
        AccountingLedgerLine.cc_id,
        func.coalesce(func.sum(case(
            (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
            else_=literal_column("0"),
        )), 0).label("dr"),
        func.coalesce(func.sum(case(
            (AccountingLedgerLine.dr_cr == "Cr", AccountingLedgerLine.amount),
            else_=literal_column("0"),
        )), 0).label("cr"),
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id).filter(
        AccountingLedgerLine.account_type == "CC",
        AccountingLedgerLine.cc_id.isnot(None),
        _not_cancelled(),
    )
    if from_date:
        q = q.filter(AccountingLedger.posting_date >= from_date)
    if to_date:
        q = q.filter(AccountingLedger.posting_date <= to_date)
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)
    return {row[0]: (_d(row[1]), _d(row[2])) for row in q.group_by(AccountingLedgerLine.cc_id).all()}


def _has_activity(rows):
    return any((a.get("debit") or 0) or (a.get("credit") or 0) or (a.get("net") or 0) for a in rows)


def _node_has_activity(node):
    return _has_activity(node["accounts"]) or any(_node_has_activity(c) for c in node["children"])


def _account_sort_key(a):
    return str(a.get("ccCode") or "")


def _build_subgroup_tree(accounts_by_subgroup, group_subgroups):
    """
    Full sub-group tree of ONE group, in master order.

    accounts_by_subgroup: {sub_group_id: [account_rows]} for this group (no None key)
    group_subgroups:      this group's SubGroupMaster rows, ordered by (sort_order, id)

    Returns (nodes, orphan_rows). orphan_rows are accounts whose sub-group does not
    belong to this group — the caller lists them directly under the group so they
    are never dropped from the tree.
    """
    sg_by_id = {sg.id: sg for sg in group_subgroups}
    orphans = []
    for sg_id, rows in accounts_by_subgroup.items():
        if sg_id not in sg_by_id:
            orphans.extend(rows)

    children, roots = {}, []
    for sg in group_subgroups:  # already in master order → children stay ordered
        if sg.parent_id and sg.parent_id in sg_by_id and sg.parent_id != sg.id:
            children.setdefault(sg.parent_id, []).append(sg)
        else:
            roots.append(sg)

    def _node(sg, seen):
        if sg.id in seen:  # defensive: bad parent loop in master data
            return None
        seen = seen | {sg.id}
        accounts = sorted(accounts_by_subgroup.get(sg.id, []), key=_account_sort_key)
        kids = [n for n in (_node(c, seen) for c in children.get(sg.id, [])) if n]
        node = {
            "type": "subGroup",
            "subGroupId": sg.id,
            "subGroupCode": sg.fixed_code,
            "subGroupName": sg.sub_group_name,
            "level": sg.level,
            "sortOrder": sg.sort_order or 0,
            "children": kids,
            "accounts": accounts,
            "total": sum(a["net"] for a in accounts if not a.get("_informational"))
                     + sum(c["total"] for c in kids),
        }
        if not _is_active(sg) and not _node_has_activity(node):
            return None
        return node

    return [n for n in (_node(r, frozenset()) for r in roots) if n], orphans


def _assemble_group_tree(group_bucket, groups_map, subgroups_by_group, unmapped_name="Ungrouped"):
    """
    group_bucket: {group_id | None: {sub_group_id | None: [account_rows]}}
    Returns groups in master order; unknown / None groups last.
    """
    def _order(item):
        grp = groups_map.get(item[0])
        return (0,) + _master_key(grp) if grp else (1, 0, item[0] or 0)

    result = []
    for grp_id, sg_accounts in sorted(group_bucket.items(), key=_order):
        grp = groups_map.get(grp_id)
        sg_accounts = dict(sg_accounts)
        ungrouped = list(sg_accounts.pop(None, []))
        sg_tree, orphans = _build_subgroup_tree(sg_accounts, subgroups_by_group.get(grp_id, []))
        ungrouped = sorted(ungrouped + orphans, key=_account_sort_key)

        if grp is not None and not _is_active(grp):
            if not _has_activity(ungrouped) and not any(_node_has_activity(n) for n in sg_tree):
                continue
        if grp is None and not ungrouped:
            continue

        result.append({
            "groupId": grp_id,
            "groupName": grp.group_name if grp else unmapped_name,
            "sortOrder": (grp.sort_order or 0) if grp else None,
            "subGroups": sg_tree,
            "accounts": ungrouped,
            "total": sum(a["net"] for a in ungrouped if not a.get("_informational"))
                     + sum(n["total"] for n in sg_tree),
        })
    return result


def _pl_is_income(grp):
    if grp is None:
        return False
    if grp.pl_section:
        return grp.pl_section == "Income"
    return any(kw in (grp.group_name or "").lower() for kw in _PL_INCOME_KEYWORDS)


def get_profit_loss(params):
    """
    P&L from actual posted income and expense transactions.
    Uses GroupMaster.head_under == 'Profit & Loss'.
    Returns a hierarchical tree: Group → SubGroup (nested) → CC accounts,
    in the order set on the Category-Group master.
    """
    from_date = _parse_date(params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))
    project_code = params.get("project_code")

    empty_resp = {"message": "OK", "data": {
        "income": [], "expense": [], "totalIncome": 0, "totalExpense": 0, "netProfit": 0,
        "fromDate": _fmt_date(from_date), "toDate": _fmt_date(to_date), "projectCode": project_code,
    }}, 200

    # Q1 — P&L groups (all statuses; inactive ones are hidden later unless they have postings)
    pl_groups = _load_groups(GroupMaster.head_under == "Profit & Loss")
    groups_map = {g.id: g for g in pl_groups}
    pl_group_ids = list(groups_map)
    if not pl_group_ids:
        return empty_resp

    # Q2 — balances for every CC in the period
    balances = _cc_balances(from_date, to_date, project_code)
    posted_ids = [cid for cid, (dr, cr) in balances.items() if dr or cr]

    # Q3 — CCs that belong in P&L: Active ones, plus inactive ones that still carry postings
    pl_ccs = CCCode.query.filter(
        or_(CCCode.group_id.in_(pl_group_ids), CCCode.pl_linked.is_(True)),
        or_(CCCode.status == "Active", CCCode.id.in_(posted_ids)),
    ).all()

    # pl_linked CCs pointing at a P&L group outside head 'Profit & Loss' (rare) — one batched query
    extra_ids = {cc.pl_group_id for cc in pl_ccs
                 if cc.pl_linked and cc.pl_group_id and cc.pl_group_id not in groups_map}
    if extra_ids:
        for g in _load_groups(GroupMaster.id.in_(list(extra_ids))):
            groups_map[g.id] = g

    # Q4 — every sub-group of those groups, in master order
    subgroups_by_group = _load_subgroups_by_group(groups_map.keys())

    income_by_group, expense_by_group = {}, {}
    total_income = Decimal("0")
    total_expense = Decimal("0")
    all_rows = []                     # (cc_code, row, is_income) for the analysis columns

    # Every Active P&L group appears, even with no CC codes, on its own side
    for grp in pl_groups:
        if _is_active(grp):
            (income_by_group if _pl_is_income(grp) else expense_by_group).setdefault(grp.id, {})

    for cc in pl_ccs:
        dr_total, cr_total = balances.get(cc.id, (Decimal("0"), Decimal("0")))
        net = cr_total - dr_total

        if cc.pl_linked and cc.pl_group_id:
            grp_id, sg_id = cc.pl_group_id, cc.pl_sub_group_id
        elif cc.group_id in groups_map:
            grp_id, sg_id = cc.group_id, cc.sub_group_id
        else:
            grp_id, sg_id = None, None  # pl_linked but no P&L group set on the CC

        grp = groups_map.get(grp_id)
        is_income = _pl_is_income(grp)

        row = {
            "type": "account",
            "ccId": cc.id,
            "ccCode": cc.cc_code,
            "ccName": cc.cc_name,
            "plLinked": bool(cc.pl_linked),
            "inactive": (cc.status or "Active") != "Active",
            "debit": float(dr_total),
            "credit": float(cr_total),
            # natural side: income positive when earned, expense positive when spent
            "net": float(net if is_income else -net),
        }

        if is_income:
            bucket = income_by_group
            total_income += net
        else:
            bucket = expense_by_group
            total_expense -= net
        bucket.setdefault(grp_id, {}).setdefault(sg_id, []).append(row)
        all_rows.append(((cc.cc_code or "").upper(), row, is_income))

    # Budget vs Actual view: Budget / Work Done / Billed per account
    analysis_meta = None
    if str(params.get("analysis") or "").lower() in ("1", "true", "yes"):
        from .pl_analysis_service import get_pl_analysis
        maps, analysis_meta = get_pl_analysis(
            project_code, from_date, to_date,
            {code: Decimal(str(r["net"])) for code, r, _ in all_rows},
            {code for code, _, inc in all_rows if inc},
        )
        for code, row, _ in all_rows:
            row.update(maps.get(code) or {"budget": None, "workDone": None, "billed": None})

    unmapped = "Unmapped (no P&L group on CC)"
    income_tree = _assemble_group_tree(income_by_group, groups_map, subgroups_by_group, unmapped)
    expense_tree = _assemble_group_tree(expense_by_group, groups_map, subgroups_by_group, unmapped)

    # Material is expensed at GRN; what is still at site is brought back as
    # stock: consumed = opening stock + received − closing stock.
    stock_meta = None
    from .closing_stock import closing_stock_active, period_stock
    if closing_stock_active():
        opening_cc, closing_cc = period_stock(from_date, to_date, project_code)
        opening = sum(opening_cc.values(), Decimal("0"))
        closing = sum(closing_cc.values(), Decimal("0"))
        stock_rows = []
        hints = {
            "open":  "Material lying at site at the START of this period (day before the From date), valued "
                     "from the stock ledger. It was bought earlier and is used now, so it is added to this "
                     "period's cost. Click to see the items.",
            "close": "Material still lying at site on the To date (stock ledger, weighted average) — received "
                     "and booked as cost at GRN but not used yet, so it is taken out of cost. The same amount "
                     "is Stock in Hand (STIH) in the Balance Sheet. Click to see the items.",
        }
        for key, label, amt, sign in (("open", "Opening Stock (material at site)", opening, 1),
                                      ("close", "Less: Closing Stock (material at site)", closing, -1)):
            if not amt:
                continue
            stock_rows.append({
                "type": "account", "ccId": f"stock_{key}", "ccCode": "STOCK", "ccName": label,
                "plLinked": True, "inactive": False,
                "debit": float(amt) if sign > 0 else 0.0,
                "credit": float(amt) if sign < 0 else 0.0,
                "net": float(sign * amt),
                "_reconType": "STOCK",
                "_hint": hints[key],
            })
        if stock_rows:
            change = opening - closing
            total_expense += change
            expense_tree.append({
                "groupId": "stock", "groupName": "Changes in Inventory (Stock)", "sortOrder": None,
                "hint": "Not stock in hand. This is the period's stock adjustment: material used = material "
                        "received (in the expense CCs) + opening stock − closing stock. Stock in hand itself is "
                        "an asset and is shown in the Balance Sheet on STIH.",
                "subGroups": [], "accounts": stock_rows, "total": float(change),
            })
        stock_meta = {"opening": float(opening), "closing": float(closing),
                      "openingByCc": {k: float(v) for k, v in opening_cc.items()},
                      "closingByCc": {k: float(v) for k, v in closing_cc.items()}}

    return {
        "message": "OK",
        "data": {
            "fromDate": _fmt_date(from_date),
            "toDate": _fmt_date(to_date),
            "projectCode": project_code,
            "income": income_tree,
            "expense": expense_tree,
            "totalIncome": float(total_income),
            "totalExpense": float(total_expense),
            "netProfit": float(total_income - total_expense),
            "analysis": analysis_meta,
            "stock": stock_meta,
        },
    }, 200


# ═══════════════════════════════════════════════════════════════════════════
# BALANCE SHEET
# ═══════════════════════════════════════════════════════════════════════════

def get_balance_sheet_report(params):
    """
    Balance Sheet from the central accounting ledger.
    Uses GroupMaster.head_under == 'Balance Sheet'.
    Returns hierarchical tree: Group → SubGroup (nested) → CC accounts,
    plus special sections for Vendors, Banks and P&L retained earnings.
    """
    as_of_date = _parse_date(params.get("as_of_date") or params.get("to_date"))
    from_date = _parse_date(params.get("from_date"))
    project_code = params.get("project_code")
    # 1. BS groups (Q1, master order) + CC balances (Q2) + CCs (Q3) + sub-groups (Q4)
    bs_groups = _load_groups(GroupMaster.head_under == "Balance Sheet")
    bs_group_ids = [g.id for g in bs_groups]
    bs_groups_map = {g.id: g for g in bs_groups}

    # A balance sheet is a position AS OF a date: balances are cumulative from
    # the first posting, never limited to from_date (that would drop opening
    # balances). from_date only scopes the "current period" P&L memo row.
    cc_balances = _cc_balances(None, as_of_date, project_code)
    posted_ids = [cid for cid, (dr, cr) in cc_balances.items() if dr or cr]

    # Real (Balance Sheet) accounts only. A pl_linked CC is a nominal
    # income / expense account: it is reported in the P&L, and its net reaches
    # the Balance Sheet once, as the Profit & Loss A/c under Equity (below).
    # Listing it under its BS group as well showed expenses as negative
    # "Sundry Creditors" and sales as negative "Trade Receivables".
    bs_ccs = CCCode.query.filter(
        CCCode.group_id.in_(bs_group_ids),
        CCCode.pl_linked.isnot(True),
        or_(CCCode.status == "Active", CCCode.id.in_(posted_ids)),
    ).all() if bs_group_ids else []

    subgroups_by_group = _load_subgroups_by_group(bs_group_ids)
    all_sgs = [sg for sgs in subgroups_by_group.values() for sg in sgs]

    # Date/project filter helper for vendor and bank queries
    def _apply_date_project_filters(q):
        if as_of_date:
            q = q.filter(AccountingLedger.posting_date <= as_of_date)
        if project_code:
            q = q.filter(AccountingLedger.project_code == project_code)
        return q

    # 5. Build CC code tree by group → sub-group
    asset_by_group = {}   # group_id → {sg_id → [rows]}
    liability_by_group = {}
    total_assets = Decimal("0")
    total_liabilities = Decimal("0")

    def _is_asset_group(grp):
        if not grp:
            return True
        name = (grp.group_name or "").lower()
        return any(kw in name for kw in _BS_ASSET_KEYWORDS)

    # Pre-populate every Active BS group so groups with no accounts still appear
    for _bgrp in bs_groups:
        if not _is_active(_bgrp):
            continue
        if _is_asset_group(_bgrp):
            asset_by_group.setdefault(_bgrp.id, {})
        else:
            liability_by_group.setdefault(_bgrp.id, {})

    # Place ALL BS CCs on their group's natural side (Tally standard)
    for cc in bs_ccs:
        dr_total, cr_total = cc_balances.get(cc.id, (Decimal("0"), Decimal("0")))
        net = dr_total - cr_total

        grp_id = cc.group_id
        sg_id = cc.sub_group_id
        grp = bs_groups_map.get(grp_id)
        is_asset = _is_asset_group(grp)

        # For assets: net = Dr - Cr (positive = natural debit balance)
        # For liabilities: net = Cr - Dr (positive = natural credit balance)
        # Negative net means balance is opposite to group's natural side
        side_net = net if is_asset else -net

        row = {
            "type": "account",
            "ccId": cc.id,
            "ccCode": cc.cc_code,
            "ccName": cc.cc_name,
            "inactive": (cc.status or "Active") != "Active",
            "debit": float(dr_total),
            "credit": float(cr_total),
            "net": float(side_net),
        }

        if is_asset:
            asset_by_group.setdefault(grp_id, {}).setdefault(sg_id, []).append(row)
            total_assets += net
        else:
            liability_by_group.setdefault(grp_id, {}).setdefault(sg_id, []).append(row)
            total_liabilities += -net  # Cr - Dr: positive when credit-heavy

    def _build_bs_group_tree(group_bucket):
        return _assemble_group_tree(group_bucket, bs_groups_map, subgroups_by_group)

    # Tree building deferred until after bank/cash accounts are placed into groups

    # 6. Vendors — creditors vs debtors
    sundry_creditors = Decimal("0")
    sundry_debtors = Decimal("0")
    creditor_details = []
    debtor_details = []

    vendor_q = _apply_date_project_filters(
        db.session.query(
            AccountingLedgerLine.vendor_id,
            func.coalesce(func.sum(case(
                (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
                else_=literal_column("0"),
            )), 0).label("dr"),
            func.coalesce(func.sum(case(
                (AccountingLedgerLine.dr_cr == "Cr", AccountingLedgerLine.amount),
                else_=literal_column("0"),
            )), 0).label("cr"),
        ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id).filter(
            AccountingLedgerLine.account_type == "Vendor",
            _not_cancelled(),
        )
    ).group_by(AccountingLedgerLine.vendor_id)

    vendor_rows = vendor_q.all()
    all_vids = {r[0] for r in vendor_rows if r[0]}
    vendor_cache = {}
    if all_vids:
        for v in Vendor.query.filter(Vendor.id.in_(list(all_vids))).all():
            vendor_cache[v.id] = v

    for vid, dr, cr in vendor_rows:
        if not vid:
            continue
        v = vendor_cache.get(vid)
        if not v:
            continue
        net = _d(dr) - _d(cr)
        if net == 0:
            continue
        row = {
            "type": "vendor",
            "id": v.id,
            "code": v.ledger_code,
            "name": v.ledger_name,
            "isDebtor": v.is_debtor,
            "balance": float(abs(net)),
        }
        if net < 0:
            sundry_creditors += abs(net)
            creditor_details.append(row)
        else:
            sundry_debtors += net
            debtor_details.append(row)

    vendor_assets = []
    vendor_liabilities = []

    if sundry_debtors > 0:
        debtor_details.sort(key=lambda r: r["balance"], reverse=True)
        vendor_assets.append({
            "type": "vendorSummary",
            "code": "SUNDRY_DEBTORS",
            "name": "Sundry Debtors",
            "balance": float(sundry_debtors),
            "details": debtor_details,
        })
        total_assets += sundry_debtors

    if sundry_creditors > 0:
        creditor_details.sort(key=lambda r: r["balance"], reverse=True)
        vendor_liabilities.append({
            "type": "vendorSummary",
            "code": "SUNDRY_CREDITORS",
            "name": "Sundry Creditors",
            "balance": float(sundry_creditors),
            "details": creditor_details,
        })
        total_liabilities += sundry_creditors

    # 7. Bank/Cash
    bank_assets = []
    bank_liabilities = []
    bank_total = Decimal("0")

    bank_q = _apply_date_project_filters(
        db.session.query(
            AccountingLedgerLine.bank_cash_id,
            func.coalesce(func.sum(case(
                (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
                else_=literal_column("0"),
            )), 0).label("dr"),
            func.coalesce(func.sum(case(
                (AccountingLedgerLine.dr_cr == "Cr", AccountingLedgerLine.amount),
                else_=literal_column("0"),
            )), 0).label("cr"),
        ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id).filter(
            AccountingLedgerLine.account_type == "BankCash",
            _not_cancelled(),
        )
    ).group_by(AccountingLedgerLine.bank_cash_id)

    bank_rows = bank_q.all()
    all_bc_ids = {r[0] for r in bank_rows if r[0]}
    bc_cache = {}
    if all_bc_ids:
        for bc in BankCash.query.filter(BankCash.id.in_(list(all_bc_ids))).all():
            bc_cache[bc.id] = bc

    for bc_id, dr, cr in bank_rows:
        if not bc_id:
            continue
        bc = bc_cache.get(bc_id)
        if not bc:
            continue
        net = _d(dr) - _d(cr)
        if net == 0:
            continue

        # If bank has a BS group assigned, place it in the group tree (like CC codes)
        if bc.group_id and bc.group_id in bs_groups_map:
            sg_id = bc.sub_group_id
            grp = bs_groups_map.get(bc.group_id)
            is_asset = _is_asset_group(grp)
            side_net = net if is_asset else -net

            tree_row = {
                "type": "account",
                "ccId": f"bank_{bc.id}",
                "ccCode": bc.bank_code,
                "ccName": _bc_display_name(bc),
                "debit": float(_d(dr)),
                "credit": float(_d(cr)),
                "net": float(side_net),
                "_bankCashId": bc.id,
            }

            if is_asset:
                asset_by_group.setdefault(bc.group_id, {}).setdefault(sg_id, []).append(tree_row)
                total_assets += net
            else:
                liability_by_group.setdefault(bc.group_id, {}).setdefault(sg_id, []).append(tree_row)
                total_liabilities += -net
            bank_total += net if net > 0 else Decimal("0")
            continue

        row = {
            "type": "bankCash",
            "id": bc.id,
            "code": bc.bank_code,
            "name": _bc_display_name(bc),
            "accountType": bc.type,
            "balance": float(abs(net)),
        }
        if net > 0:
            bank_assets.append(row)
            total_assets += net
            bank_total += net
        else:
            bank_liabilities.append(row)
            total_liabilities += abs(net)

    # 8. Profit & Loss A/c under Equity — COUNTED in the totals.
    # = net of every ledger CC balance that is not a Balance Sheet account
    # (pl_linked / P&L-group CCs, and any CC line with no CC id), cumulative
    # to as_of_date. Split into brought-forward (before from_date) and the
    # current period, which equals the P&L report's net profit for the period.
    equity_group_id = None
    for grp in bs_groups:
        if _is_active(grp) and "equity" in (grp.group_name or "").lower():
            equity_group_id = grp.id
            break

    def _sg_like(*names):
        for sg in all_sgs:
            if sg.group_id == equity_group_id and any(n in (sg.sub_group_name or "").lower() for n in names):
                return sg.id
        return None

    current_sg = _sg_like("current year", "current period") or _sg_like("profit & loss", "profit and loss")
    retained_sg = _sg_like("retained earnings") or _sg_like("profit & loss", "profit and loss") or current_sg

    bs_cc_ids = {cc.id for cc in bs_ccs}

    def _outside_net(upto=None):
        """Dr - Cr of every CC balance outside the BS accounts."""
        bal = cc_balances if upto is None else _cc_balances(None, upto, project_code)
        net = sum((dr - cr for cid, (dr, cr) in bal.items() if cid not in bs_cc_ids), Decimal("0"))
        nq = db.session.query(func.coalesce(func.sum(case(
            (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
            else_=-AccountingLedgerLine.amount,
        )), 0)).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id).filter(
            AccountingLedgerLine.account_type == "CC",
            AccountingLedgerLine.cc_id.is_(None),
            _not_cancelled(),
        )
        if upto is not None:
            nq = nq.filter(AccountingLedger.posting_date <= upto)
        elif as_of_date:
            nq = nq.filter(AccountingLedger.posting_date <= as_of_date)
        if project_code:
            nq = nq.filter(AccountingLedger.project_code == project_code)
        return net + _d(nq.scalar())

    from datetime import timedelta
    from .closing_stock import closing_stock_active, stock_total
    total_outside = _outside_net()                     # Dr-positive
    # brought forward = everything up to the day before from_date
    brought_fwd = _outside_net(from_date - timedelta(days=1)) if from_date else Decimal("0")
    current = total_outside - brought_fwd

    # Closing stock (material expensed at GRN, still at site): an asset, and
    # the same amount less cost in the P&L — brought forward carries the stock
    # at the start of the period, the current period its change.
    closing_stock = Decimal("0")
    if closing_stock_active():
        closing_stock = stock_total(as_of_date, project_code)
        stock_bf = stock_total(from_date - timedelta(days=1), project_code) if from_date else Decimal("0")
        brought_fwd -= stock_bf
        current -= (closing_stock - stock_bf)

    pl_section = None
    pl_rows = []
    for label, amount, sg_id, key in (
        ("Profit & Loss A/c — brought forward", brought_fwd, retained_sg, "pl_bf"),
        ("Profit & Loss A/c — current period" if from_date else "Profit & Loss A/c", current, current_sg, "pl_cur"),
    ):
        if amount == 0:
            continue
        row = {
            "type": "account",
            "ccId": key,
            "ccCode": "P&L",
            "ccName": label + (" (loss)" if amount > 0 else " (profit)"),
            "debit": float(amount) if amount > 0 else 0.0,
            "credit": float(-amount) if amount < 0 else 0.0,
            "net": float(-amount),            # profit positive on the equity side
            # reconciles as the total of every income / expense posting
            "_reconType": "PL",
        }
        total_liabilities += -amount
        if equity_group_id and sg_id:
            liability_by_group.setdefault(equity_group_id, {}).setdefault(sg_id, []).append(row)
        else:
            pl_rows.append(row)
    retained_section = None
    if pl_rows:
        net_pl = -sum((Decimal(str(r["debit"])) - Decimal(str(r["credit"])) for r in pl_rows), Decimal("0"))
        retained_section = {
            "type": "plResult",
            "code": "PL_ACCOUNT",
            "name": "Profit & Loss A/c",
            "balance": float(net_pl),
            "counted": True,
        }

    if closing_stock:
        # Stock in Hand (STIH): its ledger balance (0 under cost on receipt)
        # plus the material still at site, valued from the stock ledger
        stih_row = None
        for sgs in asset_by_group.values():
            for rows in sgs.values():
                stih_row = next((r for r in rows if r.get("ccCode") == SIH_CC), stih_row)
        if stih_row is None:
            stih = CCCode.query.filter_by(cc_code=SIH_CC).first()
            stih_row = {"type": "account", "ccId": stih.id if stih else "stock_close",
                        "ccCode": SIH_CC, "ccName": stih.cc_name if stih else "Stock in Hand",
                        "debit": 0.0, "credit": 0.0, "net": 0.0}
            if not stih:
                stih_row["_reconType"] = "STOCK"
            grp_id = stih.group_id if stih and stih.group_id in bs_groups_map else next(
                (g.id for g in bs_groups if "current asset" in (g.group_name or "").lower()), None)
            asset_by_group.setdefault(grp_id, {}).setdefault(stih.sub_group_id if stih else None, []).append(stih_row)
        stih_row["debit"] = float(_d(stih_row["debit"]) + closing_stock)
        stih_row["net"] = float(_d(stih_row["net"]) + closing_stock)
        stih_row["closingStock"] = float(closing_stock)
        stih_row["_hint"] = ("Stock in Hand: material lying at site on the As-of date, valued from the stock "
                             "ledger (GRN in − GIN out, weighted average). Nothing is posted to STIH — the report "
                             "adds this value; the same amount is taken out of cost in the P&L (Closing Stock), "
                             "so the Balance Sheet stays balanced. Click to see the items by location.")
        total_assets += closing_stock

    # Build group trees now that all groups, bank/cash and P&L are in the buckets
    asset_groups = _build_bs_group_tree(asset_by_group)
    liability_groups = _build_bs_group_tree(liability_by_group)

    stock_memo = None   # closing stock is counted above, not a memo

    return {
        "message": "OK",
        "data": {
            "asOfDate": _fmt_date(as_of_date),
            "fromDate": _fmt_date(from_date),
            "projectCode": project_code,
            "assetGroups": asset_groups,
            "liabilityGroups": liability_groups,
            "vendorAssets": vendor_assets,
            "vendorLiabilities": vendor_liabilities,
            "bankAssets": bank_assets,
            "bankLiabilities": bank_liabilities,
            "bankTotal": float(bank_total),
            "plResult": pl_section,
            "plAccount": retained_section,
            "stockMemo": stock_memo,
            "totalAssets": float(total_assets.quantize(Decimal("0.01"))),
            "totalLiabilities": float(total_liabilities.quantize(Decimal("0.01"))),
            "difference": float((total_assets - total_liabilities).quantize(Decimal("0.01"))),
        },
    }, 200


# ═══════════════════════════════════════════════════════════════════════════
# RECONCILIATION — drill-down into any account's transactions
# ═══════════════════════════════════════════════════════════════════════════

def get_reconciliation(params):
    """
    Returns all ledger transactions for a given account (CC, Vendor, BankCash)
    within a date range, grouped by source_type. Each transaction includes
    source details (voucher no, date, Dr/Cr, amount, narration, project code)
    and a link path to the source document.
    """
    account_type = params.get("account_type")
    account_id = params.get("account_id")
    from_date = _parse_date(params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))
    project_code = params.get("project_code")

    if not account_type or not account_id:
        return {"message": "account_type and account_id required", "data": []}, 400

    # Profit & Loss A/c (Balance Sheet equity row): every income / expense
    # posting behind it. pl_bf = before from_date, pl_cur = from from_date.
    if account_type == "STOCK":
        return _stock_reconciliation(str(account_id), from_date, to_date, project_code)

    pl_part = None
    if account_type == "PL":
        pl_part = str(account_id)
        if pl_part not in ("pl_bf", "pl_cur", "all"):
            return {"message": f"Unknown P&L account: {account_id}", "data": []}, 400
    else:
        try:
            account_id = int(account_id)
        except (TypeError, ValueError):
            return {"message": f"Invalid account id: {account_id}", "data": []}, 400

    # Build query
    q = db.session.query(
        AccountingLedgerLine,
        AccountingLedger.posting_date,
        AccountingLedger.voucher_no,
        AccountingLedger.source_type,
        AccountingLedger.source_id,
        AccountingLedger.project_code,
        AccountingLedger.remarks,
        AccountingLedger.is_reversal,
        AccountingLedger.is_reversed,
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id)

    if account_type == "CC":
        q = q.filter(AccountingLedgerLine.account_type == "CC", AccountingLedgerLine.cc_id == account_id)
    elif account_type == "Vendor":
        q = q.filter(AccountingLedgerLine.account_type == "Vendor", AccountingLedgerLine.vendor_id == account_id)
    elif account_type == "BankCash":
        q = q.filter(AccountingLedgerLine.account_type == "BankCash", AccountingLedgerLine.bank_cash_id == account_id)
    elif account_type == "PL":
        pl_ids = [cc.id for cc in CCCode.query.outerjoin(GroupMaster, GroupMaster.id == CCCode.group_id).filter(
            or_(CCCode.pl_linked.is_(True), GroupMaster.head_under == "Profit & Loss")).all()]
        q = q.filter(AccountingLedgerLine.account_type == "CC", or_(
            AccountingLedgerLine.cc_id.in_(pl_ids or [-1]), AccountingLedgerLine.cc_id.is_(None)))
        if pl_part == "pl_bf" and from_date:
            to_date, from_date = from_date - __import__("datetime").timedelta(days=1), None
    else:
        return {"message": f"Unknown account_type: {account_type}", "data": []}, 400

    if from_date:
        q = q.filter(AccountingLedger.posting_date >= from_date)
    if to_date:
        q = q.filter(AccountingLedger.posting_date <= to_date)
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)

    q = q.order_by(AccountingLedger.posting_date, AccountingLedger.id, AccountingLedgerLine.sl_no)

    # Group by source type
    by_source = {}
    total_dr = Decimal("0")
    total_cr = Decimal("0")

    for line, post_date, voucher_no, src_type, src_id, proj, remark, is_rev, is_revd in q.all():
        dr = float(line.amount) if line.dr_cr == "Dr" else 0.0
        cr = float(line.amount) if line.dr_cr == "Cr" else 0.0
        total_dr += _d(dr)
        total_cr += _d(cr)

        link = _doc_link(src_type, src_id)
        # counted like every report (the pair nets to zero); the UI marks them
        is_cancelled, cancel_label = _cancel_flags(is_rev, is_revd)

        entry = {
            "date": _fmt_date(post_date),
            "voucherNo": voucher_no,
            "sourceId": src_id,
            "projectCode": proj,
            "narration": line.narration or remark or "",
            "drCr": line.dr_cr,
            "debit": dr,
            "credit": cr,
            "link": link,
            "isCancelled": is_cancelled,
            "cancelLabel": cancel_label,
        }

        label = SOURCE_TYPE_LABELS.get(src_type, src_type or "Other")
        by_source.setdefault(label, []).append(entry)

    if account_type == "CC":
        # STIH shows the material at site (closing stock) on top of its ledger
        from .closing_stock import closing_stock_active, stock_items, stock_narration
        cc_obj = CCCode.query.get(account_id)
        if cc_obj and cc_obj.cc_code == SIH_CC and closing_stock_active():
            st = []
            for it in stock_items(to_date, project_code):
                v = float(it["value"])
                total_dr += _d(v)
                st.append({"date": _fmt_date(to_date), "voucherNo": it["itemCode"], "sourceId": None,
                           "projectCode": it["projectCode"], "drCr": "Dr", "debit": v, "credit": 0.0,
                           "narration": stock_narration("Closing stock", it),
                           "link": None, "isCancelled": False, "cancelLabel": None})
            if st:
                by_source["Closing stock (material at site)"] = st

    if account_type == "PL":
        # the stock adjustment inside the P&L A/c (see closing_stock.py)
        from .closing_stock import closing_stock_active, stock_total, opening_date
        if closing_stock_active():
            st = []
            if pl_part == "pl_cur" and from_date:
                st.append(("Opening stock", opening_date(from_date), "Dr", stock_total(opening_date(from_date), project_code)))
            st.append(("Closing stock", to_date, "Cr", stock_total(to_date, project_code)))
            entries = []
            for label, d, side, amt in st:
                if not amt:
                    continue
                dr = float(amt) if side == "Dr" else 0.0
                cr = float(amt) if side == "Cr" else 0.0
                total_dr += _d(dr)
                total_cr += _d(cr)
                entries.append({"date": _fmt_date(d), "voucherNo": "STOCK", "sourceId": None,
                                "projectCode": project_code, "drCr": side, "debit": dr, "credit": cr,
                                "narration": f"{label} — material at site, valued from the stock ledger",
                                "link": None, "isCancelled": False, "cancelLabel": None})
            if entries:
                by_source["Stock adjustment"] = entries

    account_name = ("Profit & Loss A/c" + (" — brought forward" if pl_part == "pl_bf" else
                    " — current period" if pl_part == "pl_cur" else "")
                    if account_type == "PL" else _get_account_name(account_type, account_id))

    # Build grouped response
    groups = []
    for label, entries in by_source.items():
        grp_dr = sum(e["debit"] for e in entries)
        grp_cr = sum(e["credit"] for e in entries)
        groups.append({
            "sourceType": label,
            "entries": entries,
            "count": len(entries),
            "totalDebit": grp_dr,
            "totalCredit": grp_cr,
        })

    groups.sort(key=lambda g: g["totalDebit"] + g["totalCredit"], reverse=True)

    return {
        "message": "OK",
        "data": {
            "accountType": account_type,
            "accountId": account_id,
            "accountName": account_name,
            "fromDate": _fmt_date(from_date),
            "toDate": _fmt_date(to_date),
            "projectCode": project_code,
            "totalDebit": float(total_dr),
            "totalCredit": float(total_cr),
            "net": float(total_dr - total_cr),
            "groups": groups,
        },
    }, 200


def _stock_reconciliation(part, from_date, to_date, project_code):
    """Item-wise make-up of the Opening / Closing Stock rows."""
    from .closing_stock import stock_items, opening_date, stock_narration
    if part not in ("open", "close", "stock_open", "stock_close"):
        return {"message": f"Unknown stock row: {part}", "data": []}, 400
    is_open = part.endswith("open")
    as_of = opening_date(from_date) if is_open else to_date
    items = stock_items(as_of, project_code) if (as_of or not is_open) else []
    side = "Dr" if is_open else "Cr"
    by_cc, total = {}, Decimal("0")
    for it in sorted(items, key=lambda r: (r["ccCode"] or "", r["itemCode"] or "")):
        total += it["value"]
        v = float(it["value"])
        by_cc.setdefault(f'{it["ccCode"]} - {it["ccName"]}', []).append({
            "date": _fmt_date(as_of), "voucherNo": it["itemCode"], "sourceId": None,
            "projectCode": it["projectCode"], "drCr": side,
            "debit": v if side == "Dr" else 0.0, "credit": v if side == "Cr" else 0.0,
            "narration": stock_narration("Opening stock" if is_open else "Closing stock", it),
            "link": None, "isCancelled": False, "cancelLabel": None,
        })
    groups = [{"sourceType": k, "entries": e, "count": len(e),
               "totalDebit": sum(x["debit"] for x in e), "totalCredit": sum(x["credit"] for x in e)}
              for k, e in by_cc.items()]
    groups.sort(key=lambda g: g["totalDebit"] + g["totalCredit"], reverse=True)
    return {"message": "OK", "data": {
        "accountType": "STOCK", "accountId": part,
        "accountName": ("Opening" if is_open else "Closing") + " Stock — material at site",
        "fromDate": _fmt_date(as_of), "toDate": _fmt_date(as_of), "projectCode": project_code,
        "totalDebit": float(total) if is_open else 0.0, "totalCredit": 0.0 if is_open else float(total),
        "net": float(total if is_open else -total), "groups": groups,
    }}, 200


# ═══════════════════════════════════════════════════════════════════════════
# VENDOR LEDGER (from central accounting)
# ═══════════════════════════════════════════════════════════════════════════

def get_vendor_ledger_central(params):
    vendor_id = params.get("vendor_id")
    if not vendor_id:
        return {"message": "vendor_id required", "data": []}, 400
    params_copy = dict(params)
    params_copy["account_type"] = "Vendor"
    params_copy["account_id"] = vendor_id
    return get_general_ledger(params_copy)


# ═══════════════════════════════════════════════════════════════════════════
# CUSTOMER (DEBTOR) LEDGER
# ═══════════════════════════════════════════════════════════════════════════

def get_customer_ledger(params):
    vendor_id = params.get("vendor_id")
    if not vendor_id:
        return {"message": "vendor_id (debtor) required", "data": []}, 400
    params_copy = dict(params)
    params_copy["account_type"] = "Vendor"
    params_copy["account_id"] = vendor_id
    return get_general_ledger(params_copy)


# ═══════════════════════════════════════════════════════════════════════════
# BANK LEDGER
# ═══════════════════════════════════════════════════════════════════════════

def get_bank_ledger(params):
    bank_cash_id = params.get("bank_cash_id")
    if not bank_cash_id:
        return {"message": "bank_cash_id required", "data": []}, 400
    params_copy = dict(params)
    params_copy["account_type"] = "BankCash"
    params_copy["account_id"] = bank_cash_id
    return get_general_ledger(params_copy)


# ═══════════════════════════════════════════════════════════════════════════
# CC-CODE LEDGER (Cost Centre / Account Ledger)
# ═══════════════════════════════════════════════════════════════════════════

def get_cc_ledger(params):
    cc_id = params.get("cc_id")
    if not cc_id:
        return {"message": "cc_id required", "data": []}, 400
    params_copy = dict(params)
    params_copy["account_type"] = "CC"
    params_copy["account_id"] = cc_id
    return get_general_ledger(params_copy)


# ═══════════════════════════════════════════════════════════════════════════
# DAY BOOK
# ═══════════════════════════════════════════════════════════════════════════

def get_day_book(params):
    target_date = _parse_date(params.get("date") or params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))
    project_code = params.get("project_code")

    if not target_date:
        return {"message": "date or from_date required", "data": []}, 400

    q = db.session.query(AccountingLedger)
    if to_date and to_date != target_date:
        q = q.filter(AccountingLedger.posting_date >= target_date,
                      AccountingLedger.posting_date <= to_date)
    else:
        q = q.filter(AccountingLedger.posting_date == target_date)
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)
    source_type = params.get("source_type")
    if source_type:
        q = q.filter(AccountingLedger.source_type == source_type)

    include_cancelled = _include_cancelled(params)
    cancelled_count = q.filter(_cancelled()).count()
    if not include_cancelled:
        q = q.filter(_not_cancelled())

    q = q.order_by(AccountingLedger.posting_date.desc(), AccountingLedger.id.desc())

    postings = q.all()

    # Bulk-load all lines' account names to avoid N+1
    all_lines = []
    for p in postings:
        all_lines.extend(p.lines)
    db_cc_ids = {l.cc_id for l in all_lines if l.account_type == "CC" and l.cc_id}
    db_vendor_ids = {l.vendor_id for l in all_lines if l.account_type == "Vendor" and l.vendor_id}
    db_bc_ids = {l.bank_cash_id for l in all_lines if l.account_type == "BankCash" and l.bank_cash_id}

    name_cache = {}
    if db_cc_ids:
        for cc in CCCode.query.filter(CCCode.id.in_(list(db_cc_ids))).all():
            name_cache[("CC", cc.id)] = f"{cc.cc_code} - {cc.cc_name}"
    if db_vendor_ids:
        for v in Vendor.query.filter(Vendor.id.in_(list(db_vendor_ids))).all():
            name_cache[("Vendor", v.id)] = f"{v.ledger_code} - {v.ledger_name}"
    if db_bc_ids:
        for bc in BankCash.query.filter(BankCash.id.in_(list(db_bc_ids))).all():
            name_cache[("BankCash", bc.id)] = f"{bc.bank_code} - {_bc_display_name(bc)}"

    entries = []
    for posting in postings:
        lines_data = []
        for line in posting.lines:
            acct_id = line.cc_id or line.vendor_id or line.bank_cash_id
            lines_data.append({
                "slNo": line.sl_no,
                "accountType": line.account_type,
                "accountName": name_cache.get((line.account_type, acct_id), str(acct_id)),
                "drCr": line.dr_cr,
                "amount": float(line.amount),
                "narration": line.narration,
            })

        is_cancelled, cancel_label = _cancel_flags(posting.is_reversal, posting.is_reversed)
        entries.append({
            "postingId": posting.id,
            "date": _fmt_date(posting.posting_date),
            "voucherNo": posting.voucher_no,
            "sourceType": posting.source_type,
            "sourceTypeLabel": SOURCE_TYPE_LABELS.get(posting.source_type, posting.source_type),
            "sourceId": posting.source_id,
            "projectCode": posting.project_code,
            "totalDebit": float(posting.total_debit),
            "totalCredit": float(posting.total_credit),
            "remarks": posting.remarks,
            "isCancelled": is_cancelled,
            "cancelLabel": cancel_label,
            "lines": lines_data,
        })

    return {
        "message": "OK",
        "data": {
            "date": _fmt_date(target_date),
            "projectCode": project_code,
            "includeCancelled": include_cancelled,
            "cancelledCount": cancelled_count,
            "entries": entries,
            "totalDebit": sum(e["totalDebit"] for e in entries),
            "totalCredit": sum(e["totalCredit"] for e in entries),
        },
    }, 200


# ═══════════════════════════════════════════════════════════════════════════
# VOUCHER REGISTER
# ═══════════════════════════════════════════════════════════════════════════

def get_voucher_register(params):
    from_date = _parse_date(params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))
    project_code = params.get("project_code")
    source_type = params.get("source_type")

    q = AccountingLedger.query
    if from_date:
        q = q.filter(AccountingLedger.posting_date >= from_date)
    if to_date:
        q = q.filter(AccountingLedger.posting_date <= to_date)
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)
    if source_type:
        q = q.filter(AccountingLedger.source_type == source_type)
    include_cancelled = _include_cancelled(params)
    cancelled_count = q.filter(_cancelled()).count()
    if not include_cancelled:
        q = q.filter(_not_cancelled())
    q = q.order_by(AccountingLedger.posting_date, AccountingLedger.id)

    entries = []
    for posting in q.all():
        is_cancelled, cancel_label = _cancel_flags(posting.is_reversal, posting.is_reversed)
        entries.append({
            "isCancelled": is_cancelled,
            "cancelLabel": cancel_label,
            "postingId": posting.id,
            "date": _fmt_date(posting.posting_date),
            "voucherNo": posting.voucher_no,
            "sourceType": posting.source_type,
            "sourceTypeLabel": SOURCE_TYPE_LABELS.get(posting.source_type, posting.source_type),
            "sourceId": posting.source_id,
            "projectCode": posting.project_code,
            "totalDebit": float(posting.total_debit),
            "totalCredit": float(posting.total_credit),
            "isReversal": posting.is_reversal,
            "remarks": posting.remarks,
        })

    return {
        "message": "OK",
        "data": {
            "fromDate": _fmt_date(from_date),
            "toDate": _fmt_date(to_date),
            "includeCancelled": include_cancelled,
            "cancelledCount": cancelled_count,
            "entries": entries,
        },
    }, 200


# ═══════════════════════════════════════════════════════════════════════════
# OUTSTANDING RECEIVABLES / PAYABLES
# ═══════════════════════════════════════════════════════════════════════════

def get_outstanding_payables(params):
    """Every party with a net credit (we owe them) — the Balance Sheet's Sundry
    Creditors. A client is in it when it paid more than we billed (advance)."""
    as_of_date = _parse_date(params.get("as_of_date") or params.get("to_date"))
    project_code = params.get("project_code")

    q = db.session.query(
        AccountingLedgerLine.vendor_id,
        func.coalesce(func.sum(case(
            (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
            else_=literal_column("0"),
        )), 0).label("dr"),
        func.coalesce(func.sum(case(
            (AccountingLedgerLine.dr_cr == "Cr", AccountingLedgerLine.amount),
            else_=literal_column("0"),
        )), 0).label("cr"),
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id).filter(
        AccountingLedgerLine.account_type == "Vendor",
        _not_cancelled(),
    )
    if as_of_date:
        q = q.filter(AccountingLedger.posting_date <= as_of_date)
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)
    if isinstance(params.get("project_codes"), list):  # from ai/finance_ask.py; never from a URL
        q = q.filter(AccountingLedger.project_code.in_(params["project_codes"]))
    q = q.group_by(AccountingLedgerLine.vendor_id)

    rows = []
    total = Decimal("0")
    for vid, dr, cr in q.all():
        net = _d(cr) - _d(dr)
        if net <= 0:
            continue
        v = Vendor.query.get(vid)
        if not v:
            continue
        rows.append({
            "vendorId": v.id,
            "ledgerCode": v.ledger_code,
            "ledgerName": v.ledger_name,
            "partyType": "Client" if v.is_debtor else "Vendor",
            "note": "Advance received from client" if v.is_debtor else "",
            "outstanding": float(net),
        })
        total += net

    rows.sort(key=lambda r: r["outstanding"], reverse=True)

    return {
        "message": "OK",
        "data": {
            "asOfDate": _fmt_date(as_of_date),
            "rows": rows,
            "total": float(total),
        },
    }, 200


def get_outstanding_receivables(params):
    """Every party with a net debit (they owe us) — the Balance Sheet's Sundry
    Debtors. A vendor is in it when it was paid more than it billed (advance)."""
    as_of_date = _parse_date(params.get("as_of_date") or params.get("to_date"))
    project_code = params.get("project_code")

    q = db.session.query(
        AccountingLedgerLine.vendor_id,
        func.coalesce(func.sum(case(
            (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
            else_=literal_column("0"),
        )), 0).label("dr"),
        func.coalesce(func.sum(case(
            (AccountingLedgerLine.dr_cr == "Cr", AccountingLedgerLine.amount),
            else_=literal_column("0"),
        )), 0).label("cr"),
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id).filter(
        AccountingLedgerLine.account_type == "Vendor",
        _not_cancelled(),
    )
    if as_of_date:
        q = q.filter(AccountingLedger.posting_date <= as_of_date)
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)
    if isinstance(params.get("project_codes"), list):  # from ai/finance_ask.py; never from a URL
        q = q.filter(AccountingLedger.project_code.in_(params["project_codes"]))
    q = q.group_by(AccountingLedgerLine.vendor_id)

    rows = []
    total = Decimal("0")
    for vid, dr, cr in q.all():
        net = _d(dr) - _d(cr)
        if net <= 0:
            continue
        v = Vendor.query.get(vid)
        if not v:
            continue
        rows.append({
            "vendorId": v.id,
            "ledgerCode": v.ledger_code,
            "ledgerName": v.ledger_name,
            "partyType": "Client" if v.is_debtor else "Vendor",
            "note": "Advance / excess paid to vendor" if not v.is_debtor else "",
            "outstanding": float(net),
        })
        total += net

    rows.sort(key=lambda r: r["outstanding"], reverse=True)

    return {
        "message": "OK",
        "data": {
            "asOfDate": _fmt_date(as_of_date),
            "rows": rows,
            "total": float(total),
        },
    }, 200


# ═══════════════════════════════════════════════════════════════════════════
# GST SUMMARY
# ═══════════════════════════════════════════════════════════════════════════

def _gst_ccs():
    """{cc_id: ("Input"|"Output", "IGST"|"CGST"|"SGST")} from CCCode.gst_account_type."""
    out = {}
    for cc in CCCode.query.filter(CCCode.gst_account_type.isnot(None)).all():
        direction, _, kind = (cc.gst_account_type or "").upper().partition("_")
        if direction in ("INPUT", "OUTPUT") and kind:
            out[cc.id] = (direction.title(), kind)
    return out


def get_gst_summary(params):
    """
    GST input / output by type, from the GST ACCOUNTS themselves, netted.
    Classified by the account (CC gst_account_type), not by the Dr/Cr side:
    a debit note reverses input credit (Cr on an input account) and a credit
    note reverses output (Dr on an output account) — both reduce their own
    side instead of being counted on the other one. GST posted through
    journals (no gst_type on the line) is included too.
    """
    from_date = _parse_date(params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))
    project_code = params.get("project_code")

    gst = _gst_ccs()
    input_gst, output_gst = {}, {}
    if gst:
        q = db.session.query(
            AccountingLedgerLine.cc_id,
            func.coalesce(func.sum(case(
                (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
                else_=-AccountingLedgerLine.amount,
            )), 0),
        ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id).filter(
            AccountingLedgerLine.account_type == "CC",
            AccountingLedgerLine.cc_id.in_(list(gst)),
            _not_cancelled(),
        )
        if from_date:
            q = q.filter(AccountingLedger.posting_date >= from_date)
        if to_date:
            q = q.filter(AccountingLedger.posting_date <= to_date)
        if project_code:
            q = q.filter(AccountingLedger.project_code == project_code)
        for cc_id, net in q.group_by(AccountingLedgerLine.cc_id).all():
            direction, kind = gst[cc_id]
            net = float(net or 0)
            if direction == "Input":
                input_gst[kind] = round(input_gst.get(kind, 0) + net, 2)          # Dr - Cr
            else:
                output_gst[kind] = round(output_gst.get(kind, 0) - net, 2)        # Cr - Dr

    total_input = round(sum(input_gst.values()), 2)
    total_output = round(sum(output_gst.values()), 2)

    return {
        "message": "OK",
        "data": {
            "fromDate": _fmt_date(from_date),
            "toDate": _fmt_date(to_date),
            "input": input_gst,
            "output": output_gst,
            "totalInput": total_input,
            "totalOutput": total_output,
            "netPayable": round(total_output - total_input, 2),
        },
    }, 200


def get_gst_reconciliation(params):
    gst_type = params.get("gst_type")
    dr_cr = params.get("dr_cr")
    from_date = _parse_date(params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))
    project_code = params.get("project_code")

    if not gst_type and not dr_cr:
        return {"message": "gst_type or dr_cr required", "data": []}, 400

    q = db.session.query(
        AccountingLedgerLine,
        AccountingLedger.posting_date,
        AccountingLedger.voucher_no,
        AccountingLedger.source_type,
        AccountingLedger.source_id,
        AccountingLedger.project_code,
        AccountingLedger.remarks,
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id
    ).filter(AccountingLedgerLine.account_type == "CC", _not_cancelled())

    # Drill into the GST ACCOUNTS (same basis as the summary): dr_cr picks
    # the side (Dr = input accounts, Cr = output accounts); both debits and
    # credits on those accounts are listed so reversals net off.
    direction = "Input" if dr_cr == "Dr" else "Output" if dr_cr == "Cr" else None
    ids = [cid for cid, (d, k) in _gst_ccs().items()
           if (direction is None or d == direction) and (not gst_type or k == gst_type.upper())]
    q = q.filter(AccountingLedgerLine.cc_id.in_(ids or [-1]))
    if from_date:
        q = q.filter(AccountingLedger.posting_date >= from_date)
    if to_date:
        q = q.filter(AccountingLedger.posting_date <= to_date)
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)

    q = q.order_by(AccountingLedger.posting_date, AccountingLedger.id, AccountingLedgerLine.sl_no)

    by_source = {}
    total_dr = Decimal("0")
    total_cr = Decimal("0")

    for line, post_date, voucher_no, src_type, src_id, proj, remark in q.all():
        dr = float(line.amount) if line.dr_cr == "Dr" else 0.0
        cr = float(line.amount) if line.dr_cr == "Cr" else 0.0
        total_dr += _d(dr)
        total_cr += _d(cr)

        link = _doc_link(src_type, src_id)

        entry = {
            "date": _fmt_date(post_date),
            "voucherNo": voucher_no,
            "sourceId": src_id,
            "projectCode": proj,
            "narration": line.narration or remark or "",
            "drCr": line.dr_cr,
            "debit": dr,
            "credit": cr,
            "link": link,
        }

        label = SOURCE_TYPE_LABELS.get(src_type, src_type or "Other")
        by_source.setdefault(label, []).append(entry)

    groups = []
    for label, entries in by_source.items():
        grp_dr = sum(e["debit"] for e in entries)
        grp_cr = sum(e["credit"] for e in entries)
        groups.append({
            "sourceType": label,
            "entries": entries,
            "count": len(entries),
            "totalDebit": grp_dr,
            "totalCredit": grp_cr,
        })

    groups.sort(key=lambda g: g["totalDebit"] + g["totalCredit"], reverse=True)

    side_label = "Input" if dr_cr == "Dr" else "Output" if dr_cr == "Cr" else "All"
    type_label = gst_type or "All Types"

    return {
        "message": "OK",
        "data": {
            "accountType": "GST",
            "accountId": gst_type or "all",
            "accountName": f"{type_label} — {side_label} GST",
            "fromDate": _fmt_date(from_date),
            "toDate": _fmt_date(to_date),
            "projectCode": project_code,
            "totalDebit": float(total_dr),
            "totalCredit": float(total_cr),
            "net": float(total_dr - total_cr),
            "groups": groups,
        },
    }, 200


# ═══════════════════════════════════════════════════════════════════════════
# PROJECT FINANCIAL SUMMARY
# ═══════════════════════════════════════════════════════════════════════════

def get_project_summary(params):
    project_code = params.get("project_code")
    from_date = _parse_date(params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))

    base_filter = []
    if project_code:
        base_filter.append(AccountingLedger.project_code == project_code)
    if from_date:
        base_filter.append(AccountingLedger.posting_date >= from_date)
    if to_date:
        base_filter.append(AccountingLedger.posting_date <= to_date)

    # CC and BankCash: simple group by account_type + dr_cr
    q = db.session.query(
        AccountingLedgerLine.account_type,
        AccountingLedgerLine.dr_cr,
        func.sum(AccountingLedgerLine.amount).label("total"),
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id
    ).filter(AccountingLedgerLine.account_type.in_(["CC", "BankCash"]), _not_cancelled(), *base_filter
    ).group_by(AccountingLedgerLine.account_type, AccountingLedgerLine.dr_cr)

    summary = {}
    for acct_type, dr_cr, total in q.all():
        summary[f"{acct_type}_{dr_cr}"] = float(total or 0)

    # Vendor lines: split by is_debtor (sundry debtors vs sundry creditors)
    vq = db.session.query(
        func.coalesce(Vendor.is_debtor, False).label("is_debtor"),
        AccountingLedgerLine.dr_cr,
        func.sum(AccountingLedgerLine.amount).label("total"),
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id
    ).outerjoin(Vendor, AccountingLedgerLine.vendor_id == Vendor.id
    ).filter(AccountingLedgerLine.account_type == "Vendor", _not_cancelled(), *base_filter
    ).group_by("is_debtor", AccountingLedgerLine.dr_cr)

    for is_debtor, dr_cr, total in vq.all():
        # an empty flag comes as a row of its own (see get_group_ledger): add up
        key = f"{'debtor' if is_debtor else 'creditor'}_{dr_cr}"
        summary[key] = round(summary.get(key, 0) + float(total or 0), 2)

    return {
        "message": "OK",
        "data": {
            "projectCode": project_code,
            "ccDebit": summary.get("CC_Dr", 0),
            "ccCredit": summary.get("CC_Cr", 0),
            "creditorDebit": summary.get("creditor_Dr", 0),
            "creditorCredit": summary.get("creditor_Cr", 0),
            "debtorDebit": summary.get("debtor_Dr", 0),
            "debtorCredit": summary.get("debtor_Cr", 0),
            "bankDebit": summary.get("BankCash_Dr", 0),
            "bankCredit": summary.get("BankCash_Cr", 0),
            # backward compat: total vendor = creditor + debtor
            "vendorDebit": summary.get("creditor_Dr", 0) + summary.get("debtor_Dr", 0),
            "vendorCredit": summary.get("creditor_Cr", 0) + summary.get("debtor_Cr", 0),
        },
    }, 200


# ═══════════════════════════════════════════════════════════════════════════
# GROUP-WISE LEDGER
# ═══════════════════════════════════════════════════════════════════════════

def get_group_ledger(params):
    """
    Tally-style Group Summary.
    Shows ALL groups from GroupMaster (even zero-balance) with Dr/Cr totals
    aggregated from CC, Vendor and BankCash account lines.
    """
    from_date = _parse_date(params.get("from_date"))
    to_date = _parse_date(params.get("to_date"))
    project_code = params.get("project_code")

    date_filters = []
    if from_date:
        date_filters.append(AccountingLedger.posting_date >= from_date)
    if to_date:
        date_filters.append(AccountingLedger.posting_date <= to_date)
    if project_code:
        date_filters.append(AccountingLedger.project_code == project_code)

    # Start with ALL active groups — Tally shows every group
    all_groups = GroupMaster.query.filter(
        GroupMaster.status != "Deleted",
    ).order_by(GroupMaster.group_name).all()

    # accounts without a group in the master still count, on rows of their own
    ungrouped = {k: {"dr": Decimal("0"), "cr": Decimal("0")} for k in ("UNGROUPED_BANKS", "UNGROUPED_CC")}
    group_totals = {}
    for g in all_groups:
        group_totals[g.id] = {"dr": Decimal("0"), "cr": Decimal("0")}

    _dr_sum = func.coalesce(func.sum(case(
        (AccountingLedgerLine.dr_cr == "Dr", AccountingLedgerLine.amount),
        else_=literal_column("0"),
    )), 0)
    _cr_sum = func.coalesce(func.sum(case(
        (AccountingLedgerLine.dr_cr == "Cr", AccountingLedgerLine.amount),
        else_=literal_column("0"),
    )), 0)

    # --- 1) CC accounts: aggregate per cc_id, then map to groups ---
    # CC codes have group_id (BS group) and optionally pl_group_id (P&L group
    # when pl_linked=True).  Each CC's totals go under its native group_id,
    # AND also under pl_group_id when pl_linked is set.
    cc_balances = db.session.query(
        AccountingLedgerLine.cc_id, _dr_sum.label("dr"), _cr_sum.label("cr"),
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id
    ).filter(AccountingLedgerLine.account_type == "CC", _not_cancelled(), *date_filters
    ).group_by(AccountingLedgerLine.cc_id).all()

    if cc_balances:
        cc_obj_ids = [row[0] for row in cc_balances]
        cc_objs = CCCode.query.filter(CCCode.id.in_(cc_obj_ids)).all()
        cc_map = {cc.id: cc for cc in cc_objs}

        for cc_id, dr, cr in cc_balances:
            cc = cc_map.get(cc_id)
            dr_val = _d(dr)
            cr_val = _d(cr)
            if not cc:
                ungrouped["UNGROUPED_CC"]["dr"] += dr_val
                ungrouped["UNGROUPED_CC"]["cr"] += cr_val
                continue
            # pl_linked overrides: use pl_group_id instead of group_id
            if cc.pl_linked and cc.pl_group_id:
                gid = cc.pl_group_id
            else:
                gid = cc.group_id
            t = (group_totals.setdefault(gid, {"dr": Decimal("0"), "cr": Decimal("0")}) if gid
                 else ungrouped["UNGROUPED_CC"])
            t["dr"] += dr_val
            t["cr"] += cr_val

    # --- 2) BankCash accounts: group via BankCash.group_id ---
    bank_q = db.session.query(
        BankCash.group_id, _dr_sum.label("dr"), _cr_sum.label("cr"),
    ).join(AccountingLedgerLine, AccountingLedgerLine.bank_cash_id == BankCash.id
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id
    ).filter(AccountingLedgerLine.account_type == "BankCash", _not_cancelled(), *date_filters
    ).group_by(BankCash.group_id)

    for gid, dr, cr in bank_q.all():
        t = (group_totals.setdefault(gid, {"dr": Decimal("0"), "cr": Decimal("0")}) if gid
             else ungrouped["UNGROUPED_BANKS"])
        t["dr"] += _d(dr)
        t["cr"] += _d(cr)

    # --- 3) Vendor accounts: use is_debtor flag directly ---
    # Vendors don't have group_id; is_debtor determines Creditor vs Debtor
    vendor_q = db.session.query(
        func.coalesce(Vendor.is_debtor, False).label("is_debtor"),
        _dr_sum.label("dr"), _cr_sum.label("cr"),
    ).join(AccountingLedger, AccountingLedgerLine.posting_id == AccountingLedger.id
    ).outerjoin(Vendor, AccountingLedgerLine.vendor_id == Vendor.id
    ).filter(AccountingLedgerLine.account_type == "Vendor", _not_cancelled(), *date_filters
    ).group_by("is_debtor")

    # Postgres groups by the column itself, so vendors with the flag empty and
    # vendors with it off come as two rows: both are creditors, add them up
    vendor_rows = {}  # "creditor"/"debtor" -> {dr, cr}
    for is_debtor, dr, cr in vendor_q.all():
        t = vendor_rows.setdefault("debtor" if is_debtor else "creditor", {"dr": Decimal("0"), "cr": Decimal("0")})
        t["dr"] += _d(dr)
        t["cr"] += _d(cr)

    # --- Build result rows ---
    rows = []
    group_map = {g.id: g for g in all_groups}

    for gid, totals in group_totals.items():
        dr = totals["dr"]
        cr = totals["cr"]
        net = float(dr - cr)
        grp = group_map.get(gid)
        rows.append({
            "groupId": gid,
            "groupName": grp.group_name if grp else "Ungrouped",
            "headUnder": grp.head_under if grp else None,
            "debit": float(dr),
            "credit": float(cr),
            "net": net,
        })

    # Vendor rows always appear as dedicated Balance Sheet entries
    for key, label, group_key in [("creditor", "Sundry Creditors", "SUNDRY_CREDITORS"),
                                  ("debtor", "Sundry Debtors", "SUNDRY_DEBTORS")]:
        totals = vendor_rows.get(key, {"dr": Decimal("0"), "cr": Decimal("0")})
        dr = totals["dr"]
        cr = totals["cr"]
        rows.append({
            "groupId": None,
            "groupKey": group_key,  # breakdown API key for these vendor rows
            "groupName": label,
            "headUnder": "Balance Sheet",
            "debit": float(dr),
            "credit": float(cr),
            "net": float(dr - cr),
        })

    for key, label in (("UNGROUPED_BANKS", "Bank & Cash (no group set)"), ("UNGROUPED_CC", "CC codes (no group set)")):
        dr, cr = ungrouped[key]["dr"], ungrouped[key]["cr"]
        if dr or cr:
            rows.append({"groupId": None, "groupKey": key, "groupName": label,
                         "headUnder": "Balance Sheet" if key == "UNGROUPED_BANKS" else None,
                         "debit": float(dr), "credit": float(cr), "net": float(dr - cr)})

    rows.sort(key=lambda r: r["groupName"])

    return {
        "message": "OK",
        "data": {
            "fromDate": _fmt_date(from_date),
            "toDate": _fmt_date(to_date),
            "rows": rows,
        },
    }, 200


# ═══════════════════════════════════════════════════════════════════════════
# FINANCIAL YEAR MANAGEMENT
# ═══════════════════════════════════════════════════════════════════════════

def list_financial_years():
    years = FinancialYear.query.order_by(FinancialYear.start_date.desc()).all()
    return {
        "message": "OK",
        "data": [{
            "id": fy.id,
            "fyCode": fy.fy_code,
            "startDate": _fmt_date(fy.start_date),
            "endDate": _fmt_date(fy.end_date),
            "isLocked": fy.is_locked,
            "isCurrent": fy.is_current,
        } for fy in years],
    }, 200


def create_financial_year(data, user_id):
    from datetime import date as date_type

    fy_code = data.get("fy_code")
    start_date = _parse_date(data.get("start_date"))
    end_date = _parse_date(data.get("end_date"))

    if not fy_code or not start_date or not end_date:
        return {"message": "fy_code, start_date, end_date required", "data": []}, 400

    if end_date <= start_date:
        return {"message": "End date must be after start date", "data": []}, 400
    existing = FinancialYear.query.filter_by(fy_code=fy_code).first()
    if existing:
        return {"message": f"FY {fy_code} already exists", "data": []}, 409
    clash = FinancialYear.query.filter(FinancialYear.start_date <= end_date, FinancialYear.end_date >= start_date).first()
    if clash:
        return {"message": f"These dates overlap FY {clash.fy_code}", "data": []}, 409

    fy = FinancialYear(
        fy_code=fy_code,
        start_date=start_date,
        end_date=end_date,
        created_by=user_id,
    )
    db.session.add(fy)
    db.session.commit()

    return {"message": f"Financial Year {fy_code} created", "data": {"id": fy.id}}, 201


def set_financial_year_lock(fy_id, data):
    """Lock (or unlock) a financial year. In a locked year nothing can be
    posted, cancelled or sent back, so its reports no longer change."""
    fy = db.session.get(FinancialYear, fy_id)
    if not fy:
        return {"message": "Financial year not found", "data": []}, 404
    if not isinstance((data or {}).get("locked"), bool):
        return {"message": "locked must be true or false", "data": []}, 400
    fy.is_locked = data["locked"]
    db.session.commit()
    return {"message": f"Financial Year {fy.fy_code} {'locked' if fy.is_locked else 'unlocked'}",
            "data": {"id": fy.id, "isLocked": fy.is_locked}}, 200


# ── GSTR-1 ─────────────────────────────────────────────────────────────────
# Approved sale invoices that carry GST are picked into the return of a month.
# An invoice picked once is in that month only and is not offered again.

GSTR1_PAGE = "gstr_1"
_GSTR1_SUMS = ("totalInvoice", "taxableValue", "igst", "cgst", "sgst", "totalGst")


def _gstr1_projects(user_id, action):
    """Project codes where the user holds the page right; None = every project (admins)."""
    from app.middleware.role_middleware import role_of
    from app.models.project import Project
    from app.models.project_role import ProjectUserRole
    from app.modules.setting.permission_service import get_user_permissions

    if role_of(user_id) in ("admin", "super_admin"):
        return None
    wanted = ("EDIT",) if action == "EDIT" else ("VIEW", "EDIT")
    mine = (db.session.query(Project.id, Project.project_code)
            .join(ProjectUserRole, ProjectUserRole.project_id == Project.id)
            .filter(ProjectUserRole.user_id == user_id).distinct().all())
    out = set()
    for pid, code in mine:
        perms = get_user_permissions(pid, user_id) or {}
        if any(perms.get(f"{GSTR1_PAGE}.{a}") for a in wanted):
            out.add(code)
    return out


def _month_end(month):
    """Last day of 'YYYY-MM', or None when it is not a month."""
    import calendar
    try:
        first = datetime.strptime(str(month or ""), "%Y-%m").date()
    except ValueError:
        return None
    if first.strftime("%Y-%m") != month:
        return None
    return first.replace(day=calendar.monthrange(first.year, first.month)[1])


def _gstr1_eligible():
    """SQL filters: an approved tax invoice (not a proforma) with GST."""
    return (
        SaleBillMaster.workflow_status == "Approved",
        func.coalesce(SaleBillMaster.status, "Active") == "Active",
        ~SaleBillMaster.mode.ilike("%proforma%"),
        SaleBillMaster.gst_amount > 0,
    )


def _gstr1_row(bill, include):
    orders = [bill.og_so] + [s.og_so for s in bill.sources]
    debtor = next((o.debtor for o in orders if o and o.debtor), None)
    gstin = ((debtor.gstin if debtor else None) or "").strip()
    tax = {"IGST": Decimal("0"), "CGST": Decimal("0"), "SGST": Decimal("0")}
    for line in bill.gst_lines:
        if line.is_selected and line.gst_type in tax:
            tax[line.gst_type] += _d(line.gst_amount)
    return {
        "id": bill.id,
        "siteCode": bill.project_code,
        "buyerGstin": "" if gstin.upper() in ("NA", "N/A", "NIL", "NONE", "-") else gstin,
        "buyerName": (debtor.ledger_name if debtor else None) or (bill.project.client_name if bill.project else "") or "",
        "invoiceDate": _fmt_date(bill.invoice_date),
        "invoiceNo": bill.sale_bill_no,
        "gstType": " + ".join(k for k, v in tax.items() if v),
        "totalInvoice": float(bill.total_invoice_amount or 0),
        "taxableValue": float(bill.basic_amount or 0),
        "igst": float(tax["IGST"]),
        "cgst": float(tax["CGST"]),
        "sgst": float(tax["SGST"]),
        "totalGst": float(bill.gst_amount or 0),
        # picked earlier, then rebacked / cancelled: shown, but left out of the total
        "counted": include,
        "workflowStatus": bill.workflow_status,
    }


def _gstr1_totals(rows):
    return {k: float(sum((_d(r[k]) for r in rows if r["counted"]), Decimal("0"))) for k in _GSTR1_SUMS}


def get_gstr1(params, user_id):
    """?month=YYYY-MM&project_code= -> invoices in that month's return, and those still to be picked."""
    month = params.get("month")
    end = _month_end(month)
    if not end:
        return {"message": "month is required as YYYY-MM", "data": []}, 400
    allowed = _gstr1_projects(user_id, "VIEW")
    if allowed is not None and not allowed:
        return {"message": "You do not have access to GSTR-1", "data": []}, 403
    editable = _gstr1_projects(user_id, "EDIT")

    q = SaleBillMaster.query.options(
        selectinload(SaleBillMaster.gst_lines),
        selectinload(SaleBillMaster.project),
        selectinload(SaleBillMaster.og_so).selectinload(OgSaleOrderMaster.debtor),
        selectinload(SaleBillMaster.sources).selectinload(SaleBillSource.og_so).selectinload(OgSaleOrderMaster.debtor),
    )
    if allowed is not None:
        q = q.filter(SaleBillMaster.project_code.in_(allowed))
    if params.get("project_code"):
        q = q.filter(SaleBillMaster.project_code == params.get("project_code"))
    q = q.order_by(SaleBillMaster.invoice_date, SaleBillMaster.sale_bill_no)

    picked = q.join(Gstr1Entry, Gstr1Entry.sale_bill_id == SaleBillMaster.id).filter(Gstr1Entry.month == month).all()
    good = {i for (i,) in db.session.query(SaleBillMaster.id)
            .filter(SaleBillMaster.id.in_([b.id for b in picked]), *_gstr1_eligible())} if picked else set()
    pending = (q.outerjoin(Gstr1Entry, Gstr1Entry.sale_bill_id == SaleBillMaster.id)
               .filter(Gstr1Entry.id.is_(None), SaleBillMaster.invoice_date <= end, *_gstr1_eligible()).all())

    rows = [_gstr1_row(b, b.id in good) for b in picked]
    waiting = [_gstr1_row(b, True) for b in pending]
    for r in rows + waiting:
        r["canEdit"] = editable is None or r["siteCode"] in editable
    return {"message": "OK", "data": {
        "month": month, "rows": rows, "totals": _gstr1_totals(rows), "pending": waiting,
    }}, 200


def _gstr1_ids(data):
    ids = data.get("saleBillIds")
    if not isinstance(ids, list) or not ids or not all(type(i) is int for i in ids):
        return None
    return sorted(set(ids))


def _gstr1_may_edit(bills, user_id):
    editable = _gstr1_projects(user_id, "EDIT")
    return editable is None or all(b.project_code in editable for b in bills)


def add_to_gstr1(data, user_id):
    """{month, saleBillIds: []} -> all of them go in the month's return, or none."""
    month, ids = data.get("month"), _gstr1_ids(data)
    end = _month_end(month)
    if not end or not ids:
        return {"message": "month and saleBillIds are required", "data": []}, 400
    bills = SaleBillMaster.query.filter(SaleBillMaster.id.in_(ids)).all()
    if not _gstr1_may_edit(bills, user_id):
        return {"message": "You need GSTR-1 edit permission in the site of every selected invoice", "data": []}, 403

    ready = {i for (i,) in db.session.query(SaleBillMaster.id)
             .filter(SaleBillMaster.id.in_(ids), SaleBillMaster.invoice_date <= end, *_gstr1_eligible())}
    if len(ready) != len(ids):
        bad = [b.sale_bill_no for b in bills if b.id not in ready]
        return {"message": "Only approved GST invoices dated up to the end of the month can be added"
                           + (f": check {', '.join(bad)}" if bad else ""), "data": []}, 400
    taken = "Some of these invoices are already in a GSTR-1 month. Refresh the page."
    if Gstr1Entry.query.filter(Gstr1Entry.sale_bill_id.in_(ids)).first():
        return {"message": taken, "data": []}, 409
    try:
        db.session.add_all([Gstr1Entry(sale_bill_id=i, month=month, added_by=user_id) for i in ids])
        db.session.commit()
    except IntegrityError:      # someone else picked one at the same moment
        db.session.rollback()
        return {"message": taken, "data": []}, 409
    return {"message": f"{len(ids)} invoice{'s' if len(ids) > 1 else ''} added to GSTR-1", "data": []}, 200


def remove_from_gstr1(data, user_id):
    """{month, saleBillIds: []} -> back to the list of invoices to pick."""
    month, ids = data.get("month"), _gstr1_ids(data)
    if not _month_end(month) or not ids:
        return {"message": "month and saleBillIds are required", "data": []}, 400
    entries = Gstr1Entry.query.filter(Gstr1Entry.month == month, Gstr1Entry.sale_bill_id.in_(ids)).all()
    if not entries:
        return {"message": "These invoices are not in this month", "data": []}, 404
    if not _gstr1_may_edit([e.sale_bill for e in entries], user_id):
        return {"message": "You need GSTR-1 edit permission in the site of every selected invoice", "data": []}, 403
    for e in entries:
        db.session.delete(e)
    db.session.commit()
    return {"message": f"{len(entries)} invoice{'s' if len(entries) > 1 else ''} removed from GSTR-1", "data": []}, 200
