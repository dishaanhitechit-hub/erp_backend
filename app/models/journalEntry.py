from app.extensions import db
from datetime import datetime


class JournalEntryMaster(db.Model):

    __tablename__ = "journal_entry_master"

    id            = db.Column(db.Integer, primary_key=True)

    voucher_no    = db.Column(db.String(50), nullable=False)
    journal_uuid  = db.Column(db.String(36), unique=True, nullable=True, index=True)

    entry_date    = db.Column(db.Date, nullable=False)

    project_code  = db.Column(
        db.String(50),
        db.ForeignKey("projects.project_code"),
        nullable=False,
    )

    remarks       = db.Column(db.Text, nullable=True)
    entry_mode    = db.Column(db.String(20), nullable=False, default="new_voucher")  # new_voucher | bulk_docket | adjustment

    # The invoice this journal adjusts (TDS, retention, hold …): rules in finance/invoices/journal_link.py.
    # receipt_billing: old entries only
    ref_bill_type = db.Column(db.String(30), nullable=True)   # sale_bill | purchase_bill | receipt_billing
    ref_bill_id   = db.Column(db.Integer,    nullable=True)
    total_debit   = db.Column(db.Numeric(14, 2), default=0)
    total_credit  = db.Column(db.Numeric(14, 2), default=0)

    # Recurring (monthly). A voucher with is_recurring=True is the template:
    # every month on recurring_day the scheduler copies it as a new Draft.
    # Copies point back with recurring_source_id + recurring_period ("YYYY-MM").
    is_recurring        = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    recurring_day       = db.Column(db.Integer, nullable=True)   # 1..31 (clamped to month end)
    recurring_end_date  = db.Column(db.Date,    nullable=True)   # optional: stop after this date
    recurring_source_id = db.Column(db.Integer, db.ForeignKey("journal_entry_master.id", ondelete="SET NULL"), nullable=True, index=True)
    recurring_period    = db.Column(db.String(7), nullable=True)

    # Workflow
    workflow_status = db.Column(db.String(30), default="Draft")
    status          = db.Column(db.String(30), default="Active")
    current_level   = db.Column(db.Integer,    default=0)
    locked          = db.Column(db.Boolean,    default=False)

    # Audit
    created_by         = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at         = db.Column(db.DateTime, default=datetime.utcnow)
    updated_by         = db.Column(db.Integer, db.ForeignKey("users.id"))
    updated_at         = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    submitted_by       = db.Column(db.Integer, db.ForeignKey("users.id"))
    submitted_at       = db.Column(db.DateTime)
    approved_by        = db.Column(db.Integer, db.ForeignKey("users.id"))
    final_approved_at  = db.Column(db.DateTime)
    rejected_by        = db.Column(db.Integer, db.ForeignKey("users.id"))
    rejected_at        = db.Column(db.DateTime)
    correction_sent_at = db.Column(db.DateTime)

    # Relationships
    project = db.relationship("Project", backref="journal_entries")
    lines   = db.relationship("JournalEntryLine", backref="entry", cascade="all,delete-orphan", order_by="JournalEntryLine.sl_no")

    creator   = db.relationship("User", foreign_keys=[created_by])
    updater   = db.relationship("User", foreign_keys=[updated_by])
    submitter = db.relationship("User", foreign_keys=[submitted_by])
    approver  = db.relationship("User", foreign_keys=[approved_by])
    rejector  = db.relationship("User", foreign_keys=[rejected_by])

    recurring_source = db.relationship("JournalEntryMaster", remote_side=[id], foreign_keys=[recurring_source_id])

    __table_args__ = (
        db.UniqueConstraint("recurring_source_id", "recurring_period", name="uq_je_recurring_source_period"),
    )


class JournalEntryLine(db.Model):

    __tablename__ = "journal_entry_lines"

    id         = db.Column(db.Integer, primary_key=True)
    journal_id = db.Column(db.Integer, db.ForeignKey("journal_entry_master.id"), nullable=False)

    sl_no        = db.Column(db.Integer,    nullable=False)
    account_type = db.Column(db.String(20), nullable=True)   # CC / Vendor / Customer
    dr_cr        = db.Column(db.String(3),  nullable=False)  # Dr / Cr

    cc_id        = db.Column(db.Integer, db.ForeignKey("cc_codes.id"), nullable=True)
    vendor_id    = db.Column(db.Integer, db.ForeignKey("vendors.id"),  nullable=True)
    customer_ref = db.Column(db.String(300), nullable=True)  # client_name snapshot from project

    debit_amount  = db.Column(db.Numeric(14, 2), default=0)
    credit_amount = db.Column(db.Numeric(14, 2), default=0)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    cc     = db.relationship("CCCode", foreign_keys=[cc_id])
    vendor = db.relationship("Vendor", foreign_keys=[vendor_id])


# Look-ups for the history suggestions (/suggestions) — migration f3a1c9d7e2b4
db.Index("ix_journal_entry_lines_cc_id", JournalEntryLine.cc_id)
