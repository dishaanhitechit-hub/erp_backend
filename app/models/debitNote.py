from app.extensions import db
from datetime import datetime


class DebitNoteMaster(db.Model):
    __tablename__ = "debit_note_master"
    # DB/<project>/01: one number once per project (older plain numbers are left out)
    __table_args__ = (db.Index("ix_debit_note_project_no", "project_code", "debit_note_no"),
                      db.Index("ux_debit_note_project_no", "project_code", "debit_note_no", unique=True,
                               postgresql_where=db.text("substr(debit_note_no, 1, 3) = 'DB/'"), sqlite_where=db.text("substr(debit_note_no, 1, 3) = 'DB/'")),)

    id              = db.Column(db.Integer, primary_key=True)
    debit_note_no   = db.Column(db.String(50), nullable=False)
    debit_note_uuid = db.Column(db.String(36), unique=True, nullable=True, index=True)

    entry_date   = db.Column(db.Date, nullable=False)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False)

    # the purchase invoice the note is made on. brr_id: notes made before 01-01-2027
    purchase_bill_id = db.Column(db.Integer, db.ForeignKey("purchase_bill_master.id"), nullable=True, index=True)
    brr_id      = db.Column(db.Integer, db.ForeignKey("brr_master.id"), nullable=True)

    vendor_id   = db.Column(db.Integer, db.ForeignKey("vendors.id"), nullable=True)

    credit_note_no   = db.Column(db.String(200), nullable=True)
    credit_note_date = db.Column(db.Date,        nullable=True)

    basic_amount = db.Column(db.Numeric(14, 2), default=0)
    gst_amount   = db.Column(db.Numeric(14, 2), default=0)
    total_amount = db.Column(db.Numeric(14, 2), default=0)

    remarks = db.Column(db.Text, nullable=True)
    attachment = db.Column(db.Text, nullable=True)   # one document, not required

    workflow_status = db.Column(db.String(30), default="Draft")
    status          = db.Column(db.String(30), default="Active")
    current_level   = db.Column(db.Integer,   default=0)
    locked          = db.Column(db.Boolean,   default=False)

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

    project   = db.relationship("Project",      backref="debit_notes")
    brr       = db.relationship("BrrMaster",    foreign_keys=[brr_id])
    purchase_bill = db.relationship("PurchaseBillMaster", foreign_keys=[purchase_bill_id])
    vendor    = db.relationship("Vendor",       foreign_keys=[vendor_id])
    items     = db.relationship("DebitNoteItem", backref="debit_note", cascade="all,delete-orphan", order_by="DebitNoteItem.sl_no")
    gst_lines = db.relationship("DebitNoteGst",  backref="debit_note", cascade="all,delete-orphan", order_by="DebitNoteGst.id")
    creator   = db.relationship("User", foreign_keys=[created_by])
    updater   = db.relationship("User", foreign_keys=[updated_by])
    submitter = db.relationship("User", foreign_keys=[submitted_by])
    approver  = db.relationship("User", foreign_keys=[approved_by])
    rejector  = db.relationship("User", foreign_keys=[rejected_by])


class DebitNoteItem(db.Model):
    __tablename__ = "debit_note_items"

    id            = db.Column(db.Integer, primary_key=True)
    debit_note_id = db.Column(db.Integer, db.ForeignKey("debit_note_master.id"), nullable=False)

    sl_no        = db.Column(db.Integer,        nullable=False)
    cc_code      = db.Column(db.String(50),     nullable=True)   # account in CC master the amount goes back to
    cc_name      = db.Column(db.String(200),    nullable=True)
    reason_code  = db.Column(db.String(20),     nullable=True)   # why: DN-01 … (finance/invoices/reasons.py)
    reason       = db.Column(db.String(200),    nullable=True)
    description  = db.Column(db.Text,           nullable=True)
    basic_amount = db.Column(db.Numeric(14, 2), default=0)
    gst_percent  = db.Column(db.Numeric(5, 2),  default=0)
    total_amount = db.Column(db.Numeric(14, 2), default=0)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)


class DebitNoteGst(db.Model):
    __tablename__ = "debit_note_gst"

    id            = db.Column(db.Integer, primary_key=True)
    debit_note_id = db.Column(db.Integer, db.ForeignKey("debit_note_master.id"), nullable=False)

    gst_type    = db.Column(db.String(10),    nullable=False)   # IGST / CGST / SGST
    cc_code     = db.Column(db.String(50),    nullable=True)
    cc_name     = db.Column(db.String(200),   nullable=True)
    percent     = db.Column(db.Numeric(5, 2),  default=0)
    gst_amount  = db.Column(db.Numeric(14, 2), default=0)
    is_selected = db.Column(db.Boolean,        default=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
