import math
from sqlalchemy import func
from app.extensions import db
from app.utils.pagination import get_page_params, set_pagination
from datetime import datetime

from app.models.pettyCashDocketVoucher import PettyCashDocketVoucher
from app.models.contraEntry import ContraEntryMaster, ContraEntryLine
from app.models.bankCash import BankCash, BankCashProject
from app.models.project import Project
from app.models.accounting import AccountingLedger, AccountingLedgerLine
from app.models.billPaymentReceipt import BillPaymentReceiptMaster
from app.models.journalVoucher import PettyCashJournalLine, PettyCashJournalVoucher
from app.modules.finance.accounting.ledger_service import SOURCE_TYPE_LABELS
from app.response import res
from app.utils.date_utils import parse_date


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _account_payload(bc):
    return {
        "bankCashId":  bc.id,
        "bankCode":    bc.bank_code,
        "bankName":    bc.bank_holder_name or bc.bank_name,
        "accountType": bc.type,
    }


def _get_project_account_ids(project_code):
    """Return list of bank_cash_id values linked to the project."""
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return []
    rows = BankCashProject.query.filter_by(project_id=project.id).all()
    return [r.bank_cash_id for r in rows]


# ══════════════════════════════════════════════════════════════════
# 1. PROJECT LINKED ACCOUNTS
# ══════════════════════════════════════════════════════════════════

