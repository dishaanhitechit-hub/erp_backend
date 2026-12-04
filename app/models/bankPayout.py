"""
Bank payouts: money sent to a vendor through the bank's API (ICICI Corporate API Suite)
for an approved Bill Payment. One row per attempt; the Bill Payment itself is posted to
accounts at approval as before (the payout never posts).

Status flow (app/modules/finance/bank_api/payout_service.py):
  SENDING → PENDING / AWAITING_BANK_APPROVAL / UNKNOWN / NOT_FOUND → SENT → CREDITED
                                                        ↘ FAILED   (a new attempt may be released)
                                                        ↘ RETURNED (the Bill Payment is cancelled with a reversal)
                                                        ↘ UNCERTAIN (bank can't tell: check by hand)
"""
from datetime import datetime
import uuid as _uuid

from app.extensions import db

# statuses that still hold the Bill Payment (no second payout, no reback / cancel)
ACTIVE_STATUSES = ("SENDING", "PENDING", "AWAITING_BANK_APPROVAL", "UNKNOWN", "NOT_FOUND",
                   "SENT", "CREDITED", "UNCERTAIN")
# statuses the poller keeps asking the bank about
OPEN_STATUSES = ("SENDING", "PENDING", "AWAITING_BANK_APPROVAL", "UNKNOWN", "SENT")
FINAL_STATUSES = ("CREDITED", "FAILED", "RETURNED")


class BankPayout(db.Model):
    __tablename__ = "bank_payouts"
    __table_args__ = (
        db.UniqueConstraint("bill_payment_id", "attempt_no", name="uq_bank_payout_attempt"),
        # at most one payout per Bill Payment that is not FAILED / RETURNED
        db.Index("uq_bank_payout_active", "bill_payment_id", unique=True,
                 postgresql_where=db.text("status NOT IN ('FAILED', 'RETURNED')")),
    )

    id              = db.Column(db.Integer, primary_key=True)
    payout_uuid     = db.Column(db.String(36), unique=True, nullable=False, default=lambda: str(_uuid.uuid4()))
    bill_payment_id = db.Column(db.Integer, db.ForeignKey("bill_payment_receipt_master.id"), nullable=False, index=True)
    attempt_no      = db.Column(db.Integer, nullable=False, default=1)
    project_code    = db.Column(db.String(50), nullable=True, index=True)
    environment     = db.Column(db.String(10), nullable=False)          # SV / UAT / LIVE
    bank            = db.Column(db.String(20), nullable=False, default="ICICI")

    # our reference at the bank: alphanumeric, 15 chars (kept in the statement narration)
    unique_id       = db.Column(db.String(40), unique=True, nullable=True)

    debit_bank_ac_id = db.Column(db.Integer, db.ForeignKey("bank_cash.id"), nullable=False)
    txn_type        = db.Column(db.String(5), nullable=False)            # TPA / RGS / RTG / IFS (/ UPI later)
    amount          = db.Column(db.Numeric(14, 2), nullable=False)
    vendor_id       = db.Column(db.Integer, db.ForeignKey("vendors.id"), nullable=True)
    # payee snapshot at release time
    payee_name      = db.Column(db.String(80), nullable=False)
    payee_account   = db.Column(db.String(40), nullable=True)
    payee_ifsc      = db.Column(db.String(20), nullable=True)
    payee_upi_id    = db.Column(db.String(100), nullable=True)
    remarks         = db.Column(db.String(255), nullable=True)
    workflow_reqd   = db.Column(db.Boolean, nullable=False, default=True)

    status          = db.Column(db.String(30), nullable=False, default="SENDING", index=True)
    bank_status     = db.Column(db.String(120), nullable=True)            # last STATUS text from the bank
    req_id          = db.Column(db.String(40), nullable=True)
    utr             = db.Column(db.String(40), nullable=True, index=True)
    error_code      = db.Column(db.String(40), nullable=True)
    message         = db.Column(db.String(500), nullable=True)
    neft_status     = db.Column(db.String(120), nullable=True)
    credit_date     = db.Column(db.String(40), nullable=True)
    needs_attention = db.Column(db.Boolean, nullable=False, default=False)
    attention_note  = db.Column(db.String(500), nullable=True)

    released_by     = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False)
    released_at     = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_checked_at = db.Column(db.DateTime, nullable=True)
    next_check_at   = db.Column(db.DateTime, nullable=True, index=True)
    check_count     = db.Column(db.Integer, nullable=False, default=0)
    completed_at    = db.Column(db.DateTime, nullable=True)
    created_at      = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at      = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    bill_payment  = db.relationship("BillPaymentReceiptMaster", foreign_keys=[bill_payment_id])
    debit_account = db.relationship("BankCash", foreign_keys=[debit_bank_ac_id])
    vendor        = db.relationship("Vendor", foreign_keys=[vendor_id])
    releaser      = db.relationship("User", foreign_keys=[released_by])


class BankApiLog(db.Model):
    """Append-only audit of every call to the bank API (decrypted, account numbers masked, no keys)."""
    __tablename__ = "bank_api_log"

    id            = db.Column(db.Integer, primary_key=True)
    payout_id     = db.Column(db.Integer, db.ForeignKey("bank_payouts.id"), nullable=True, index=True)
    bank_cash_id  = db.Column(db.Integer, db.ForeignKey("bank_cash.id"), nullable=True)
    api           = db.Column(db.String(40), nullable=False)
    environment   = db.Column(db.String(10), nullable=False)
    outcome       = db.Column(db.String(30), nullable=True)
    http_status   = db.Column(db.Integer, nullable=True)
    duration_ms   = db.Column(db.Integer, nullable=True)
    error         = db.Column(db.String(500), nullable=True)
    request_data  = db.Column(db.JSON, nullable=True)
    response_data = db.Column(db.JSON, nullable=True)
    user_id       = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at    = db.Column(db.DateTime, default=datetime.utcnow, index=True)
