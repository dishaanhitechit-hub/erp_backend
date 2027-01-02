"""
Runs the rules and keeps the alerts.

    tick()   every few minutes from the scheduler: does nothing while the finance tables are unchanged
    run()    the rules, now

An alert is one row for one risk. What happens to it:
  * found again            the row is updated (amount, references), not repeated
  * acknowledged           stays listed but leaves the banner; much worse later -> open again
  * no longer found        resolved by the system. An alert about an event (a payment, an order) is kept
                           when it only got old: it closes when somebody closes it, or its document is gone
  * resolved by a person   stays closed unless it gets much worse
Alerts never depend on the AI, and nothing here changes a document.
"""
import hashlib
import json
import logging
from datetime import datetime, timedelta

from sqlalchemy import func, select

from app.extensions import db
from app.models.accounting import AccountingLedger
from app.models.advanceAdjustment import AdvanceAdjustmentMaster
from app.models.bankStatement import BankTransaction
from app.models.billPaymentReceipt import BillPaymentReceiptMaster
from app.models.cc_code import CCCode
from app.models.creditNote import CreditNoteMaster
from app.models.debitNote import DebitNoteMaster
from app.models.finAdvisor import FinAlert, FinInsight
from app.models.fundHead import FundHeadTransfer
from app.models.journalEntry import JournalEntryMaster
from app.models.orderMaster import OrderMaster
from app.models.purchaseBill import PurchaseBillMaster
from app.models.saleBill import SaleBillMaster
from app.models.saleReceiptBilling import SaleReceiptBillingMaster
from app.models.stockLedger import StockBatch
from app.modules.ai import usage
from app.modules.finance.advisor import rules, settings
from app.modules.finance.invoices.journal_link import DEAD
from app.utils import runtime_store
from app.utils.date_utils import today_ist

log = logging.getLogger(__name__)

RANK = {"medium": 1, "high": 2, "critical": 3}
WORSE = 1.25          # this much more money than when it was closed opens an alert again
MAX_PER_RULE = 100    # a wrong limit must not fill the screen; the largest stay
LOCK, LOCK_SECONDS = "job:finance_advisor", 15 * 60
SYSTEM = "System"
# an event alert lives as long as one of these documents
DOCUMENTS = {"ORDER": OrderMaster, "BILL_PAYMENT": BillPaymentReceiptMaster, "PURCHASE_BILL": PurchaseBillMaster, "SALE_BILL": SaleBillMaster}
_WATCHED = (OrderMaster, PurchaseBillMaster, SaleBillMaster, BillPaymentReceiptMaster, SaleReceiptBillingMaster, DebitNoteMaster, CreditNoteMaster,
            JournalEntryMaster, AdvanceAdjustmentMaster, FundHeadTransfer, CCCode, StockBatch, BankTransaction)


def data_fingerprint(today, limits):
    """Changes when a finance table, a limit or the day changes. One small query per table."""
    parts = [today.isoformat(), json.dumps(limits, sort_keys=True)]
    for M in _WATCHED:
        stamp = getattr(M, "updated_at", None) or M.created_at
        parts.append(f"{M.__tablename__}:{db.session.execute(select(func.count(), func.max(M.id), func.max(stamp)).select_from(M)).one()}")
    A = AccountingLedger
    parts.append(str(db.session.execute(select(func.count(), func.max(A.id), func.count().filter(A.is_reversed.is_(True))).select_from(A)).one()))
    parts.append(f"ai:{usage.budget_state()['level']}")      # only the step fine / warning / used up, not every call
    return hashlib.sha256("|".join(map(str, parts)).encode()).hexdigest()


def last_scan():
    return FinInsight.query.filter_by(kind="scan").order_by(FinInsight.id.desc()).first()


def tick():
    """The scheduled job (one process at a time, see scheduler.py). Rules only, and only when something changed: no AI."""
    limits, today = settings.load(), today_ist()
    scan, now_hash = last_scan(), data_fingerprint(today, limits)
    if scan is None or scan.input_hash != now_hash or scan.payload.get("failed"):
        run(today, limits, now_hash)
    else:
        scan.checked_at = datetime.utcnow()
        db.session.commit()


