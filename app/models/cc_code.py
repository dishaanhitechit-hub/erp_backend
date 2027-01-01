# models/cc_code.py
# SQLAlchemy ORM for CC Code Master
# Group + Category come from existing GroupMaster and CategoryMaster tables
from app.extensions import db
from datetime import datetime


class CCCode(db.Model):
    __tablename__ = "cc_codes"

    # =====================================
    # PRIMARY KEY
    # =====================================

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    cc_code = db.Column(
        db.String(50),
        unique=True,
        nullable=False
    )  # Auto Generated / Unique

    cc_name = db.Column(
        db.String(200),
        nullable=False
    )

    # =====================================
    # FOREIGN KEY FROM EXISTING TABLES
    # =====================================

    group_id = db.Column(
        db.Integer,
        db.ForeignKey("group_master.id"),
        nullable=False
    )

    category_code = db.Column(
        db.String(50),
        db.ForeignKey("category_master.fixed_code"),
        nullable=False
    )

    # Optional sub group (must belong to group_id)
    sub_group_id = db.Column(
        db.Integer,
        db.ForeignKey("sub_group_master.id"),
        nullable=True
    )

    # =====================================
    # RELATIONSHIPS
    # =====================================

    group = db.relationship(
        "GroupMaster",
        foreign_keys=[group_id],
        backref="cc_codes",
        lazy=True
    )

    category = db.relationship(
        "CategoryMaster",
        backref="cc_codes",
        lazy=True
    )

    sub_group = db.relationship(
        "SubGroupMaster",
        foreign_keys=[sub_group_id],
        backref="cc_codes",
        lazy=True
    )

    # Denormalised from GroupMaster.head_under for join-free filtering.
    # "Profit & Loss" | "Balance Sheet" | None (legacy rows)
    # head_under = db.Column(db.String(100), nullable=True)

    # Only meaningful when head_under == "Balance Sheet".
    # True  → Non-Ledger  (will NOT be used for ledger connection)
    # False → Ledger Head (WILL be used for ledger connection)
    # None  → P&L group or not yet set
    is_non_ledger = db.Column(db.Boolean, nullable=True)

    # =====================================
    # PROFIT & LOSS LINK
    # Every CC code sits in a Balance Sheet group (group_id / sub_group_id).
    # Some also fall under Profit & Loss: then pl_group_id (a P&L group) and
    # optionally pl_sub_group_id (a sub group of that P&L group) are set.
    # =====================================

    pl_linked = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())

    pl_group_id = db.Column(
        db.Integer,
        db.ForeignKey("group_master.id"),
        nullable=True
    )

    pl_sub_group_id = db.Column(
        db.Integer,
        db.ForeignKey("sub_group_master.id"),
        nullable=True
    )

    pl_group = db.relationship("GroupMaster", foreign_keys=[pl_group_id], lazy=True)
    pl_sub_group = db.relationship("SubGroupMaster", foreign_keys=[pl_sub_group_id], lazy=True)

    # =====================================
    # GST ACCOUNT TYPE
    # Explicit mapping for GST CC codes — survives renaming.
    # Values: INPUT_SGST, INPUT_CGST, INPUT_IGST,
    #         OUTPUT_SGST, OUTPUT_CGST, OUTPUT_IGST
    # None for non-GST accounts.
    # =====================================

    gst_account_type = db.Column(db.String(20), nullable=True)

    # Offered first when a journal adjusts an invoice: 'sales' (TDS on sale, retention, client
    # deduction …) | 'purchase' (TDS on service, payment hold …) | 'both' | 'none'.
    # NULL = as its sub group / group says (master/journal_adjust.py)
    adjust_with = db.Column(db.String(10), nullable=True)

    # =====================================
    # SYSTEM-ONLY FLAG
    # True → auto-posted by the engine only (hidden from manual entry dropdowns)
    # =====================================

    is_system = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())

    # =====================================
    # STATUS + AUDIT
    # =====================================

    status = db.Column(
        db.String(30),
        default="Active"
    )

    created_at = db.Column(
        db.DateTime,
        default=datetime.utcnow
    )

    updated_at = db.Column(
        db.DateTime,
        default=datetime.utcnow,
        onupdate=datetime.utcnow
    )

    created_by = db.Column(
        db.Integer,
        nullable=True
    )  # FK to users table later

    # =====================================
    # STRING REPRESENTATION
    # =====================================

    def __repr__(self):
        return f"<CCCode {self.cc_code} - {self.cc_name}>"