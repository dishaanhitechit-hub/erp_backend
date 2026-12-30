"""Asset Management — batches, units, positions and the asset ledger.

See ASSET_MANAGEMENT_PLAN.md. In short:

  Asset Code (assets)      the TYPE                         LAP01 "Dell Latitude"
  AssetBatch               one receipt (GRN line / opening)  AB-000014, 20 units
  AssetUnit                one physical item (INDIVIDUAL)    LAP-0001, serial …
  AssetPosition            CURRENT quantity per (batch, owner project, holder
                           project, bucket) — the only quantity truth; changed
                           only by app.modules.asset_management.positions.move()
  AssetLedger              every movement, append-only; mistakes are undone by
                           reversal rows, never by edits or deletes

Owner = the project the asset belongs to; holder = where it physically is.
"Lent out" / "borrowed" are owner ≠ holder — derived, never stored.
"""
from datetime import datetime

from sqlalchemy.orm import declared_attr

from app.extensions import db

BUCKETS = ("AVAILABLE", "IN_TRANSIT", "EARMARKED", "ALLOCATED", "IN_USE", "MAINTENANCE", "DAMAGED")


class AssetBatch(db.Model):
    __tablename__ = "asset_batches"

    id = db.Column(db.Integer, primary_key=True)
    batch_no = db.Column(db.String(30), nullable=False, unique=True)
    asset_code = db.Column(db.String(50), db.ForeignKey("assets.asset_code"), nullable=False)
    # project that received it — never changes (ownership lives on positions / units)
    origin_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)

    source_type = db.Column(db.String(20), nullable=False)        # GRN | OPENING | BACKFILL
    source_id = db.Column(db.Integer, nullable=False)
    source_line_id = db.Column(db.Integer, nullable=False)

    grn_id = db.Column(db.Integer, db.ForeignKey("grn_master.id"), nullable=True)
    grn_item_id = db.Column(db.Integer, db.ForeignKey("grn_items.id"), nullable=True)
    order_id = db.Column(db.Integer, db.ForeignKey("order_master.id"), nullable=True)
    order_item_id = db.Column(db.Integer, db.ForeignKey("order_items.id"), nullable=True)
    vendor_id = db.Column(db.Integer, db.ForeignKey("vendors.id"), nullable=True)

    receipt_date = db.Column(db.Date, nullable=False)
    unit_cost = db.Column(db.Numeric(14, 2), nullable=True)
    qty_received = db.Column(db.Numeric(14, 3), nullable=False)
    supplier_batch_no = db.Column(db.String(60), nullable=True)     # vendor's batch / lot no.

    is_reversed = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    reversed_at = db.Column(db.DateTime, nullable=True)
    remarks = db.Column(db.Text, nullable=True)

    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    asset = db.relationship("Asset", foreign_keys=[asset_code],
                            primaryjoin="AssetBatch.asset_code == Asset.asset_code")
    grn = db.relationship("GrnMaster", foreign_keys=[grn_id])
    order = db.relationship("OrderMaster", foreign_keys=[order_id])
    vendor = db.relationship("Vendor", foreign_keys=[vendor_id])

    __table_args__ = (
        db.CheckConstraint("qty_received > 0", name="ck_asset_batch_qty"),
        # a GRN line / opening line registers once (a reversed batch frees it)
        db.Index("uq_asset_batch_source", "source_type", "source_line_id", unique=True,
                 postgresql_where=db.text("is_reversed = false")),
        db.Index("ix_asset_batch_code_origin", "asset_code", "origin_project_code"),
        db.Index("ix_asset_batch_grn", "grn_id"),
        db.Index("ix_asset_batch_grn_item", "grn_item_id"),
    )


class AssetUnit(db.Model):
    """One physical item of an INDIVIDUAL asset code. unit_tag is NULL until tagged."""
    __tablename__ = "asset_units"

    id = db.Column(db.Integer, primary_key=True)
    asset_code = db.Column(db.String(50), db.ForeignKey("assets.asset_code"), nullable=False)
    batch_id = db.Column(db.Integer, db.ForeignKey("asset_batches.id"), nullable=False)

    unit_tag = db.Column(db.String(30), nullable=True, unique=True)
    serial_no = db.Column(db.String(100), nullable=True)
    make = db.Column(db.String(100), nullable=True)
    model_no = db.Column(db.String(100), nullable=True)

    owner_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    holder_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    bucket = db.Column(db.String(20), nullable=False, default="AVAILABLE")
    is_active = db.Column(db.Boolean, nullable=False, default=True, server_default=db.true())

    location = db.Column(db.String(150), nullable=True)
    condition = db.Column(db.String(20), nullable=True)
    # who has it now (set by an open Custody issue, cleared on return)
    custodian_type = db.Column(db.String(10), nullable=True)            # EMPLOYEE | OTHER
    custodian_employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=True)
    custodian_name = db.Column(db.String(150), nullable=True)

    tagged_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    tagged_at = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    batch = db.relationship("AssetBatch", backref="units")

    __table_args__ = (
        db.Index("uq_asset_unit_serial", "asset_code", "serial_no", unique=True,
                 postgresql_where=db.text("serial_no IS NOT NULL AND is_active = true")),
        db.Index("ix_asset_unit_holder", "holder_project_code", "asset_code", "bucket"),
        db.Index("ix_asset_unit_batch", "batch_id"),
    )


