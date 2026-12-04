"""
Fetch an ICICI account statement through the Corporate API into Bank Statement
(bank_transaction), then match lines to bank payouts.

The rows go through the same checks as an Excel import (bank_statement.service._validate_rows),
so duplicates are skipped the same way and a fetched line behaves exactly like an imported one.

Matching (statement = the final truth; CIB can show SUCCESS for a payment that failed after debit):
  * DR line on the payout's debit account, same amount, and the line text carries the payout's
    reference (UNIQUEID) or UTR → the line gets the payout's site and the Bill Payment is mapped
    to it (reconciled). The payout is confirmed as debited.
  * CR line, same account and amount, carrying the reference / UTR of a payout that was sent
    → the money came back: the payout is RETURNED and the Bill Payment cancelled with a reversal.
"""
import logging
import re
import time
from datetime import date, datetime, timedelta
from decimal import Decimal

from app.extensions import db
from app.models.bankCash import BankCash
from app.models.bankPayout import BankPayout
from app.models.bankStatement import BankStatementBatch, BankTransaction
from app.modules.finance.bank_api import payout_service as ps
from app.modules.finance.bank_api.icici_cib_client import Outcome

log = logging.getLogger(__name__)

MAX_DAYS = 92
_TOKEN_RE = re.compile(r"[A-Za-z0-9]{8,}")
_MATCHABLE = ("PENDING", "AWAITING_BANK_APPROVAL", "UNKNOWN", "NOT_FOUND", "SENT", "CREDITED", "UNCERTAIN")


def _row_dict(i, row):
    d = row.value_date or (row.txn_datetime.date() if row.txn_datetime else None)
    amt = f"{row.amount:.2f}"
    return {
        "rowNo": i,
        "date": d.strftime("%d-%m-%Y") if d else "",
        "dr": amt if row.type == "DR" else "",
        "cr": amt if row.type == "CR" else "",
        "crDr": row.type,
        "balance": f"{row.balance:.2f}" if row.balance is not None else "",
        "desc": (row.remarks or "")[:500],
        "refNo": (row.transaction_id or "")[:100],
        "byDr": "", "toCr": "", "site": "",
    }


def _tokens(*texts):
    out = set()
    for t in texts:
        out |= {m.upper() for m in _TOKEN_RE.findall(t or "")}
    return out


def _candidates(account_id):
    return (BankPayout.query.filter(BankPayout.debit_bank_ac_id == account_id,
                                    BankPayout.status.in_(_MATCHABLE)).all())


def _find_payout(cands, tokens, amount):
    for p in cands:
        refs = {x.upper() for x in (p.unique_id, p.utr) if x}
        if refs & tokens and Decimal(str(p.amount)).quantize(Decimal("0.01")) == amount:
            return p
    return None


def _check(user_id, acc, check_permission):
    from app.modules.finance.bank_statement.service import _can_account
    if not acc:
        raise ps.PayoutError("Bank account not found", 404)
    if (acc.type or "").upper() != "BANK" or not acc.cib_enabled:
        raise ps.PayoutError(f"Bank account {acc.bank_code} is not enabled for the ICICI API", 400)
    if not str(acc.bank_account_number or "").strip().isdigit():
        raise ps.PayoutError(f"Bank account {acc.bank_code} has no valid account number", 400)
    if check_permission and not _can_account(user_id, acc.id, "EDIT"):
        raise ps.PayoutError("You do not have Bank Statement permission for this account", 403)


