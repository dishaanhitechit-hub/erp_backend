"""
Fund Heads — how the money in each Bank / Cash account is earmarked.

  FundHead          a tree (head → sub-head → grandchild …). A root head sits
                    under one Bank/Cash account, or is SHARED (usable from
                    every bank / cash account). A root can also be shared with
                    chosen accounts only (FundHeadShare). Children follow their
                    root. sort_order = position among siblings (drag & drop on
                    the Fund Heads page, same for every user).
  FundHeadEntry     append-only money movements of a head:
                      IN  — a Sale Receipt (or an approved transfer) adds money
                      OUT — a Bill Payment (or a transfer) takes money out
                    state RESERVED (payment saved / pending), POSTED (final),
                    RELEASED (reservation dropped). A POSTED entry is never
                    changed or deleted: it is reversed by an opposite entry.
  FundHeadTransfer  Loan / Repayment / Transfer of balance between two heads,
                    with the usual level-wise (L1/L2…) approval.

Balance of a head (its own money, children not included):
    posted    = POSTED IN − POSTED OUT
    reserved  = RESERVED OUT
    available = posted − reserved
Entries are written by app/modules/finance/fund_head/ledger.py only.
"""
from datetime import datetime

from app.extensions import db


class FundHead(db.Model):
    __tablename__ = "fund_heads"

    id           = db.Column(db.Integer, primary_key=True)
    head_name    = db.Column(db.String(150), nullable=False)
    parent_id    = db.Column(db.Integer, db.ForeignKey("fund_heads.id"), nullable=True, index=True)
    # NULL only for a shared head
    bank_cash_id = db.Column(db.Integer, db.ForeignKey("bank_cash.id"), nullable=True, index=True)
    is_shared    = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text("false"))
    remarks      = db.Column(db.Text, nullable=True)
    status       = db.Column(db.String(20), nullable=False, default="Active", server_default="Active")
    sort_order   = db.Column(db.Integer, nullable=False, default=0, server_default="0")

    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    parent    = db.relationship("FundHead", remote_side=[id], backref="children")
    bank_cash = db.relationship("BankCash", foreign_keys=[bank_cash_id])
    creator   = db.relationship("User", foreign_keys=[created_by])

    __table_args__ = (
        db.CheckConstraint("is_shared OR bank_cash_id IS NOT NULL", name="ck_fund_head_bank_or_shared"),
    )

    def path(self):
        names, node, seen = [], self, set()
        while node is not None and node.id not in seen:
            seen.add(node.id)
            names.append(node.head_name)
            node = node.parent
        return " › ".join(reversed(names))

    def root(self):
        node, seen = self, set()
        while node.parent is not None and node.id not in seen:
            seen.add(node.id)
            node = node.parent
        return node

    def bank_ids(self):
        """Accounts this head can be used from: None = every account."""
        r = self.root()
        if r.is_shared:
            return None
        ids = {s.bank_cash_id for s in r.shares}
        if r.bank_cash_id:
            ids.add(r.bank_cash_id)
        return ids

    def usable_from(self, bank_cash_id):
        ids = self.bank_ids()
        return ids is None or (bank_cash_id is not None and int(bank_cash_id) in ids)


class FundHeadShare(db.Model):
    """A root head shared with one more bank / cash account (besides its own)."""
    __tablename__ = "fund_head_shares"
    __table_args__ = (db.UniqueConstraint("head_id", "bank_cash_id", name="uq_fund_head_share"),)

    id           = db.Column(db.Integer, primary_key=True)
    head_id      = db.Column(db.Integer, db.ForeignKey("fund_heads.id", ondelete="CASCADE"), nullable=False, index=True)
    bank_cash_id = db.Column(db.Integer, db.ForeignKey("bank_cash.id", ondelete="CASCADE"), nullable=False)
    created_by   = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at   = db.Column(db.DateTime, default=datetime.utcnow)

    head      = db.relationship("FundHead", backref=db.backref("shares", passive_deletes=True,
                                                               cascade="all, delete-orphan"))
    bank_cash = db.relationship("BankCash", foreign_keys=[bank_cash_id])


class FundHeadEntry(db.Model):
    __tablename__ = "fund_head_entries"

    id           = db.Column(db.Integer, primary_key=True)
    head_id      = db.Column(db.Integer, db.ForeignKey("fund_heads.id"), nullable=False, index=True)
    bank_cash_id = db.Column(db.Integer, db.ForeignKey("bank_cash.id"), nullable=True)
    entry_date   = db.Column(db.Date, nullable=False)
    direction    = db.Column(db.String(3), nullable=False)          # IN / OUT
    amount       = db.Column(db.Numeric(14, 2), nullable=False)
    state        = db.Column(db.String(10), nullable=False)          # RESERVED / POSTED / RELEASED

    source_type  = db.Column(db.String(40), nullable=False)          # sale_receipt / bill_payment / fund_head_transfer
    source_id    = db.Column(db.Integer, nullable=False)
    source_no    = db.Column(db.String(100), nullable=True)
    project_code = db.Column(db.String(50), nullable=True)

    reverses_entry_id = db.Column(db.Integer, db.ForeignKey("fund_head_entries.id"), nullable=True)
    is_reversed  = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text("false"))
    remarks      = db.Column(db.Text, nullable=True)

    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    head = db.relationship("FundHead", foreign_keys=[head_id])

    __table_args__ = (
        db.CheckConstraint("amount > 0", name="ck_fund_entry_positive"),
        db.CheckConstraint("direction IN ('IN', 'OUT')", name="ck_fund_entry_direction"),
        db.CheckConstraint("state IN ('RESERVED', 'POSTED', 'RELEASED')", name="ck_fund_entry_state"),
        db.Index("ix_fund_entry_source", "source_type", "source_id"),
    )


