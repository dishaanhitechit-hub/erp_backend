"""
Bank payouts: send an APPROVED Bill Payment to the vendor through ICICI's Corporate API.

Decided with the user (Dec 2026):
  * Posting stays at approval (Dr Vendor / Cr Bank, as before). A payout never posts.
  * "Release to bank" is a separate step with its own permission (bank_payout.EDIT in the
    project); the person who created the payment cannot release it.
  * A failed payout changes nothing in accounts: the payment stays Approved and can be
    released again (new attempt, new reference).
  * Money that comes BACK (RTGS/NEFT return, or a credit in the statement with our
    reference) cancels the Bill Payment with a reversal entry; it is never deleted.

Safety rules:
  * The payout row is committed BEFORE the bank is called, so a crash can never leave a
    payment that the ERP does not know about.
  * A payment is never re-sent automatically. A timeout / unclear answer is UNKNOWN and
    the poller asks the bank about the SAME reference. Only when ICICI says it has no
    record of it (NOT_FOUND, after 30 min) may a user resend it with the same reference.
"""
import logging
import os
import re
import time
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import selectinload

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.bankCash import BankCash
from app.models.bankPayout import ACTIVE_STATUSES, FINAL_STATUSES, OPEN_STATUSES, BankApiLog, BankPayout
from app.models.billPaymentReceipt import BillPaymentReceiptMaster
from app.models.user import User
from app.models.vendor import Vendor
from app.modules.finance.bank_api import icici_crypto
from app.modules.finance.bank_api.icici_cib_client import (
    ICICI_FT_IFSC, TXN_TYPES, CibConfigError, IciciCibClient, Outcome, make_unique_id, mask_payload,
)
from app.utils.date_utils import created_ts

log = logging.getLogger(__name__)

PAGE = "bank_payout"
IMPS_MAX = Decimal("500000")
_ICICI_BRANCH_RE = re.compile(r"^ICIC0\d{6}$")      # sub-member banks (ICIC00ABCDE) must go by NEFT
_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_ACCOUNT_RE = re.compile(r"^[A-Za-z0-9]{4,34}$")

TXN_LABELS = {**TXN_TYPES, "UPI": "UPI"}
STATUS_LABELS = {
    "SENDING": "Sending to bank", "PENDING": "Pending at bank", "AWAITING_BANK_APPROVAL": "Waiting for approval in ICICI CIB",
    "UNKNOWN": "Unknown — checking with bank", "NOT_FOUND": "Not found at bank — may be resent",
    "SENT": "Debited — waiting for credit confirmation", "CREDITED": "Paid", "FAILED": "Failed",
    "RETURNED": "Returned by beneficiary bank", "UNCERTAIN": "Bank cannot confirm — check by hand",
}


class PayoutError(Exception):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


# ── settings (read at call time) ────────────────────────────────────────────────

def _env(name, default=""):
    return (os.getenv(name) or default).strip()


def hold_hours():
    try:
        return max(0, int(_env("ICICI_CIB_BANK_CHANGE_HOLD_HOURS", "24")))
    except ValueError:
        return 24


def daily_limit():
    raw = _env("ICICI_CIB_DAILY_LIMIT_PER_USER")
    try:
        return Decimal(raw) if raw else None
    except Exception:
        return None


def uid_prefix():
    p = _env("ICICI_CIB_UID_PREFIX", "BP").upper()
    return p if re.match(r"^[A-Z0-9]{1,6}$", p) else "BP"


# ── client (tests replace _make_client) ─────────────────────────────────────────

_client = None


def _make_client():
    return IciciCibClient.from_env()


def get_client():
    global _client
    if _client is None:
        try:
            _client = _make_client()
        except CibConfigError as e:
            raise PayoutError(f"Bank API is not set up: {e}", 503)
        except (OSError, icici_crypto.CibCryptoError) as e:
            raise PayoutError(f"Bank API keys could not be read: {e}", 503)
    return _client


def reset_client():
    global _client
    _client = None


# ── helpers ─────────────────────────────────────────────────────────────────────

def _now():
    return datetime.utcnow()


