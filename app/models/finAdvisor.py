"""
Financial Advisor.

fin_alerts    one row per risk a rule found. It lives on between runs: open -> acknowledged -> resolved.
fin_insights  saved results: kind "scan" (one row, the lists behind the advisor page, rewritten by every run)
              and kind "advice" (one row per AI analysis, kept as history).
"""
from datetime import datetime

from app.extensions import db


class FinAlert(db.Model):
    __tablename__ = "fin_alerts"
    __table_args__ = (db.UniqueConstraint("rule", "key", name="uq_fin_alert"),
                      db.Index("ix_fin_alert_status", "status", "severity"))

    id           = db.Column(db.Integer, primary_key=True)
    rule         = db.Column(db.String(40), nullable=False)
    key          = db.Column(db.String(160), nullable=False)          # what it is about; the same risk keeps its row
    severity     = db.Column(db.String(10), nullable=False)           # critical | high | medium
    title        = db.Column(db.String(300), nullable=False)
    reason       = db.Column(db.Text, nullable=False)
    action       = db.Column(db.Text, nullable=True)                  # what the rule suggests to do
    project_code = db.Column(db.String(50), nullable=True, index=True)  # NULL = the whole company
    amount       = db.Column(db.Numeric(16, 2), nullable=False, default=0)
    confidence   = db.Column(db.Integer, nullable=False)              # 0-100: how sure the rule is
    refs         = db.Column(db.JSON, nullable=False, default=list)   # [{docType, docId, no, date, amount}]
    event_date   = db.Column(db.Date, nullable=True)                  # set when it is about something that happened
    status       = db.Column(db.String(15), nullable=False, default="open")
    first_seen   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    last_seen    = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    closed_by    = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)  # acknowledged / resolved by
    closed_at    = db.Column(db.DateTime, nullable=True)
    closed_severity = db.Column(db.String(10), nullable=True)         # as it was then: worse later opens it again
    closed_amount   = db.Column(db.Numeric(16, 2), nullable=True)
    history      = db.Column(db.JSON, nullable=False, default=list)   # [{at, by, action, note}]


class FinInsight(db.Model):
    __tablename__ = "fin_insights"

    id         = db.Column(db.Integer, primary_key=True)
    kind       = db.Column(db.String(20), nullable=False, index=True)
    input_hash = db.Column(db.String(64), nullable=False)             # of the data it was made from
    payload    = db.Column(db.JSON, nullable=False)
    model      = db.Column(db.String(80), nullable=True)
    tokens     = db.Column(db.Integer, nullable=False, default=0)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    checked_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)  # last time the data was still the same