class FundHeadTransfer(db.Model):
    __tablename__ = "fund_head_transfers"

    id            = db.Column(db.Integer, primary_key=True)
    transfer_no   = db.Column(db.String(50), unique=True, nullable=False)
    transfer_uuid = db.Column(db.String(36), unique=True, nullable=True)
    transfer_date = db.Column(db.Date, nullable=False)
    project_code  = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)

    # LOAN: from-head lends to to-head (to-head now owes from-head)
    # REPAYMENT: to-head pays back what it owes … see service for direction
    # TRANSFER: plain move, nothing owed
    transfer_type = db.Column(db.String(12), nullable=False, default="LOAN")
    from_head_id  = db.Column(db.Integer, db.ForeignKey("fund_heads.id"), nullable=False)
    to_head_id    = db.Column(db.Integer, db.ForeignKey("fund_heads.id"), nullable=False)
    amount        = db.Column(db.Numeric(14, 2), nullable=False)
    reason        = db.Column(db.Text, nullable=True)

    workflow_status    = db.Column(db.String(30), default="Draft")
    current_level      = db.Column(db.Integer, default=0)
    locked             = db.Column(db.Boolean, default=False)
    status             = db.Column(db.String(20), default="Active")
    submitted_by       = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    submitted_at       = db.Column(db.DateTime, nullable=True)
    approved_by        = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    final_approved_at  = db.Column(db.DateTime, nullable=True)
    rejected_by        = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    rejected_at        = db.Column(db.DateTime, nullable=True)
    correction_sent_at = db.Column(db.DateTime, nullable=True)

    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    from_head = db.relationship("FundHead", foreign_keys=[from_head_id])
    to_head   = db.relationship("FundHead", foreign_keys=[to_head_id])
    creator   = db.relationship("User", foreign_keys=[created_by])

    __table_args__ = (
        db.CheckConstraint("amount > 0", name="ck_fund_transfer_positive"),
        db.CheckConstraint("from_head_id <> to_head_id", name="ck_fund_transfer_two_heads"),
        db.CheckConstraint("transfer_type IN ('LOAN', 'REPAYMENT', 'TRANSFER')", name="ck_fund_transfer_type"),
    )


class FundHeadAdjustment(db.Model):
    """
    Manual balance adjustment of one head (opening balance, correction).
    Active → a POSTED entry (IN adds money, OUT takes it out).
    'Deleting' an adjustment reverses it (status Reversed) — the record and
    both entries stay for audit; an OUT cannot exceed what the head has, and
    reversing an IN whose money is already spent is blocked.
    """
    __tablename__ = "fund_head_adjustments"

    id              = db.Column(db.Integer, primary_key=True)
    adjustment_no   = db.Column(db.String(50), unique=True, nullable=False)
    adjustment_date = db.Column(db.Date, nullable=False)
    head_id         = db.Column(db.Integer, db.ForeignKey("fund_heads.id"), nullable=False, index=True)
    project_code    = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    direction       = db.Column(db.String(3), nullable=False)          # IN / OUT
    amount          = db.Column(db.Numeric(14, 2), nullable=False)
    reason          = db.Column(db.Text, nullable=False)
    is_opening      = db.Column(db.Boolean, nullable=False, default=False, server_default=db.text("false"))

    status          = db.Column(db.String(20), nullable=False, default="Active", server_default="Active")
    reversed_by     = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    reversed_at     = db.Column(db.DateTime, nullable=True)
    reversal_reason = db.Column(db.Text, nullable=True)

    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    head    = db.relationship("FundHead", foreign_keys=[head_id])
    creator = db.relationship("User", foreign_keys=[created_by])

    __table_args__ = (
        db.CheckConstraint("amount > 0", name="ck_fund_adj_positive"),
        db.CheckConstraint("direction IN ('IN', 'OUT')", name="ck_fund_adj_direction"),
        db.CheckConstraint("status IN ('Active', 'Reversed')", name="ck_fund_adj_status"),
    )


class FundHeadAllocation(db.Model):
    """
    One part of a receipt / payment split across several fund heads (and sub-heads).
    A document with rows here posts one ledger entry per row; the rows must add up to
    the document's amount. A document with no rows uses its single fund_head_id.
    """
    __tablename__ = "fund_head_allocations"
    __table_args__ = (
        db.CheckConstraint(
            "(CASE WHEN receipt_id IS NULL THEN 0 ELSE 1 END + CASE WHEN payment_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="ck_fund_head_alloc_one_doc"),
        db.CheckConstraint("amount > 0", name="ck_fund_head_alloc_amount"),
    )

    id         = db.Column(db.Integer, primary_key=True)
    receipt_id = db.Column(db.Integer, db.ForeignKey("sale_receipt_master.id", ondelete="CASCADE"),
                           nullable=True, index=True)
    payment_id = db.Column(db.Integer, db.ForeignKey("bill_payment_receipt_master.id", ondelete="CASCADE"),
                           nullable=True, index=True)
    head_id    = db.Column(db.Integer, db.ForeignKey("fund_heads.id"), nullable=False, index=True)
    amount     = db.Column(db.Numeric(14, 2), nullable=False)
    sl_no      = db.Column(db.Integer, nullable=False, default=1)

    head    = db.relationship("FundHead", foreign_keys=[head_id])
    receipt = db.relationship("SaleReceiptMaster", backref=db.backref(
        "fund_splits", cascade="all, delete-orphan", passive_deletes=True, order_by="FundHeadAllocation.sl_no"))
    payment = db.relationship("BillPaymentReceiptMaster", backref=db.backref(
        "fund_splits", cascade="all, delete-orphan", passive_deletes=True, order_by="FundHeadAllocation.sl_no"))