def _mask(v):
    s = str(v or "")
    return ("X" * max(len(s) - 4, 0) + s[-4:]) if s else ""


def _username(uid):
    u = User.query.get(uid) if uid else None
    return u.username if u else None


def _is_super_admin(user_id):
    u = User.query.get(user_id) if user_id else None
    return bool(u and u.global_role and u.global_role.name == "super_admin")


def has_page_permission(user_id, project_code, action="EDIT"):
    if _is_super_admin(user_id):
        return True
    from app.models.project import Project
    from app.modules.setting.permission_service import get_user_permissions
    prj = Project.query.filter_by(project_code=project_code).first() if project_code else None
    if not prj:
        return False
    perms = get_user_permissions(prj.id, user_id) or {}
    return bool(perms.get(f"{PAGE}.EDIT") or (action == "VIEW" and perms.get(f"{PAGE}.VIEW")))


def suggest_txn_type(ifsc, amount):
    """FT inside ICICI, IMPS up to ₹5 lakh (instant), RTGS above. NEFT only when chosen."""
    ifsc = (ifsc or "").strip().upper()
    if _ICICI_BRANCH_RE.match(ifsc):
        return "TPA"
    return "IFS" if Decimal(str(amount or 0)) <= IMPS_MAX else "RTG"


def active_payout(bill_payment_id):
    return (BankPayout.query.filter(BankPayout.bill_payment_id == bill_payment_id,
                                    BankPayout.status.in_(ACTIVE_STATUSES))
            .order_by(BankPayout.id.desc()).first())


def latest_payout(bill_payment_id):
    return BankPayout.query.filter_by(bill_payment_id=bill_payment_id).order_by(BankPayout.id.desc()).first()


def _log_call(result, api, payout=None, bank_cash_id=None, request=None, user_id=None, started=None,
              response_summary=None):
    try:
        env = get_client().cfg.env
    except PayoutError:
        env = "?"
    db.session.add(BankApiLog(
        payout_id=payout.id if payout else None, bank_cash_id=bank_cash_id, api=api, environment=env,
        outcome=result.outcome.value if result else None, http_status=result.http_status if result else None,
        duration_ms=int((time.monotonic() - started) * 1000) if started else None,
        error=(result.error or None)[:500] if result and result.error else None,
        request_data=mask_payload(request) if request else None,
        response_data=response_summary if response_summary is not None else (mask_payload(result.data) if result else None),
        user_id=user_id,
    ))


# ── payload ─────────────────────────────────────────────────────────────────────

def payout_payload(p):
    bp = p.bill_payment
    return {
        "id": p.id, "uuid": p.payout_uuid, "billPaymentId": p.bill_payment_id,
        "billPaymentUuid": bp.receipt_uuid if bp else None, "receiptNo": bp.receipt_no if bp else None,
        "paymentType": (bp.payment_type if bp else None) or "bill",
        "projectCode": p.project_code, "environment": p.environment, "bank": p.bank,
        "attemptNo": p.attempt_no, "uniqueId": p.unique_id,
        "txnType": p.txn_type, "txnTypeLabel": TXN_LABELS.get(p.txn_type, p.txn_type),
        "amount": float(p.amount or 0),
        "debitBankAcId": p.debit_bank_ac_id,
        "debitBankCode": p.debit_account.bank_code if p.debit_account else None,
        "vendorId": p.vendor_id, "vendorName": p.vendor.ledger_name if p.vendor else None,
        "payeeName": p.payee_name, "payeeAccount": _mask(p.payee_account), "payeeIfsc": p.payee_ifsc,
        "workflowReqd": bool(p.workflow_reqd),
        "status": p.status, "statusLabel": STATUS_LABELS.get(p.status, p.status),
        "bankStatus": p.bank_status, "utr": p.utr, "reqId": p.req_id, "errorCode": p.error_code,
        "message": p.message, "neftStatus": p.neft_status, "creditDate": p.credit_date,
        "needsAttention": bool(p.needs_attention), "attentionNote": p.attention_note,
        "canResend": p.status == "NOT_FOUND",
        "releasedBy": p.released_by, "releasedByName": _username(p.released_by),
        "releasedAt": created_ts(p.released_at), "lastCheckedAt": created_ts(p.last_checked_at),
        "nextCheckAt": created_ts(p.next_check_at), "completedAt": created_ts(p.completed_at),
        "checkCount": p.check_count, "createdTs": created_ts(p.created_at),
    }