def run_now():
    """From the button: False when a run is going on already."""
    if not runtime_store.claim(LOCK, LOCK_SECONDS, owner="button"):
        return False
    try:
        run()
    finally:
        runtime_store.release(LOCK)
    return True


def run(today=None, limits=None, now_hash=None):
    today, limits = today or today_ist(), limits or settings.load()
    now_hash = now_hash or data_fingerprint(today, limits)
    facts, failed, left_out = rules.Facts(today, limits), [], {}
    for name, rule in rules.RULES.items():
        try:
            found = {a["key"]: a for a in rule(facts)}
            if len(found) > MAX_PER_RULE:
                left_out[name] = len(found) - MAX_PER_RULE
                keep = sorted(found.values(), key=lambda a: (-RANK[a["severity"]], -a["amount"]))[:MAX_PER_RULE]
                found = {a["key"]: a for a in keep}
            _keep(name, found, today, complete=name not in left_out)
            db.session.commit()
        except Exception:  # one broken rule must not stop the others, and its alerts stay as they are
            db.session.rollback()
            log.exception("Financial Advisor: rule %s failed", name)
            failed.append(name)
    payload = {"failed": failed, "leftOut": left_out}
    try:
        payload.update(rules.summary(facts))
    except Exception:
        db.session.rollback()
        log.exception("Financial Advisor: summary failed")
        payload["failed"] = [*failed, "summary"]
        old = last_scan()
        payload = {**(old.payload if old else {}), **payload}
    scan = last_scan() or FinInsight(kind="scan")
    scan.input_hash, scan.payload = now_hash, payload
    scan.created_at = scan.checked_at = datetime.utcnow()
    db.session.add(scan)
    db.session.commit()
    return failed


def note(alert, action, by, text=None):
    alert.history = [*(alert.history or []), {"at": datetime.utcnow().isoformat(timespec="seconds"), "action": action, "by": by, "note": text}][-50:]


def _keep(rule, found, today, complete):
    now = datetime.utcnow()
    rows = {a.key: a for a in FinAlert.query.filter_by(rule=rule)}
    for key, new in found.items():
        row = rows.get(key)
        if row is None:
            row = FinAlert(rule=rule, status="open", first_seen=now, history=[])
            db.session.add(row)
            note(row, "found", SYSTEM)
        elif row.status != "open" and _opens_again(row, new):
            note(row, "opened again", SYSTEM, "It got worse." if row.closed_by else "It was found again.")
            row.status, row.closed_by, row.closed_at, row.closed_severity, row.closed_amount = "open", None, None, None, None
        for field, value in new.items():
            if getattr(row, field) != value:
                setattr(row, field, value)
        row.last_seen = now
    for key, row in rows.items():
        if key in found or row.status == "resolved" or not complete or _still_stands(row, today):
            continue
        row.status, row.closed_by, row.closed_at = "resolved", None, now
        note(row, "resolved", SYSTEM, "The rule no longer finds it.")


def _opens_again(row, new):
    if row.status == "resolved" and row.closed_by is None:
        return True                                            # the system closed it, and it is back
    worse = RANK[new["severity"]] > RANK.get(row.closed_severity, 3)
    return worse or float(new["amount"]) > float(row.closed_amount or 0) * WORSE + 1


def _still_stands(row, today):
    """An event alert that only got too old to be looked at again, while its document still counts."""
    if row.event_date is None or row.event_date >= today - timedelta(days=rules.RECENT - 1):
        return False
    kinds = [(r.get("docType"), r.get("docId")) for r in row.refs or []]
    checked = [(DOCUMENTS[t], i) for t, i in kinds if t in DOCUMENTS and i]
    if not checked:
        return True
    M, first = checked[0]
    doc = db.session.get(M, first)
    return doc is not None and doc.workflow_status not in DEAD and doc.workflow_status not in ("Reback", "Rebacked", "Draft")


def close(alert, status, user_id, username, text=None):
    """Acknowledge or resolve by a person."""
    alert.status, alert.closed_by, alert.closed_at = status, user_id, datetime.utcnow()
    alert.closed_severity, alert.closed_amount = alert.severity, alert.amount
    note(alert, status, username, text)
    db.session.commit()
