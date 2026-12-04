# models/vendor.py
# Updated ORM:
# vendor_category will be fetched from CategoryMaster table

from app.extensions import db
from datetime import datetime
import uuid as _uuid


class VendorProject(db.Model):
    __tablename__ = "vendor_project"
    __table_args__ = (
        db.UniqueConstraint("vendor_id", "project_id", name="uq_vendor_project"),
    )

    id         = db.Column(db.Integer, primary_key=True)
    vendor_id  = db.Column(db.Integer, db.ForeignKey("vendors.id", ondelete="CASCADE"), nullable=False)
    project_id = db.Column(db.Integer, db.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    project = db.relationship("Project", foreign_keys=[project_id])


class Vendor(db.Model):
    __tablename__ = "vendors"

    # =====================================
    # PRIMARY INFO
    # =====================================

    id = db.Column(
        db.Integer,
        primary_key=True
    )

    ledger_code = db.Column(
        db.String(50),
        unique=True,
        nullable=False
    )  # Auto Generated

    vendor_uuid = db.Column(
        db.String(36),
        unique=True,
        nullable=True,
        index=True,
        default=lambda: str(_uuid.uuid4())
    )

    ledger_name = db.Column(
        db.String(200),
        nullable=False
    )

    registered_address = db.Column(
        db.Text,
        nullable=True
    )

    corporate_address = db.Column(
        db.Text,
        nullable=True
    )
    is_debtor = db.Column(
        db.Boolean, default=False,nullable=True
    )
    # =====================================
    # VENDOR CATEGORY FROM CATEGORY MASTER
    # =====================================

    category_code = db.Column(
        db.String(50),
        db.ForeignKey("category_master.fixed_code"),
        nullable=True
    )

    # =====================================
    # TAX DETAILS
    # =====================================

    pan = db.Column(
        db.String(20),
        nullable=True
    )

    gstin = db.Column(
        db.String(30),
        nullable=True
    )

    state_code = db.Column(
        db.String(20),
        nullable=True
    )

    state_name = db.Column(
        db.String(100),
        nullable=True
    )

    # =====================================
    # CONTACT DETAILS
    # =====================================

    primary_contact_person = db.Column(
        db.String(150),
        nullable=True
    )

    primary_contact_number = db.Column(
        db.String(20),
        nullable=True
    )

    designation = db.Column(
        db.String(100),
        nullable=True
    )

    whatsapp_number = db.Column(
        db.String(20),
        nullable=True
    )

    email = db.Column(
        db.String(150),
        nullable=True
    )

    # =====================================
    # BANK DETAILS
    # =====================================

    bank_account_number = db.Column(
        db.String(100),
        nullable=True
    )

    bank_name = db.Column(
        db.String(150),
        nullable=True
    )

    branch_name = db.Column(
        db.String(150),
        nullable=True
    )

    ifsc_code = db.Column(
        db.String(50),
        nullable=True
    )

    # UPI ID (VPA) for bank payouts by UPI — not used until ICICI enables UPI payouts
    upi_id = db.Column(db.String(100), nullable=True)

    # Set automatically whenever the account number / IFSC / UPI ID changes (see the
    # listener at the end of this file). Bank payouts to this vendor are held for a while
    # after a change — the usual fraud path is "change the vendor's account, then pay".
    bank_details_changed_at = db.Column(db.DateTime, nullable=True)


    # =====================================
    # RELATIONSHIP
    # =====================================

    vendor_category = db.relationship(
        "CategoryMaster",
        primaryjoin="Vendor.category_code == CategoryMaster.fixed_code",
        foreign_keys=[category_code],
        backref="vendors",
        lazy=True
    )

    # =====================================
    # FILE STORAGE
    # Store only filename
    # Example:
    # pan_xxx.pdf
    # trade_xxx.jpg
    # =====================================

    trade_licence_file = db.Column(
        db.String(300),
        nullable=True
    )

    pan_file = db.Column(
        db.String(300),
        nullable=True
    )

    gstn_file = db.Column(
        db.String(300),
        nullable=True
    )

    bank_details_file = db.Column(
        db.String(300),
        nullable=True
    )

    # =====================================
    # SUPPLIER INFO
    # =====================================

    supplier_id = db.Column(
        db.Integer,
        db.ForeignKey("suppliers.id", ondelete="SET NULL"),
        nullable=True
    )  # primary linked supplier (for sync reference)

    supplier_types = db.Column(db.JSON, nullable=True)        # ["materials", "work_force"]
    nature_of_service = db.Column(db.JSON, nullable=True)
    service_description = db.Column(db.Text, nullable=True)

    linked_supplier = db.relationship(
        "Supplier",
        foreign_keys=[supplier_id],
        backref="primary_vendors",
        lazy=True
    )

    projects = db.relationship(
        "VendorProject",
        backref="vendor",
        cascade="all, delete-orphan",
        lazy="select",
        order_by="VendorProject.id",
    )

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
        db.ForeignKey("users.id"),
        nullable=True
    )

    created_by_user = db.relationship(
        "User",
        backref="created_vendors",
        lazy=True
    )
    # =====================================
    # STRING REPRESENTATION
    # =====================================

    def __repr__(self):
        return f"<Vendor {self.ledger_code} - {self.ledger_name}>"


# ── keep Vendor.bank_details_changed_at in step with every write path ────────────
_BANK_FIELDS = ("bank_account_number", "ifsc_code", "upi_id")


@db.event.listens_for(Vendor, "before_update")
def _stamp_bank_details_change(mapper, connection, target):
    from sqlalchemy import inspect as _inspect
    state = _inspect(target)
    for name in _BANK_FIELDS:
        hist = state.attrs[name].history
        if hist.has_changes():
            old = (hist.deleted[0] if hist.deleted else None) or ""
            new = getattr(target, name) or ""
            if str(old).strip().upper() != str(new).strip().upper():
                target.bank_details_changed_at = datetime.utcnow()
                return