# ── release checks ──────────────────────────────────────────────────────────────

def _released_today(user_id):
    start = _now().replace(hour=0, minute=0, second=0, microsecond=0)
    total = (db.session.query(func.coalesce(func.sum(BankPayout.amount), 0))
             .filter(BankPayout.released_by == user_id, BankPayout.released_at >= start,
                     BankPayout.status.notin_(("FAILED",))).scalar())
    return Decimal(str(total or 0))


def _problems(r, user_id, txn_type=None):
    """(problems[], facts{}) for releasing Bill Payment r now. 403-type problems carry 'perm'."""
    from app.modules.finance.bank_statement.service import current_line_id

    problems, facts = [], {}
    amount = Decimal(str(r.total_invoice_amount or 0)).quantize(Decimal("0.01"))
    facts["amount"] = amount

    if (r.workflow_status or "") != "Approved":
        problems.append(("Only an approved Bill Payment can be released to the bank", 400))
    if (r.payment_mode or "").strip().lower() != "bank":
        problems.append(("Payment mode must be Bank to pay through the bank API", 400))

    acc = BankCash.query.get(r.bank_ac_id) if r.bank_ac_id else None
    facts["account"] = acc
    if not acc:
        problems.append(("No bank account selected on this payment", 400))
    else:
        if (acc.type or "").upper() != "BANK" or not acc.cib_enabled:
            problems.append((f"Bank account {acc.bank_code} is not enabled for ICICI API payments "
                             f"(Master › Bank/Cash)", 400))
        if not str(acc.bank_account_number or "").strip().isdigit():
            problems.append((f"Bank account {acc.bank_code} has no valid account number", 400))

    existing = active_payout(r.id)
    if existing:
        problems.append((f"Already released to the bank: {existing.unique_id} "
                         f"({STATUS_LABELS.get(existing.status, existing.status)})", 409))
    if current_line_id(r) is not None:
        problems.append(("This payment is already mapped to a bank statement line, so it was paid outside the ERP", 409))
    if (r.utr_voucher_no or "").strip():
        problems.append((f"This payment already has UTR / voucher no '{r.utr_voucher_no}', "
                         f"so it looks paid outside the ERP", 409))
    if amount <= 0:
        problems.append(("Payment amount must be more than 0", 400))

    vendor = Vendor.query.get(r.vendor_id) if r.vendor_id else None
    facts["vendor"] = vendor
    if not vendor:
        problems.append(("This payment has no vendor to pay", 400))
    else:
        acct = (vendor.bank_account_number or "").replace(" ", "")
        ifsc = (vendor.ifsc_code or "").strip().upper()
        if not _ACCOUNT_RE.match(acct):
            problems.append((f"Vendor {vendor.ledger_name} has no valid bank account number", 400))
        if not _IFSC_RE.match(ifsc):
            problems.append((f"Vendor {vendor.ledger_name} has no valid IFSC code", 400))
        facts["payee_account"], facts["payee_ifsc"] = acct, ifsc
        changed = vendor.bank_details_changed_at
        hours = hold_hours()
        if changed and hours and changed > _now() - timedelta(hours=hours):
            until = changed + timedelta(hours=hours)
            problems.append((f"Vendor bank details were changed recently; bank payouts to this vendor are held "
                             f"until {until:%d-%m-%Y %H:%M} UTC", 409))

    chosen = (txn_type or "").strip().upper() or suggest_txn_type(facts.get("payee_ifsc"), amount)
    facts["txn_type"] = chosen
    if chosen not in TXN_TYPES:
        problems.append((f"Payment mode must be one of {', '.join(TXN_TYPES)} (UPI is not enabled yet)", 400))
    elif chosen == "TPA" and not str(facts.get("payee_ifsc") or "").startswith("ICIC"):
        problems.append(("FT (within ICICI) is only for vendors with an ICICI account", 400))
    elif chosen == "IFS" and amount > IMPS_MAX:
        problems.append(("IMPS is limited to ₹5,00,000 per payment — use RTGS or NEFT", 400))

    if user_id == r.created_by:
        problems.append(("The person who created this payment cannot release it to the bank", 403))
    if not has_page_permission(user_id, r.project_code, "EDIT"):
        problems.append((f"You need Bank Payouts edit permission in project {r.project_code}", 403))
    limit = daily_limit()
    if limit is not None and _released_today(user_id) + amount > limit:
        problems.append((f"This would take your bank releases today over your limit of ₹{limit:,.2f}", 403))
    return problems, facts


