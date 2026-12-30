# app/models/cashFlow.py
"""Saved weekly date ranges for the Cash Flow page.

One row per (scope, month, week). scope = "ALL" for the company view, or a
project_code for one project. A month with no rows uses the company ranges
(for a project) and then the default split: 1–7, 8–14, 15–21, 22–28, 29–end.
"""
from datetime import datetime

from app.extensions import db


class CashFlowWeek(db.Model):
    __tablename__ = "cash_flow_weeks"
    __table_args__ = (
        db.UniqueConstraint("scope", "month", "week_no", name="uq_cash_flow_week"),
    )

    id         = db.Column(db.Integer, primary_key=True)
    scope      = db.Column(db.String(50), nullable=False, index=True)   # "ALL" or project_code
    month      = db.Column(db.String(7), nullable=False)                 # "YYYY-MM"
    week_no    = db.Column(db.Integer, nullable=False)                   # 1..5
    start_date = db.Column(db.Date, nullable=False)
    end_date   = db.Column(db.Date, nullable=False)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)


class CashFlowInput(db.Model):
    """A figure typed by a person on the Manual Input tab. No row = the system's figure is used."""
    __tablename__ = "cash_flow_inputs"
    __table_args__ = (
        db.UniqueConstraint("scope", "month", "week_no", "field", name="uq_cash_flow_input"),
    )

    id         = db.Column(db.Integer, primary_key=True)
    scope      = db.Column(db.String(50), nullable=False)    # "ALL" or project_code
    month      = db.Column(db.String(7), nullable=False)     # "YYYY-MM"
    week_no    = db.Column(db.Integer, nullable=False)       # 1..5
    field      = db.Column(db.String(10), nullable=False)    # inflow / received / outflow / paid
    amount     = db.Column(db.Numeric(16, 2), nullable=False)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
