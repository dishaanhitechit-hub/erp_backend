from sqlalchemy import func

from app.extensions import db
from app.models.accounting import AccountingLedger, AccountingLedgerLine
from app.modules.finance.accounting.ledger_service import _parse_date as _day, get_voucher_register
from app.models.project import Project
from app.response import res


def _bank_moves(project_code, from_date, to_date):
    """
    Bank + cash movement of the company:
      ({posting id: (in, out)}, {project code: balance before from_date})
    Every voucher has equal debit and credit, so a balance over whole vouchers
    is always zero; what the project HOLDS is its bank and cash balance.
    """
    q = (db.session.query(AccountingLedger.id, AccountingLedger.project_code, AccountingLedger.posting_date,
                          AccountingLedgerLine.dr_cr, func.sum(AccountingLedgerLine.amount))
         .join(AccountingLedger, AccountingLedger.id == AccountingLedgerLine.posting_id)
         .filter(AccountingLedgerLine.account_type == "BankCash",
                 AccountingLedger.is_reversal.is_(False), AccountingLedger.is_reversed.is_(False)))
    if project_code:
        q = q.filter(AccountingLedger.project_code == project_code)
    if to_date:
        q = q.filter(AccountingLedger.posting_date <= to_date)
    moves, opening = {}, {}
    for pid, project, day, dr_cr, amount in q.group_by(AccountingLedger.id, AccountingLedger.project_code,
                                                       AccountingLedger.posting_date, AccountingLedgerLine.dr_cr):
        amount = float(amount or 0)
        if from_date and day < from_date:
            opening[project] = opening.get(project, 0.0) + (amount if dr_cr == "Dr" else -amount)
            continue
        got, paid = moves.get(pid, (0.0, 0.0))
        moves[pid] = (got + amount, paid) if dr_cr == "Dr" else (got, paid + amount)
    return moves, opening


def _entries_from_vouchers(vouchers, moves, opening=0.0, from_date=None):
    """
    Central voucher-register entries in the my-ledger format. `amount` is the
    voucher's value; debit / credit is the money it brought into / took out of
    bank and cash, and the balance runs on that.
    """
    entries = []
    opening = round(opening, 2)
    if opening:
        entries.append({"date": str(from_date), "docType": "Opening Balance", "docNo": "", "docId": None,
                        "vendorName": None, "particular": "Bank and cash balance brought forward",
                        "amount": 0.0, "debit": 0.0, "credit": 0.0})
    for v in vouchers:
        entries.append({
            "date":       v.get("date"),
            "docType":    v.get("sourceTypeLabel") or v.get("sourceType", ""),
            "docNo":      v.get("voucherNo", ""),
            "docId":      v.get("sourceId"),
            "vendorName": None,
            "particular": v.get("remarks") or v.get("voucherNo", ""),
            "amount":     v.get("totalDebit", 0.0),
            "debit":      round(moves.get(v.get("postingId"), (0.0, 0.0))[0], 2),
            "credit":     round(moves.get(v.get("postingId"), (0.0, 0.0))[1], 2),
        })

    balance = opening
    for e in entries:
        balance += e["debit"] - e["credit"]
        e["balance"]     = round(abs(balance), 2)
        e["balanceType"] = "Dr" if balance >= 0 else "Cr"

    total_debit  = round(sum(e["debit"]  for e in entries), 2)
    total_credit = round(sum(e["credit"] for e in entries), 2)
    closing      = round(opening + total_debit - total_credit, 2)
    summary = {
        "openingBalance": opening,
        "totalDebit":     total_debit,
        "totalCredit":    total_credit,
        "closingBalance": round(abs(closing), 2),
        "balanceType":    "Dr" if closing >= 0 else "Cr",
    }
    return entries, summary


def get_my_ledger(data):
    project_code = data.get("projectCode") or None
    from_date    = data.get("fromDate")
    to_date      = data.get("toDate")
    moves, opening = _bank_moves(project_code, _day(from_date), _day(to_date))

    if project_code:
        proj = Project.query.filter_by(project_code=project_code).first()

        result, status = get_voucher_register({
            "project_code": project_code,
            "from_date":    from_date,
            "to_date":      to_date,
        })
        if status != 200:
            return res("My ledger fetch failed", [], status)

        entries, summary = _entries_from_vouchers(
            result["data"]["entries"], moves, opening.get(project_code, 0.0), from_date)

        return res("My ledger fetched", {
            "mode":        "project",
            "projectCode": project_code,
            "projectName": proj.project_name if proj else None,
            "clientName":  proj.client_name  if proj else None,
            "filters":     {"fromDate": from_date, "toDate": to_date},
            "summary":     summary,
            "entries":     entries,
        }, 200)

    # All-projects mode: single query, then group by project_code in Python
    result, status = get_voucher_register({
        "from_date": from_date,
        "to_date":   to_date,
    })
    if status != 200:
        return res("My ledger fetch failed", [], status)

    # Group vouchers by project_code
    by_project = {}
    for v in result["data"]["entries"]:
        pc = v.get("projectCode") or "__none__"
        by_project.setdefault(pc, []).append(v)

    projects   = Project.query.order_by(Project.project_code).all()
    all_debit  = 0.0
    all_credit = 0.0
    all_opening = 0.0
    proj_blocks = []

    for proj in projects:
        pv = by_project.get(proj.project_code, [])
        before = opening.get(proj.project_code, 0.0)
        if not pv and not round(before, 2):
            continue
        entries, summary = _entries_from_vouchers(pv, moves, before, from_date)
        all_opening += before
        all_debit  += summary["totalDebit"]
        all_credit += summary["totalCredit"]
        proj_blocks.append({
            "projectCode": proj.project_code,
            "projectName": proj.project_name,
            "clientName":  proj.client_name,
            "summary":     summary,
            "entries":     entries,
        })

    closing = round(all_opening + all_debit - all_credit, 2)
    return res("My ledger fetched", {
        "mode":    "all",
        "filters": {"fromDate": from_date, "toDate": to_date},
        "summary": {
            "totalDebit":     round(all_debit, 2),
            "totalCredit":    round(all_credit, 2),
            "closingBalance": round(abs(closing), 2),
            "balanceType":    "Dr" if closing >= 0 else "Cr",
        },
        "projects": proj_blocks,
    }, 200)