def get_project_linked_accounts(params):
    try:
        project_code = params.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        project = Project.query.filter_by(project_code=project_code).first()
        if not project:
            return res("Project not found", [], 404)

        # Load the BankCash rows directly in one query (avoids a lazy load per link row)
        banks = (
            BankCash.query
            .join(BankCashProject, BankCash.id == BankCashProject.bank_cash_id)
            .filter(BankCashProject.project_id == project.id)
            .order_by(BankCashProject.id)
            .all()
        )

        accounts = [_account_payload(bc) for bc in banks]
        return res("Project accounts fetched", {"accounts": accounts}, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# 2. ACCOUNT LEDGER
# ══════════════════════════════════════════════════════════════════

def _docket_settlements(project_code):
    """
    {(bill payment id, account id)} — payments of a Bulk Docket journal made from
    the same account the dockets were spent from. Those dockets are already on
    this ledger, so the payment that settles them must not be deducted again.
    """
    pay = BillPaymentReceiptMaster
    rows = (db.session.query(pay.id, PettyCashDocketVoucher.bank_cash_id)
            .join(PettyCashJournalVoucher, PettyCashJournalVoucher.linked_journal_id == pay.journal_entry_id)
            .join(PettyCashJournalLine, PettyCashJournalLine.journal_voucher_id == PettyCashJournalVoucher.id)
            .join(PettyCashDocketVoucher, PettyCashDocketVoucher.id == PettyCashJournalLine.docket_voucher_id)
            .filter(pay.project_code == project_code, PettyCashDocketVoucher.bank_cash_id.isnot(None)).distinct())
    return {(a, b) for a, b in rows}


def get_petty_cash_account_ledger(params):
    try:
        project_code = params.get("projectCode")
        bank_cash_id = params.get("bankCashId")
        page, limit  = get_page_params(params, default_limit=10) or (1, 10)
        page_size    = limit or 10**9  # limit=all → one page
        from_date    = params.get("fromDate")
        to_date      = params.get("toDate")

        if not project_code:
            return res("projectCode required", [], 400)

        # Resolve which account(s) to show
        if bank_cash_id:
            account_ids = [int(bank_cash_id)]
            bc = BankCash.query.get(int(bank_cash_id))
            if not bc:
                return res("Account not found", [], 404)
            account_info = _account_payload(bc)
        else:
            account_ids = _get_project_account_ids(project_code)
            if not account_ids:
                return res("No accounts linked to this project", [], 404)
            account_info = None  # multiple accounts

        # Load every account once; entries below look them up from this map
        if bank_cash_id:
            bc_map = {bc.id: bc}
        else:
            bc_map = {
                b.id: b
                for b in BankCash.query.filter(BankCash.id.in_(account_ids)).all()
            }

        # credit = money into the account, debit = money out of it
        def entry(day, kind, ref, text, account_id, money_in, money_out):
            acc = bc_map.get(account_id)
            return {
                "date": day, "type": kind, "referenceNo": ref, "description": text,
                "bankCode": acc.bank_code if acc else None, "accountType": acc.type if acc else None,
                "debit": float(money_out or 0), "credit": float(money_in or 0),
            }

        all_entries = []

        # Contra: a Dr line puts money INTO the account, a Cr line takes it out
        contra_q = (
            db.session.query(ContraEntryLine, ContraEntryMaster)
            .join(ContraEntryMaster, ContraEntryMaster.id == ContraEntryLine.contra_id)
            .filter(
                ContraEntryMaster.project_code == project_code,
                ContraEntryMaster.workflow_status == "Approved",
                ContraEntryLine.account_id.in_(account_ids),
            )
        )
        for line, master in contra_q.all():
            all_entries.append(entry(master.entry_date, "Contra", master.voucher_no, master.remarks or "Contra entry",
                                     line.account_id, line.debit_amount, line.credit_amount))

        # Approved dockets: spent from the account named on the docket
        for v in PettyCashDocketVoucher.query.filter(
                PettyCashDocketVoucher.project_code == project_code,
                PettyCashDocketVoucher.workflow_status == "Approved",
                PettyCashDocketVoucher.bank_cash_id.in_(account_ids)).all():
            all_entries.append(entry(v.voucher_date, "Docket", v.voucher_no, v.expenses_by, v.bank_cash_id,
                                     0, v.total_amount))

        # Everything else that moved the account in the accounts (bill payments,
        # receipts, vouchers, opening balance …)
        skip = _docket_settlements(project_code)
        for line, post in (db.session.query(AccountingLedgerLine, AccountingLedger)
                           .join(AccountingLedger, AccountingLedger.id == AccountingLedgerLine.posting_id)
                           .filter(AccountingLedger.project_code == project_code,
                                   AccountingLedger.is_reversal.is_(False), AccountingLedger.is_reversed.is_(False),
                                   AccountingLedger.source_type != "contra_entry",
                                   AccountingLedgerLine.account_type == "BankCash",
                                   AccountingLedgerLine.bank_cash_id.in_(account_ids)).all()):
            if post.source_type == "bill_payment" and (post.source_id, line.bank_cash_id) in skip:
                continue
            money_in = line.amount if line.dr_cr == "Dr" else 0
            all_entries.append(entry(
                post.posting_date, SOURCE_TYPE_LABELS.get(post.source_type, post.source_type), post.voucher_no,
                line.narration or post.remarks or "", line.bank_cash_id, money_in, line.amount - money_in))

        # ── Sort, opening balance, running balance ────────────────────
        start_day, end_day = parse_date(from_date, "fromDate"), parse_date(to_date, "toDate")
        if end_day:
            all_entries = [e for e in all_entries if e["date"] <= end_day]
        opening = 0.0
        if start_day:
            opening = sum(e["credit"] - e["debit"] for e in all_entries if e["date"] < start_day)
            all_entries = [e for e in all_entries if e["date"] >= start_day]
        all_entries.sort(key=lambda x: x["date"])

        total_credit = sum(e["credit"] for e in all_entries)
        total_debit  = sum(e["debit"]  for e in all_entries)
        if round(opening, 2):
            all_entries.insert(0, entry(start_day, "Opening Balance", "", "Balance brought forward", None, 0, 0))
        balance = opening
        for e in all_entries:
            balance += e["credit"] - e["debit"]
            e["balance"] = round(balance, 2)
            e["date"]    = _fmt(e["date"])

        # ── Pending dockets (not affecting balance) ───────────────────
        _PENDING_EXCLUDE = ("Approved", "Rejected", "Cancelled")
        pending_vouchers = PettyCashDocketVoucher.query.filter(
            PettyCashDocketVoucher.project_code == project_code,
            PettyCashDocketVoucher.bank_cash_id.in_(account_ids),
            PettyCashDocketVoucher.workflow_status.notin_(_PENDING_EXCLUDE),
        ).order_by(PettyCashDocketVoucher.voucher_date.asc()).all()

        pending_entries = []
        for v in pending_vouchers:
            bc = bc_map.get(v.bank_cash_id)
            pending_entries.append({
                "date":           _fmt(v.voucher_date),
                "type":           "Docket",
                "referenceNo":    v.voucher_no,
                "description":    v.expenses_by,
                "bankCode":       bc.bank_code if bc else None,
                "accountType":    bc.type if bc else None,
                "debit":          float(v.total_amount or 0),
                "credit":         0.0,
                "workflowStatus": v.workflow_status,
            })

        pending_debit = sum(e["debit"] for e in pending_entries)

        summary = {
            "totalCredit":  round(total_credit, 2),
            "totalDebit":   round(total_debit, 2),
            "openingBalance": round(opening, 2),
            "balance":      round(opening + total_credit - total_debit, 2),
            "pendingDebit": round(pending_debit, 2),
        }

        # ── Pagination ────────────────────────────────────────────────
        total        = len(all_entries)
        start        = (page - 1) * page_size
        page_entries = all_entries[start: start + page_size]
        set_pagination(total, page, limit)  # standard top-level "pagination"

        return res("Petty cash account ledger fetched", {
            "account":        account_info,
            "entries":        page_entries,
            "pendingEntries": pending_entries,
            "summary":        summary,
            "pagination": {
                "page":       page,
                "pageSize":   page_size,
                "total":      total,
                "totalPages": math.ceil(total / page_size) if page_size else 1,
            },
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)
