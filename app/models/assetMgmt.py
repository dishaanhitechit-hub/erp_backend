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