def fetch_statement(bank_cash_id, from_date, to_date, user_id, check_permission=True):
    """Fetch, import new lines, auto-match payouts. Returns a summary dict."""
    from app.modules.finance.bank_statement.service import (
        LinkError, _summary, _validate_rows, reserve_line,
    )

    acc = BankCash.query.get(bank_cash_id)
    _check(user_id, acc, check_permission)
    if isinstance(from_date, str):
        from_date = datetime.strptime(from_date, "%d-%m-%Y").date()
    if isinstance(to_date, str):
        to_date = datetime.strptime(to_date, "%d-%m-%Y").date()
    if from_date > to_date:
        raise ps.PayoutError("From date is after To date")
    if to_date > date.today():
        to_date = date.today()
    if (to_date - from_date).days > MAX_DAYS:
        raise ps.PayoutError(f"Fetch at most {MAX_DAYS} days at a time")

    client = ps.get_client()
    started = time.monotonic()
    result, rows = client.statement_all(str(acc.bank_account_number).strip(), from_date, to_date)
    ps._log_call(result, "statement", bank_cash_id=acc.id, user_id=user_id, started=started,
                 request={"ACCOUNTNO": acc.bank_account_number, "FROMDATE": f"{from_date:%d-%m-%Y}",
                          "TODATE": f"{to_date:%d-%m-%Y}"},
                 response_summary={"rows": len(rows), "status": result.status, "message": result.message})
    if not result.ok and not rows:
        db.session.commit()                                   # keep the audit line
        if result.outcome in (Outcome.UNKNOWN, Outcome.ERROR):
            raise ps.PayoutError(f"The bank did not answer: {result.error or result.message}", 502)
        raise ps.PayoutError(f"The bank refused the statement request: {result.message or result.status}", 400)
    partial = not result.ok

    # serialise with Excel imports of the same account (same duplicate check)
    db.session.query(BankCash.id).filter(BankCash.id == acc.id).with_for_update().first()

    cands = _candidates(acc.id)
    raw = [_row_dict(i, r) for i, r in enumerate(rows, start=1)]
    hits = {}
    for d in raw:
        amt = Decimal(d["dr"] or d["cr"] or "0")
        p = _find_payout(cands, _tokens(d["desc"], d["refNo"]), amt)
        if p:
            hits[d["rowNo"]] = p
            if d["crDr"] == "DR":
                d["site"] = p.project_code or ""

    out = _validate_rows(raw, acc)
    summ = _summary(out)
    valid = [r for r in out if r["status"] == "valid"]
    batch, matched, returned, problems = None, [], [], []
    if valid:
        batch = BankStatementBatch(
            bank_account_id=acc.id,
            file_name=f"ICICI API {from_date:%d-%m-%Y} to {to_date:%d-%m-%Y}"[:255],
            total_rows=summ["totalRows"], imported_count=summ["valid"],
            skipped_count=summ["duplicate"], failed_count=summ["error"],
            from_date=datetime.strptime(summ["fromDate"], "%Y-%m-%d").date() if summ.get("fromDate") else from_date,
            to_date=datetime.strptime(summ["toDate"], "%Y-%m-%d").date() if summ.get("toDate") else to_date,
            total_debit=Decimal(str(summ["totalDebit"])), total_credit=Decimal(str(summ["totalCredit"])),
            created_by=user_id,
        )
        db.session.add(batch)
        db.session.flush()

    for r in out:
        p = hits.get(r["rowNo"])
        if r["status"] == "valid":
            pr = r["_parsed"]
            t = BankTransaction(
                bank_account_id=acc.id, import_batch_id=batch.id, row_no=r["rowNo"],
                transaction_date=pr["date"], debit_amount=pr["dr"], credit_amount=pr["cr"], balance=pr["balance"],
                description=r["desc"] or None, transaction_type=pr["type"], site_code=pr["site"],
                reference_number=r["refNo"] or None, is_upi=pr["isUpi"], dedupe_key=pr["key"],
                reconciliation_status="Unreconciled", created_by=user_id,
            )
            db.session.add(t)
            db.session.flush()
        else:
            t = None
        if not p:
            continue
        if r["crDr"] == "DR":
            if t is not None and p.bill_payment is not None:
                try:
                    with db.session.begin_nested():
                        reserve_line(t.id, p.bill_payment, user_id)
                    matched.append(p.unique_id)
                except LinkError as e:
                    problems.append(f"{p.unique_id}: line found but not mapped — {e}")
            if p.status in ("PENDING", "AWAITING_BANK_APPROVAL", "UNKNOWN", "NOT_FOUND", "UNCERTAIN"):
                # the statement shows the debit: the bank has the payment
                ps._set_status(p, "CREDITED" if p.txn_type in ("TPA", "IFS") else "SENT", None,
                               next_in=timedelta(hours=1), attention=False,
                               note=f"Debit seen in the bank statement ({r['date']})")
        elif r["crDr"] == "CR" and p.status in ("SENT", "CREDITED", "UNCERTAIN", "UNKNOWN") and r["status"] in ("valid", "duplicate"):
            returned.append(p.id)
    db.session.commit()

    for pid in returned:
        p = BankPayout.query.get(pid)
        if p and p.status not in ("RETURNED", "FAILED"):
            try:
                ps._mark_returned(p, "credit back seen in the bank statement")
            except Exception:
                db.session.rollback()
                log.exception("Could not mark payout %s returned", pid)
                problems.append(f"Payout {pid}: credit back seen but could not be processed")

    msg = f"{summ['valid']} new line(s) imported"
    if summ["duplicate"]:
        msg += f", {summ['duplicate']} already there"
    if summ["error"]:
        msg += f", {summ['error']} with errors"
    if matched:
        msg += f", {len(matched)} payout(s) mapped"
    if returned:
        msg += f", {len(returned)} payout(s) returned"
    if partial:
        msg += " — the bank stopped part-way, fetch again to get the rest"
    return {
        "message": msg, "summary": summ, "batchId": batch.id if batch else None,
        "matchedPayouts": matched, "returnedPayouts": returned, "problems": problems, "partial": partial,
        "errors": [{"rowNo": r["rowNo"], "errors": r["errors"]} for r in out if r["status"] == "error"][:50],
    }


def balance(bank_cash_id, user_id, check_permission=True):
    acc = BankCash.query.get(bank_cash_id)
    _check(user_id, acc, check_permission)
    client = ps.get_client()
    started = time.monotonic()
    result, bal = client.balance(str(acc.bank_account_number).strip())
    ps._log_call(result, "balance", bank_cash_id=acc.id, user_id=user_id, started=started,
                 request={"ACCOUNTNO": acc.bank_account_number}, response_summary={"ok": result.ok})
    db.session.commit()
    if not result.ok:
        raise ps.PayoutError(f"The bank did not give the balance: {result.message or result.error}", 502)
    return {"bankCashId": acc.id, "bankCode": acc.bank_code, "balance": float(bal) if bal is not None else None,
            "asOf": datetime.utcnow().isoformat() + "Z"}


def auto_fetch_all(days=2):
    """Scheduler: fetch the last few days for every CIB-enabled account (no user)."""
    done = 0
    for acc in BankCash.query.filter(BankCash.cib_enabled.is_(True)).all():
        try:
            fetch_statement(acc.id, date.today() - timedelta(days=days), date.today(), None, check_permission=False)
            done += 1
        except ps.PayoutError as e:
            db.session.rollback()
            log.warning("Statement auto-fetch %s: %s", acc.bank_code, e)
            if e.status == 503:
                break
        except Exception:
            db.session.rollback()
            log.exception("Statement auto-fetch %s failed", acc.bank_code)
    return done
