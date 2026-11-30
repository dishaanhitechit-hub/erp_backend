"""
Closing Stock model — stores period-end stock snapshots.

Each record captures the stock position (from stock_ledger) at a point in time,
typically at financial year end. Used for BS (Stock-in-Hand) and P&L
(Closing Stock adjustment).

APPLICATION CODE ONLY: The DBA must run the migration to create
closing_stock_master and closing_stock_item tables.
"""
from datetime import datetime
from app.extensions import db


class ClosingStockMaster(db.Model):
    __tablename__ = "closing_stock_master"

    id = db.Column(db.Integer, primary_key=True)
    closing_date = db.Column(db.Date, nullable=False)
    financial_year_id = db.Column(
        db.Integer, db.ForeignKey("financial_year.id"), nullable=False
    )
    project_code = db.Column(
        db.String(50), db.ForeignKey("projects.project_code"), nullable=False
    )
    description = db.Column(db.String(500), nullable=True)
    total_items = db.Column(db.Integer, default=0)
    total_value = db.Column(db.Numeric(16, 2), default=0)
    status = db.Column(
        db.String(20), default="Draft", nullable=False
    )  # Draft, Finalized

    created_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    finalized_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    finalized_at = db.Column(db.DateTime, nullable=True)

    financial_year = db.relationship("FinancialYear")
    project = db.relationship("Project")
    creator = db.relationship("User", foreign_keys=[created_by])
    finalizer = db.relationship("User", foreign_keys=[finalized_by])
    items = db.relationship(
        "ClosingStockItem", backref="master", cascade="all, delete-orphan",
        lazy="dynamic"
    )

    __table_args__ = (
        db.UniqueConstraint(
            "financial_year_id", "project_code",
            name="uq_closing_stock_fy_project"
        ),
        db.Index("ix_closing_stock_master_project", "project_code"),
        db.Index("ix_closing_stock_master_fy", "financial_year_id"),
    )

    def __repr__(self):
        return f"<ClosingStock FY={self.financial_year_id} project={self.project_code}>"


class ClosingStockItem(db.Model):
    __tablename__ = "closing_stock_item"

    id = db.Column(db.Integer, primary_key=True)
    closing_stock_id = db.Column(
        db.Integer,
        db.ForeignKey("closing_stock_master.id", ondelete="CASCADE"),
        nullable=False,
    )
    item_id = db.Column(db.Integer, nullable=False)
    item_code = db.Column(db.String(100), nullable=False)
    item_name = db.Column(db.String(300), nullable=True)
    unit = db.Column(db.String(50), nullable=True)
    cc_code = db.Column(db.String(50), nullable=True)
    cc_name = db.Column(db.String(200), nullable=True)
    location_id = db.Column(db.String(150), nullable=True)

    closing_qty = db.Column(db.Numeric(14, 3), nullable=False, default=0)
    wac_rate = db.Column(db.Numeric(14, 2), nullable=False, default=0)
    closing_value = db.Column(db.Numeric(14, 2), nullable=False, default=0)

    __table_args__ = (
        db.Index("ix_closing_stock_item_master", "closing_stock_id"),
    )

    def __repr__(self):
        return f"<ClosingStockItem {self.item_code} qty={self.closing_qty}>"