class AssetPosition(db.Model):
    __tablename__ = "asset_positions"

    id = db.Column(db.Integer, primary_key=True)
    asset_code = db.Column(db.String(50), db.ForeignKey("assets.asset_code"), nullable=False)
    batch_id = db.Column(db.Integer, db.ForeignKey("asset_batches.id"), nullable=False)
    owner_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    holder_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    bucket = db.Column(db.String(20), nullable=False)
    qty = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    batch = db.relationship("AssetBatch", backref="positions")

    __table_args__ = (
        db.CheckConstraint("qty >= 0", name="ck_asset_position_qty"),
        db.UniqueConstraint("batch_id", "owner_project_code", "holder_project_code", "bucket",
                            name="uq_asset_position"),
        db.Index("ix_asset_position_holder", "holder_project_code", "asset_code"),
        db.Index("ix_asset_position_owner", "owner_project_code", "asset_code"),
    )


class AssetLedger(db.Model):
    """One movement between two positions (NULL side = enters / leaves the system)."""
    __tablename__ = "asset_ledger"

    id = db.Column(db.Integer, primary_key=True)
    txn_date = db.Column(db.Date, nullable=False)
    txn_type = db.Column(db.String(30), nullable=False)

    asset_code = db.Column(db.String(50), db.ForeignKey("assets.asset_code"), nullable=False)
    batch_id = db.Column(db.Integer, db.ForeignKey("asset_batches.id"), nullable=False)
    unit_id = db.Column(db.Integer, db.ForeignKey("asset_units.id"), nullable=True)
    qty = db.Column(db.Numeric(14, 3), nullable=False)

    from_owner = db.Column(db.String(50), nullable=True)
    from_holder = db.Column(db.String(50), nullable=True)
    from_bucket = db.Column(db.String(20), nullable=True)
    to_owner = db.Column(db.String(50), nullable=True)
    to_holder = db.Column(db.String(50), nullable=True)
    to_bucket = db.Column(db.String(20), nullable=True)

    ref_type = db.Column(db.String(30), nullable=False)
    ref_id = db.Column(db.Integer, nullable=False)
    ref_line_id = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    ref_no = db.Column(db.String(60), nullable=True)            # GRN-001 etc. for display

    is_reversal = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    reversed_entry_id = db.Column(db.Integer, db.ForeignKey("asset_ledger.id"), nullable=True)
    is_reversed = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())

    # set on every row that belongs to an inter-project loan → the Loan Ledger
    loan_id = db.Column(db.Integer, db.ForeignKey("asset_loans.id"), nullable=True, index=True)

    remarks = db.Column(db.Text, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    approved_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    batch = db.relationship("AssetBatch", foreign_keys=[batch_id])
    unit = db.relationship("AssetUnit", foreign_keys=[unit_id])
    creator = db.relationship("User", foreign_keys=[created_by])

    __table_args__ = (
        db.CheckConstraint("qty > 0", name="ck_asset_ledger_qty"),
        db.Index("uq_asset_ledger_one_reversal", "reversed_entry_id", unique=True,
                 postgresql_where=db.text("is_reversal = true")),
        db.Index("ix_asset_ledger_code_date", "asset_code", "txn_date"),
        db.Index("ix_asset_ledger_ref", "ref_type", "ref_id"),
        db.Index("ix_asset_ledger_unit", "unit_id"),
        db.Index("ix_asset_ledger_batch", "batch_id"),
    )


# Processing the same document line twice is a no-op (positions.move checks
# first; this index is the last guard). A reversed row frees its key.
db.Index(
    "uq_asset_ledger_ref",
    AssetLedger.ref_type, AssetLedger.ref_id, AssetLedger.ref_line_id, AssetLedger.txn_type,
    AssetLedger.batch_id, db.func.coalesce(AssetLedger.unit_id, 0),
    unique=True,
    postgresql_where=db.text("is_reversal = false AND is_reversed = false"),
)


class AssetOpeningRegistration(db.Model):
    """Assets owned before the ERP (or found later) — approved like any document."""
    __tablename__ = "asset_opening_registrations"

    id = db.Column(db.Integer, primary_key=True)
    reg_no = db.Column(db.String(30), nullable=False, unique=True)
    reg_uuid = db.Column(db.String(36), nullable=False, unique=True, index=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False, index=True)
    reg_date = db.Column(db.Date, nullable=False)
    remarks = db.Column(db.Text, nullable=True)

    workflow_status = db.Column(db.String(30), default="Draft")
    status = db.Column(db.String(30), default="Active")
    current_level = db.Column(db.Integer, default=0)
    locked = db.Column(db.Boolean, default=False)

    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    submitted_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    approved_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    rejected_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    submitted_at = db.Column(db.DateTime)
    final_approved_at = db.Column(db.DateTime)
    rejected_at = db.Column(db.DateTime)
    correction_sent_at = db.Column(db.DateTime)

    project = db.relationship("Project")
    lines = db.relationship("AssetOpeningLine", backref="registration", cascade="all,delete-orphan",
                            order_by="AssetOpeningLine.id")


class AssetOpeningLine(db.Model):
    __tablename__ = "asset_opening_lines"

    id = db.Column(db.Integer, primary_key=True)
    registration_id = db.Column(db.Integer, db.ForeignKey("asset_opening_registrations.id", ondelete="CASCADE"),
                                nullable=False, index=True)
    asset_code = db.Column(db.String(50), db.ForeignKey("assets.asset_code"), nullable=False)
    qty = db.Column(db.Numeric(14, 3), nullable=False)
    unit_cost = db.Column(db.Numeric(14, 2), nullable=True)
    purchase_date = db.Column(db.Date, nullable=True)
    vendor_id = db.Column(db.Integer, db.ForeignKey("vendors.id"), nullable=True)
    invoice_ref = db.Column(db.String(100), nullable=True)
    location = db.Column(db.String(150), nullable=True)
    serials = db.Column(db.JSON, nullable=True)        # optional pre-tagging: ["SN1", "SN2", ...]
    remarks = db.Column(db.Text, nullable=True)

    asset = db.relationship("Asset", foreign_keys=[asset_code],
                            primaryjoin="AssetOpeningLine.asset_code == Asset.asset_code")
    vendor = db.relationship("Vendor", foreign_keys=[vendor_id])

    __table_args__ = (
        db.CheckConstraint("qty > 0", name="ck_asset_opening_line_qty"),
    )


# ══════════════════════════════════════════════════════════════════════════
# Phase 2 — inter-project loans (ASSET_MANAGEMENT_PLAN.md §3.2, §4.2–4.4)
# ══════════════════════════════════════════════════════════════════════════

class WorkflowColumns:
    """The standard approval-document columns (same as every other ERP document)."""
    workflow_status = db.Column(db.String(30), default="Draft")
    status = db.Column(db.String(30), default="Active")
    current_level = db.Column(db.Integer, default=0)
    locked = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    submitted_at = db.Column(db.DateTime)
    final_approved_at = db.Column(db.DateTime)
    rejected_at = db.Column(db.DateTime)
    correction_sent_at = db.Column(db.DateTime)

    @declared_attr
    def created_by(cls):
        return db.Column(db.Integer, db.ForeignKey("users.id"))

    @declared_attr
    def updated_by(cls):
        return db.Column(db.Integer, db.ForeignKey("users.id"))

    @declared_attr
    def submitted_by(cls):
        return db.Column(db.Integer, db.ForeignKey("users.id"))

    @declared_attr
    def approved_by(cls):
        return db.Column(db.Integer, db.ForeignKey("users.id"))

    @declared_attr
    def rejected_by(cls):
        return db.Column(db.Integer, db.ForeignKey("users.id"))


LOAN_STATUSES = ("IN_TRANSIT", "OPEN", "PARTIALLY_RETURNED", "SETTLED", "CANCELLED")


class AssetLoan(db.Model):
    """One approved Inter_Project_Loan GIN: lender lends assets to borrower."""
    __tablename__ = "asset_loans"

    id = db.Column(db.Integer, primary_key=True)
    loan_no = db.Column(db.String(30), nullable=False, unique=True)
    gin_id = db.Column(db.Integer, db.ForeignKey("gin_master.id"), nullable=False, index=True)
    lender_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    borrower_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    issue_date = db.Column(db.Date, nullable=False)
    expected_return_date = db.Column(db.Date, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="IN_TRANSIT")
    remarks = db.Column(db.Text, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    gin = db.relationship("GinMaster", foreign_keys=[gin_id])
    lines = db.relationship("AssetLoanLine", backref="loan", order_by="AssetLoanLine.id")

    __table_args__ = (
        db.CheckConstraint("lender_project_code <> borrower_project_code", name="ck_asset_loan_parties"),
        db.Index("ix_asset_loan_borrower", "borrower_project_code", "status"),
        db.Index("ix_asset_loan_lender", "lender_project_code", "status"),
        # one live loan per GIN; a GIN sent back after approval cancels its loan
        # and re-approval opens a new one
        db.Index("uq_asset_loan_gin_live", "gin_id", unique=True,
                 postgresql_where=db.text("status <> 'CANCELLED'")),
    )


class AssetLoanLine(db.Model):
    """
    One (GIN line, batch[, unit]) of a loan — or one Item master line (item_id set,
    no batch): material lent from stock, repaid in kind; its quantity lives in
    stock_ledger and its cost moves through ITRC (see item_loans.py). Counters move together with their
    ledger rows, under this row's lock:
      outstanding = received − returned − lost
      still with the lender's in-transit = issued − received − cancelled − transit_lost
        (of which disputed = what the borrower said never arrived)
    """
    __tablename__ = "asset_loan_lines"

    id = db.Column(db.Integer, primary_key=True)
    loan_id = db.Column(db.Integer, db.ForeignKey("asset_loans.id"), nullable=False, index=True)
    gin_item_id = db.Column(db.Integer, db.ForeignKey("gin_items.id"), nullable=False)
    asset_code = db.Column(db.String(50), db.ForeignKey("assets.asset_code"), nullable=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("asset_batches.id"), nullable=True)
    unit_id = db.Column(db.Integer, db.ForeignKey("asset_units.id"), nullable=True)
    # item line: stock_ledger key (items.id), code, lender's location, transfer rate
    item_id = db.Column(db.Integer, db.ForeignKey("items.id"), nullable=True)
    item_code = db.Column(db.String(100), nullable=True)
    stock_location = db.Column(db.String(150), nullable=True)
    rate = db.Column(db.Numeric(14, 4), nullable=True)

    qty_issued = db.Column(db.Numeric(14, 3), nullable=False)
    qty_received = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    qty_disputed = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    qty_cancelled = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    qty_transit_lost = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    qty_returned = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    qty_lost = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")

    batch = db.relationship("AssetBatch", foreign_keys=[batch_id])
    unit = db.relationship("AssetUnit", foreign_keys=[unit_id])
    item = db.relationship("Item", foreign_keys=[item_id])

    @property
    def is_item(self):
        return self.item_id is not None and self.batch_id is None

    __table_args__ = (
        db.CheckConstraint("qty_issued > 0", name="ck_asset_loan_line_issued"),
        db.CheckConstraint("(batch_id IS NOT NULL AND asset_code IS NOT NULL AND item_id IS NULL) "
                           "OR (item_id IS NOT NULL AND batch_id IS NULL AND unit_id IS NULL)",
                           name="ck_asset_loan_line_kind"),
        db.CheckConstraint("qty_received + qty_disputed + qty_cancelled + qty_transit_lost <= qty_issued",
                           name="ck_asset_loan_line_transit"),
        db.CheckConstraint("qty_returned + qty_lost <= qty_received", name="ck_asset_loan_line_back"),
        db.CheckConstraint("qty_received >= 0 AND qty_disputed >= 0 AND qty_cancelled >= 0 "
                           "AND qty_transit_lost >= 0 AND qty_returned >= 0 AND qty_lost >= 0",
                           name="ck_asset_loan_line_nonneg"),
    )


class AssetEarmark(db.Model):
    """Borrower's own new stock reserved to repay a loan line (C1)."""
    __tablename__ = "asset_earmarks"

    id = db.Column(db.Integer, primary_key=True)
    loan_line_id = db.Column(db.Integer, db.ForeignKey("asset_loan_lines.id"), nullable=False, index=True)
    grn_item_id = db.Column(db.Integer, db.ForeignKey("grn_items.id"), nullable=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("asset_batches.id"), nullable=False, index=True)
    unit_id = db.Column(db.Integer, db.ForeignKey("asset_units.id"), nullable=True)
    qty = db.Column(db.Numeric(14, 3), nullable=False)
    status = db.Column(db.String(20), nullable=False, default="ACTIVE")    # ACTIVE | CONSUMED | RELEASED
    is_override = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    override_remark = db.Column(db.Text, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    released_at = db.Column(db.DateTime, nullable=True)

    loan_line = db.relationship("AssetLoanLine", foreign_keys=[loan_line_id], backref="earmarks")
    batch = db.relationship("AssetBatch", foreign_keys=[batch_id])

    __table_args__ = (
        db.CheckConstraint("qty > 0", name="ck_asset_earmark_qty"),
    )


db.Index(
    "uq_asset_earmark_line",
    AssetEarmark.loan_line_id, AssetEarmark.grn_item_id, AssetEarmark.batch_id,
    db.func.coalesce(AssetEarmark.unit_id, 0),
    unique=True,
    postgresql_where=db.text("status = 'ACTIVE'"),
)


class AssetLoanReturn(WorkflowColumns, db.Model):
    """Borrower sends a loan back (approved on the borrower project's am_loan_return path)."""
    __tablename__ = "asset_loan_returns"

    id = db.Column(db.Integer, primary_key=True)
    return_no = db.Column(db.String(30), nullable=False, unique=True)
    return_uuid = db.Column(db.String(36), nullable=False, unique=True, index=True)
    loan_id = db.Column(db.Integer, db.ForeignKey("asset_loans.id"), nullable=False, index=True)
    borrower_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False,
                                      index=True)
    lender_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    source_grn_id = db.Column(db.Integer, db.ForeignKey("grn_master.id"), nullable=True)   # drafted by an earmark
    return_date = db.Column(db.Date, nullable=False)
    remarks = db.Column(db.Text, nullable=True)

    loan = db.relationship("AssetLoan", backref="returns")
    lines = db.relationship("AssetLoanReturnLine", backref="ret", cascade="all,delete-orphan",
                            order_by="AssetLoanReturnLine.id")


class AssetLoanReturnLine(db.Model):
    """
    ORIGINAL   = the borrowed units / quantity go back (batch = the loan line's batch)
    EQUIVALENT = the borrower sends its own quantity of the same Asset Code
                 (batch = borrower's batch); ownership of the borrowed quantity swaps (C3)
    ITEM       = an item loan line repaid in kind from the borrower's stock at
                 stock_location (no batch)
    """
    __tablename__ = "asset_loan_return_lines"

    id = db.Column(db.Integer, primary_key=True)
    return_id = db.Column(db.Integer, db.ForeignKey("asset_loan_returns.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    loan_line_id = db.Column(db.Integer, db.ForeignKey("asset_loan_lines.id"), nullable=False)
    mode = db.Column(db.String(12), nullable=False, default="ORIGINAL")
    batch_id = db.Column(db.Integer, db.ForeignKey("asset_batches.id"), nullable=True)
    unit_id = db.Column(db.Integer, db.ForeignKey("asset_units.id"), nullable=True)
    stock_location = db.Column(db.String(150), nullable=True)     # ITEM: borrower's location
    earmark_id = db.Column(db.Integer, db.ForeignKey("asset_earmarks.id"), nullable=True)
    damaged = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    qty = db.Column(db.Numeric(14, 3), nullable=False)
    qty_received = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    remarks = db.Column(db.Text, nullable=True)

    loan_line = db.relationship("AssetLoanLine", foreign_keys=[loan_line_id])
    batch = db.relationship("AssetBatch", foreign_keys=[batch_id])
    unit = db.relationship("AssetUnit", foreign_keys=[unit_id])
    earmark = db.relationship("AssetEarmark", foreign_keys=[earmark_id])

    __table_args__ = (
        db.CheckConstraint("qty > 0", name="ck_asset_return_line_qty"),
        db.CheckConstraint("qty_received >= 0 AND qty_received <= qty", name="ck_asset_return_line_received"),
        db.CheckConstraint("mode IN ('ORIGINAL', 'EQUIVALENT', 'ITEM')", name="ck_asset_return_line_mode"),
    )


class AssetReceipt(db.Model):
    """The receiving project confirms what physically arrived (no approval chain)."""
    __tablename__ = "asset_receipts"

    id = db.Column(db.Integer, primary_key=True)
    receipt_no = db.Column(db.String(30), nullable=False, unique=True)
    kind = db.Column(db.String(20), nullable=False)          # LOAN_IN | RETURN_IN
    gin_id = db.Column(db.Integer, db.ForeignKey("gin_master.id"), nullable=True, index=True)
    return_id = db.Column(db.Integer, db.ForeignKey("asset_loan_returns.id"), nullable=True, index=True)
    loan_id = db.Column(db.Integer, db.ForeignKey("asset_loans.id"), nullable=True, index=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    receipt_date = db.Column(db.Date, nullable=False)
    remarks = db.Column(db.Text, nullable=True)
    is_reversed = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    confirmed_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    lines = db.relationship("AssetReceiptLine", backref="receipt", cascade="all,delete-orphan",
                            order_by="AssetReceiptLine.id")
    confirmer = db.relationship("User", foreign_keys=[confirmed_by])


class AssetReceiptLine(db.Model):
    __tablename__ = "asset_receipt_lines"

    id = db.Column(db.Integer, primary_key=True)
    receipt_id = db.Column(db.Integer, db.ForeignKey("asset_receipts.id", ondelete="CASCADE"),
                           nullable=False, index=True)
    loan_line_id = db.Column(db.Integer, db.ForeignKey("asset_loan_lines.id"), nullable=True)
    return_line_id = db.Column(db.Integer, db.ForeignKey("asset_loan_return_lines.id"), nullable=True)
    qty_received = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    qty_short = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    unit_ids = db.Column(db.JSON, nullable=True)
    remark = db.Column(db.Text, nullable=True)
    stock_location = db.Column(db.String(150), nullable=True)     # item line: where it went into stock


class AssetLoanIncident(WorkflowColumns, db.Model):
    """
    Borrowed assets damaged or lost (D1): raised by the borrower, approved on the
    LENDER project's am_loan_incident path.
    """
    __tablename__ = "asset_loan_incidents"

    id = db.Column(db.Integer, primary_key=True)
    incident_no = db.Column(db.String(30), nullable=False, unique=True)
    incident_uuid = db.Column(db.String(36), nullable=False, unique=True, index=True)
    loan_id = db.Column(db.Integer, db.ForeignKey("asset_loans.id"), nullable=False, index=True)
    loan_line_id = db.Column(db.Integer, db.ForeignKey("asset_loan_lines.id"), nullable=False)
    borrower_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False,
                                      index=True)
    lender_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False,
                                    index=True)
    unit_id = db.Column(db.Integer, db.ForeignKey("asset_units.id"), nullable=True)
    kind = db.Column(db.String(10), nullable=False)               # DAMAGED | LOST
    resolution = db.Column(db.String(20), nullable=False)         # RETURN_DAMAGED | WRITE_OFF | REPLACE
    qty = db.Column(db.Numeric(14, 3), nullable=False)
    incident_date = db.Column(db.Date, nullable=False)
    remarks = db.Column(db.Text, nullable=True)

    loan = db.relationship("AssetLoan", backref="incidents")
    loan_line = db.relationship("AssetLoanLine", foreign_keys=[loan_line_id])
    unit = db.relationship("AssetUnit", foreign_keys=[unit_id])

    __table_args__ = (
        db.CheckConstraint("qty > 0", name="ck_asset_incident_qty"),
        db.CheckConstraint("kind IN ('DAMAGED', 'LOST')", name="ck_asset_incident_kind"),
        db.CheckConstraint(
            "(kind = 'DAMAGED' AND resolution = 'RETURN_DAMAGED') OR "
            "(kind = 'LOST' AND resolution IN ('WRITE_OFF', 'REPLACE'))",
            name="ck_asset_incident_resolution"),
    )


class GinItemUnit(db.Model):
    """Which tagged units an INDIVIDUAL asset line of a GIN sends."""
    __tablename__ = "gin_item_units"

    id = db.Column(db.Integer, primary_key=True)
    gin_item_id = db.Column(db.Integer, db.ForeignKey("gin_items.id", ondelete="CASCADE"), nullable=False,
                            index=True)
    unit_id = db.Column(db.Integer, db.ForeignKey("asset_units.id"), nullable=False)

    unit = db.relationship("AssetUnit", foreign_keys=[unit_id])

    __table_args__ = (
        db.UniqueConstraint("gin_item_id", "unit_id", name="uq_gin_item_unit"),
    )



# ── Phase 3: in-project lifecycle ──────────────────────────────────────────

CUSTODY_STATUSES = ("OPEN", "PARTIALLY_RETURNED", "CLOSED", "CANCELLED")


class AssetCustody(db.Model):
    """
    Custody slip: assets held at a project handed to a custodian (an employee or
    a named outside party: gang, sub-contractor…). AVAILABLE → IN_USE; returns
    bring them back to AVAILABLE or DAMAGED. No approval — recorded by the
    store, audited in the asset ledger, reversible while nothing moved on.
    No expected return date = a long-term site allocation.
    """
    __tablename__ = "asset_custody"

    id = db.Column(db.Integer, primary_key=True)
    custody_no = db.Column(db.String(30), nullable=False, unique=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False, index=True)
    issue_date = db.Column(db.Date, nullable=False)
    custodian_type = db.Column(db.String(10), nullable=False)           # EMPLOYEE | OTHER
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=True)
    custodian_name = db.Column(db.String(150), nullable=False)
    location = db.Column(db.String(150), nullable=True)
    purpose = db.Column(db.String(500), nullable=True)
    expected_return_date = db.Column(db.Date, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="OPEN")
    remarks = db.Column(db.Text, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    cancelled_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    cancelled_at = db.Column(db.DateTime, nullable=True)
    cancel_remarks = db.Column(db.Text, nullable=True)

    employee = db.relationship("Employee", foreign_keys=[employee_id])
    creator = db.relationship("User", foreign_keys=[created_by])

    __table_args__ = (
        db.CheckConstraint("custodian_type IN ('EMPLOYEE', 'OTHER')", name="ck_asset_custody_type"),
        db.CheckConstraint("custodian_type <> 'EMPLOYEE' OR employee_id IS NOT NULL",
                           name="ck_asset_custody_employee"),
    )


class AssetCustodyLine(db.Model):
    __tablename__ = "asset_custody_lines"

    id = db.Column(db.Integer, primary_key=True)
    custody_id = db.Column(db.Integer, db.ForeignKey("asset_custody.id", ondelete="CASCADE"), nullable=False,
                           index=True)
    asset_code = db.Column(db.String(50), db.ForeignKey("assets.asset_code"), nullable=False)
    batch_id = db.Column(db.Integer, db.ForeignKey("asset_batches.id"), nullable=False)
    unit_id = db.Column(db.Integer, db.ForeignKey("asset_units.id"), nullable=True)
    owner_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    qty = db.Column(db.Numeric(14, 3), nullable=False)
    qty_returned = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")
    qty_damaged = db.Column(db.Numeric(14, 3), nullable=False, default=0, server_default="0")  # part of returned

    custody = db.relationship("AssetCustody", backref=db.backref("lines", order_by="AssetCustodyLine.id"))
    batch = db.relationship("AssetBatch", foreign_keys=[batch_id])
    unit = db.relationship("AssetUnit", foreign_keys=[unit_id])

    __table_args__ = (
        db.CheckConstraint("qty > 0", name="ck_asset_custody_line_qty"),
        db.CheckConstraint("qty_returned >= 0 AND qty_returned <= qty", name="ck_asset_custody_line_ret"),
        db.CheckConstraint("qty_damaged >= 0 AND qty_damaged <= qty_returned", name="ck_asset_custody_line_dmg"),
    )


class AssetCustodyReturn(db.Model):
    """One return event against a custody slip (partial returns allowed)."""
    __tablename__ = "asset_custody_returns"

    id = db.Column(db.Integer, primary_key=True)
    custody_id = db.Column(db.Integer, db.ForeignKey("asset_custody.id"), nullable=False, index=True)
    return_date = db.Column(db.Date, nullable=False)
    remarks = db.Column(db.Text, nullable=True)
    is_reversed = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    custody = db.relationship("AssetCustody", backref=db.backref("returns", order_by="AssetCustodyReturn.id"))
    creator = db.relationship("User", foreign_keys=[created_by])


class AssetCustodyReturnLine(db.Model):
    __tablename__ = "asset_custody_return_lines"

    id = db.Column(db.Integer, primary_key=True)
    return_id = db.Column(db.Integer, db.ForeignKey("asset_custody_returns.id", ondelete="CASCADE"),
                          nullable=False, index=True)
    custody_line_id = db.Column(db.Integer, db.ForeignKey("asset_custody_lines.id"), nullable=False)
    qty = db.Column(db.Numeric(14, 3), nullable=False)
    damaged = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    remark = db.Column(db.String(500), nullable=True)

    ret = db.relationship("AssetCustodyReturn", backref="lines")
    custody_line = db.relationship("AssetCustodyLine")

    __table_args__ = (db.CheckConstraint("qty > 0", name="ck_asset_custody_ret_line_qty"),)


class AssetMaintenance(db.Model):
    """
    Maintenance / repair of one batch quantity or one tagged unit held at a
    project. Open: AVAILABLE or DAMAGED → MAINTENANCE. Close: → AVAILABLE
    (repaired) or DAMAGED (beyond repair). Cost is information only — the
    vendor's PO / SRN / bill posts the expense.
    """
    __tablename__ = "asset_maintenance"

    id = db.Column(db.Integer, primary_key=True)
    maint_no = db.Column(db.String(30), nullable=False, unique=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False, index=True)
    asset_code = db.Column(db.String(50), db.ForeignKey("assets.asset_code"), nullable=False, index=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("asset_batches.id"), nullable=False)
    unit_id = db.Column(db.Integer, db.ForeignKey("asset_units.id"), nullable=True, index=True)
    owner_project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)
    qty = db.Column(db.Numeric(14, 3), nullable=False)
    from_bucket = db.Column(db.String(20), nullable=False)               # AVAILABLE | DAMAGED
    maint_type = db.Column(db.String(20), nullable=False)                 # PREVENTIVE | BREAKDOWN
    done_by = db.Column(db.String(10), nullable=False, default="IN_HOUSE")  # IN_HOUSE | VENDOR
    vendor_name = db.Column(db.String(200), nullable=True)
    order_ref = db.Column(db.String(100), nullable=True)                  # PO / SRN no. that pays for it
    start_date = db.Column(db.Date, nullable=False)
    problem = db.Column(db.Text, nullable=True)
    status = db.Column(db.String(20), nullable=False, default="OPEN")    # OPEN | CLOSED | CANCELLED
    end_date = db.Column(db.Date, nullable=True)
    outcome = db.Column(db.String(20), nullable=True)                     # REPAIRED | BEYOND_REPAIR
    work_done = db.Column(db.Text, nullable=True)
    downtime_hours = db.Column(db.Numeric(10, 2), nullable=True)
    cost = db.Column(db.Numeric(14, 2), nullable=True)
    next_service_due = db.Column(db.Date, nullable=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    closed_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    closed_at = db.Column(db.DateTime, nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    batch = db.relationship("AssetBatch", foreign_keys=[batch_id])
    unit = db.relationship("AssetUnit", foreign_keys=[unit_id])
    creator = db.relationship("User", foreign_keys=[created_by])

    __table_args__ = (
        db.CheckConstraint("qty > 0", name="ck_asset_maint_qty"),
        db.CheckConstraint("from_bucket IN ('AVAILABLE', 'DAMAGED')", name="ck_asset_maint_from"),
        db.CheckConstraint("maint_type IN ('PREVENTIVE', 'BREAKDOWN')", name="ck_asset_maint_type"),
        db.CheckConstraint("done_by IN ('IN_HOUSE', 'VENDOR')", name="ck_asset_maint_by"),
    )


class AssetDisposal(WorkflowColumns, db.Model):
    """
    Scrap / sale / write-off of a project's OWN assets. Approval path
    am_depreciation_disposal of the project. On final approval the quantity
    leaves the register (DISPOSAL) and the batch cost is posted:
    Dr disposal-loss CC (app setting) / Cr the Asset Code's CC.
    A disposal made from an approved loan write-off (source_incident_id) is
    accounting-only — the quantity already left at the incident.
    """
    __tablename__ = "asset_disposals"

    id = db.Column(db.Integer, primary_key=True)
    disposal_no = db.Column(db.String(30), nullable=False, unique=True)
    disposal_uuid = db.Column(db.String(36), nullable=False, unique=True, index=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False, index=True)
    disposal_date = db.Column(db.Date, nullable=False)
    disposal_type = db.Column(db.String(20), nullable=False)             # SCRAP | SALE | WRITE_OFF
    reason = db.Column(db.Text, nullable=True)
    buyer_name = db.Column(db.String(200), nullable=True)
    expected_proceeds = db.Column(db.Numeric(14, 2), nullable=True)
    source_incident_id = db.Column(db.Integer, db.ForeignKey("asset_loan_incidents.id"), nullable=True,
                                   index=True)
    total_value = db.Column(db.Numeric(14, 2), nullable=True)            # batch cost, set on approval

    incident = db.relationship("AssetLoanIncident", foreign_keys=[source_incident_id])

    __table_args__ = (
        db.CheckConstraint("disposal_type IN ('SCRAP', 'SALE', 'WRITE_OFF')", name="ck_asset_disposal_type"),
    )


class AssetDisposalLine(db.Model):
    __tablename__ = "asset_disposal_lines"

    id = db.Column(db.Integer, primary_key=True)
    disposal_id = db.Column(db.Integer, db.ForeignKey("asset_disposals.id", ondelete="CASCADE"), nullable=False,
                            index=True)
    asset_code = db.Column(db.String(50), db.ForeignKey("assets.asset_code"), nullable=False)
    batch_id = db.Column(db.Integer, db.ForeignKey("asset_batches.id"), nullable=False)
    unit_id = db.Column(db.Integer, db.ForeignKey("asset_units.id"), nullable=True)
    from_bucket = db.Column(db.String(20), nullable=True)                # AVAILABLE | DAMAGED; NULL = already out
    qty = db.Column(db.Numeric(14, 3), nullable=False)
    unit_cost = db.Column(db.Numeric(14, 2), nullable=True)
    amount = db.Column(db.Numeric(14, 2), nullable=True)
    remarks = db.Column(db.String(500), nullable=True)

    disposal = db.relationship("AssetDisposal", backref=db.backref("lines", order_by="AssetDisposalLine.id"))
    batch = db.relationship("AssetBatch", foreign_keys=[batch_id])
    unit = db.relationship("AssetUnit", foreign_keys=[unit_id])

    __table_args__ = (
        db.CheckConstraint("qty > 0", name="ck_asset_disposal_line_qty"),
        db.CheckConstraint("from_bucket IS NULL OR from_bucket IN ('AVAILABLE', 'DAMAGED')",
                           name="ck_asset_disposal_line_from"),
    )