def release_check(receipt_id, user_id, txn_type=None):
    r = BillPaymentReceiptMaster.query.get(receipt_id)
    if not r:
        raise PayoutError("Bill payment not found", 404)
    problems, f = _problems(r, user_id, txn_type)
    acc, vendor = f.get("account"), f.get("vendor")
    try:
        env = get_client().cfg.env
        configured = True
    except PayoutError as e:
        env, configured = None, False
        problems.append((str(e), 503))
    return {
        "canRelease": not problems, "problems": [m for m, _ in problems],
        "billPaymentId": r.id, "receiptNo": r.receipt_no, "projectCode": r.project_code,
        "workflowStatus": r.workflow_status, "paymentMode": r.payment_mode,
        "amount": float(f["amount"]), "suggestedTxnType": suggest_txn_type(f.get("payee_ifsc"), f["amount"]),
        "txnType": f.get("txn_type"), "txnTypes": [{"value": k, "label": v} for k, v in TXN_TYPES.items()],
        "debitBankCode": acc.bank_code if acc else None, "debitAccount": _mask(acc.bank_account_number) if acc else None,
        "workflowReqd": bool(acc.cib_workflow_reqd) if acc else True,
        "payeeName": vendor.ledger_name if vendor else None, "payeeAccount": _mask(f.get("payee_account")),
        "payeeIfsc": f.get("payee_ifsc"), "environment": env, "configured": configured,
        "payouts": [payout_payload(p) for p in
                    BankPayout.query.filter_by(bill_payment_id=r.id).order_by(BankPayout.id.desc()).all()],
    }


# ── status handling ─────────────────────────────────────────────────────────────

def _set_status(p, status, result=None, next_in=None, note=None, attention=None):
    now = _now()
    p.status = status
    if result is not None:
        if result.status:
            p.bank_status = result.status[:120]
        if result.message or result.error:
            p.message = (result.message or result.error)[:500]
        if result.error_code:
            p.error_code = result.error_code[:40]
        if result.utr:
            p.utr = result.utr[:40]
        if result.req_id:
            p.req_id = result.req_id[:40]
    if note:
        p.attention_note = note[:500]
    if attention is not None:
        p.needs_attention = attention
    if status in FINAL_STATUSES:
        p.completed_at = p.completed_at or now
        p.next_check_at = None
    elif status in OPEN_STATUSES:
        p.next_check_at = now + (next_in or timedelta(minutes=10))
    else:
        p.next_check_at = None
    bp = p.bill_payment or BillPaymentReceiptMaster.query.get(p.bill_payment_id)
    if bp is not None:
        bp.payout_status = status
        if p.utr and status in ("SENT", "CREDITED") and not (bp.utr_voucher_no or "").strip():
            bp.utr_voucher_no = p.utr          # UTR flows back to the Bill Payment automatically


def _on_debit_success(p, result):
    """Bank confirmed the debit (STATUS SUCCESS)."""
    if p.txn_type in ("TPA", "IFS"):
        _set_status(p, "CREDITED", result, attention=False)
    elif p.txn_type == "RGS":
        _set_status(p, "SENT", result, next_in=timedelta(hours=2))      # NEFT credit is known later
    else:                                                               # RTGS: look again after 1 h for reversal
        if p.status == "SENT" and p.released_at <= _now() - timedelta(hours=1):
            _set_status(p, "CREDITED", result, attention=False)
        else:
            _set_status(p, "SENT", result, next_in=timedelta(hours=1))


def _apply_outcome(p, result, from_inquiry):
    o = result.outcome
    age = _now() - (p.released_at or _now())
    if o == Outcome.SUCCESS:
        _on_debit_success(p, result)
    elif o == Outcome.PENDING:
        _set_status(p, "PENDING", result, next_in=timedelta(minutes=15))
    elif o == Outcome.PENDING_APPROVAL:
        stuck = age > timedelta(days=2)
        _set_status(p, "AWAITING_BANK_APPROVAL", result, next_in=timedelta(minutes=30),
                    note="Waiting more than 2 days for approval in ICICI CIB" if stuck else None,
                    attention=True if stuck else None)
    elif o == Outcome.FAILED:
        _set_status(p, "FAILED", result, attention=False)
    elif o == Outcome.REVERSED:
        return "RETURNED"
    elif o == Outcome.UNCERTAIN:
        _set_status(p, "UNCERTAIN", result, attention=True,
                    note="ICICI cannot tell whether this payment went through. Do NOT resend; "
                         "check the bank statement or ask the bank.")
    elif o == Outcome.NOT_FOUND and from_inquiry and age >= timedelta(minutes=30):
        _set_status(p, "NOT_FOUND", result, attention=True,
                    note="ICICI has no record of this payment after 30 minutes. It may be resent "
                         "with the same reference.")
    else:                                                               # UNKNOWN / early NOT_FOUND
        stuck = age > timedelta(hours=6)
        _set_status(p, "UNKNOWN", result, next_in=timedelta(minutes=10 if age < timedelta(hours=1) else 30),
                    note="No clear answer from the bank for over 6 hours" if stuck else None,
                    attention=True if stuck else None)
    return p.status


def _apply_neft(p, result):
    o = result.outcome
    p.neft_status = (result.status or result.message or "")[:120] or p.neft_status
    if result.data.get("CREDITDATE"):
        p.credit_date = str(result.data.get("CREDITDATE"))[:40]
    if o == Outcome.SUCCESS:
        _set_status(p, "CREDITED", None, attention=False)
    elif o == Outcome.REVERSED:
        return "RETURNED"
    else:
        stuck = _now() - p.released_at > timedelta(days=1)
        _set_status(p, "SENT", None, next_in=timedelta(hours=1),
                    note="NEFT credit not confirmed after a day" if stuck else None,
                    attention=True if stuck else None)
    return p.status


def _mark_returned(p, reason):
    """Money came back: payout RETURNED, then cancel the Bill Payment with a reversal (separate commit)."""
    from app.modules.finance.accounting.reversal_service import cancel_document

    _set_status(p, "RETURNED", None, attention=True, note=f"Returned by the bank: {reason}"[:500])
    db.session.commit()
    payload, code = cancel_document(
        "bill_payment", p.bill_payment_id, p.released_by,
        f"Automatic: bank returned the payment {p.unique_id} (UTR {p.utr or '-'}). {reason}"[:900],
        check_permission=False)
    p = BankPayout.query.get(p.id)
    if code == 200:
        p.needs_attention = False
        p.attention_note = (f"Returned by the bank ({reason}). Bill Payment cancelled with reversal "
                            f"{payload.get('reversalVoucherNo')}.")[:500]
    else:
        p.attention_note = (f"Returned by the bank ({reason}), but the Bill Payment could not be cancelled "
                            f"automatically: {payload.get('message')}. Cancel it by hand.")[:500]
    db.session.commit()
    return p


# ── actions ─────────────────────────────────────────────────────────────────────

def _send(p, payload, user_id):
    """Call the bank for an already-committed payout row and record what it said. Commits."""
    client = get_client()
    started = time.monotonic()
    try:
        result = client.pay(payload)
    except icici_crypto.CibCryptoError as e:       # raised while encrypting: nothing left the server
        _set_status(p, "FAILED", None, note=f"Not sent — encryption problem: {e}", attention=True)
        db.session.commit()
        return p
    _log_call(result, "transaction", payout=p, request=payload, user_id=user_id, started=started)
    if _apply_outcome(p, result, from_inquiry=False) == "RETURNED":
        return _mark_returned(p, result.message or result.status or "reversed")
    db.session.commit()
    return p


def _build_payload(p):
    client = get_client()
    acc = BankCash.query.get(p.debit_bank_ac_id)
    return client.build_payment(
        unique_id=p.unique_id, debit_account=str(acc.bank_account_number).strip(),
        credit_account=p.payee_account, ifsc=p.payee_ifsc, amount=p.amount, txn_type=p.txn_type,
        payee_name=p.payee_name, remarks=p.remarks or "", workflow_required=bool(p.workflow_reqd))


def release(receipt_id, user_id, data=None):
    """Release an approved Bill Payment to the bank. Returns the payout payload."""
    data = data or {}
    client = get_client()                                   # 503 before anything is written
    db.session.query(BillPaymentReceiptMaster.id).filter(
        BillPaymentReceiptMaster.id == receipt_id).with_for_update().first()
    r = BillPaymentReceiptMaster.query.populate_existing().get(receipt_id)
    if not r:
        db.session.rollback()
        raise PayoutError("Bill payment not found", 404)
    problems, f = _problems(r, user_id, data.get("txnType"))
    if problems:
        db.session.rollback()
        msg, code = sorted(problems, key=lambda x: -x[1] if x[1] == 403 else 0)[0]
        raise PayoutError(msg, code)

    vendor, acc = f["vendor"], f["account"]
    attempt = (db.session.query(func.max(BankPayout.attempt_no))
               .filter(BankPayout.bill_payment_id == r.id).scalar() or 0) + 1
    p = BankPayout(
        bill_payment_id=r.id, attempt_no=attempt, project_code=r.project_code, environment=client.cfg.env,
        debit_bank_ac_id=acc.id, txn_type=f["txn_type"], amount=f["amount"], vendor_id=vendor.id,
        payee_name=(vendor.ledger_name or "")[:80], payee_account=f["payee_account"], payee_ifsc=f["payee_ifsc"],
        payee_upi_id=vendor.upi_id, remarks=f"{r.receipt_no} {r.vendor_bill_no or ''}".strip()[:255],
        workflow_reqd=bool(acc.cib_workflow_reqd), status="SENDING", released_by=user_id, released_at=_now(),
        next_check_at=_now() + timedelta(minutes=5),
    )
    db.session.add(p)
    try:
        db.session.flush()
        p.unique_id = make_unique_id(p.id, uid_prefix())
        payload = _build_payload(p)                        # validation errors stop here, before commit
        r.payout_status = "SENDING"
        db.session.commit()                                # the row exists BEFORE money can move
    except IntegrityError:
        db.session.rollback()
        raise PayoutError("This payment was just released by someone else", 409)
    except ValueError as e:
        db.session.rollback()
        raise PayoutError(f"Cannot send this payment: {e}", 400)

    p = _send(p, payload, user_id)
    return payout_payload(p)


def resend(payout_id, user_id):
    """Resend a NOT_FOUND payout with the SAME reference (ICICI's rule for 'transaction not found')."""
    get_client()
    db.session.query(BankPayout.id).filter(BankPayout.id == payout_id).with_for_update().first()
    p = BankPayout.query.populate_existing().get(payout_id)
    if not p:
        db.session.rollback()
        raise PayoutError("Payout not found", 404)
    if p.status != "NOT_FOUND":
        db.session.rollback()
        raise PayoutError("Only a payout the bank has no record of can be resent", 409)
    if not has_page_permission(user_id, p.project_code, "EDIT"):
        db.session.rollback()
        raise PayoutError(f"You need Bank Payouts edit permission in project {p.project_code}", 403)
    bp = p.bill_payment
    if (bp.workflow_status or "") != "Approved":
        db.session.rollback()
        raise PayoutError("The Bill Payment is no longer approved", 409)
    payload = _build_payload(p)
    _set_status(p, "SENDING", None, next_in=timedelta(minutes=5), attention=False,
                note=f"Resent by {_username(user_id) or user_id} at {_now():%d-%m-%Y %H:%M} UTC")
    db.session.commit()
    return payout_payload(_send(p, payload, user_id))


def check_status(payout_id, user_id=None):
    """Ask the bank about one payout now and apply the answer. Commits. Returns the payload."""
    client = get_client()
    db.session.query(BankPayout.id).filter(BankPayout.id == payout_id).with_for_update().first()
    p = BankPayout.query.populate_existing().get(payout_id)
    if not p:
        db.session.rollback()
        raise PayoutError("Payout not found", 404)
    if p.status in ("FAILED", "RETURNED") or not p.unique_id:
        db.session.rollback()
        return payout_payload(p)

    p.last_checked_at = _now()
    p.check_count = (p.check_count or 0) + 1
    started = time.monotonic()
    if p.status in ("SENT", "CREDITED") and p.txn_type == "RGS" and p.utr:
        result = client.neft_status(p.utr)
        _log_call(result, "neft_status", payout=p, request={"UTRNUMBER": p.utr}, user_id=user_id, started=started)
        outcome = _apply_neft(p, result) if not result.error else _set_status(
            p, p.status, None, next_in=timedelta(minutes=30)) or p.status
    else:
        result = client.transaction_status(p.unique_id)
        _log_call(result, "inquiry", payout=p, request={"UNIQUEID": p.unique_id}, user_id=user_id, started=started)
        if p.status == "CREDITED" and result.outcome == Outcome.SUCCESS:
            outcome = "CREDITED"                       # manual re-check of a finished payment
            if result.utr and not p.utr:
                p.utr = result.utr
        else:
            outcome = _apply_outcome(p, result, from_inquiry=True)
    if outcome == "RETURNED":
        p = _mark_returned(p, result.message or result.status or "reversed")
    else:
        db.session.commit()
    return payout_payload(p)


def poll_open_payouts(limit=50):
    """Scheduler: ask the bank about every open payout that is due. Returns how many were checked."""
    due = [pid for (pid,) in db.session.query(BankPayout.id)
           .filter(BankPayout.status.in_(OPEN_STATUSES), BankPayout.next_check_at <= _now())
           .order_by(BankPayout.next_check_at).limit(limit)]
    done = 0
    for pid in due:
        try:
            check_status(pid)
            done += 1
        except PayoutError as e:
            db.session.rollback()
            log.warning("Bank payout %s check skipped: %s", pid, e)
            if e.status == 503:
                break
        except Exception:
            db.session.rollback()
            log.exception("Bank payout %s check failed", pid)
    return done


# ── lists ───────────────────────────────────────────────────────────────────────

def list_payouts(args):
    q = BankPayout.query
    if args.get("status"):
        q = q.filter(BankPayout.status.in_([s.strip().upper() for s in str(args["status"]).split(",") if s.strip()]))
    if args.get("projectCode"):
        q = q.filter(BankPayout.project_code == args["projectCode"])
    if args.get("billPaymentId"):
        q = q.filter(BankPayout.bill_payment_id == int(args["billPaymentId"]))
    if str(args.get("needsAttention") or "").lower() in ("1", "true", "yes"):
        q = q.filter(BankPayout.needs_attention.is_(True))
    # releaser: _username() then finds the user already loaded
    q = q.options(selectinload(BankPayout.bill_payment), selectinload(BankPayout.debit_account),
                  selectinload(BankPayout.vendor), selectinload(BankPayout.releaser))
    return [payout_payload(p) for p in paginate_query(q.order_by(BankPayout.id.desc()))[0]]


def get_payout(payout_id):
    p = BankPayout.query.get(payout_id)
    if not p:
        raise PayoutError("Payout not found", 404)
    out = payout_payload(p)
    out["calls"] = [{
        "id": c.id, "api": c.api, "outcome": c.outcome, "httpStatus": c.http_status, "durationMs": c.duration_ms,
        "error": c.error, "response": c.response_data, "userName": _username(c.user_id),
        "createdTs": created_ts(c.created_at),
    } for c in BankApiLog.query.filter_by(payout_id=p.id).order_by(BankApiLog.id).all()]
    return out


def blocker_for(record):
    """For reback / cancel of a Bill Payment: a live payout means the money may already be gone."""
    p = active_payout(record.id)
    return [f"Bank payout {p.unique_id} ({STATUS_LABELS.get(p.status, p.status)})"] if p else []
