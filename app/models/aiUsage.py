"""One row per answered AI call: who used it and how many tokens it took (the tokens are what is billed)."""
from datetime import datetime

from app.extensions import db


class AiUsage(db.Model):
    __tablename__ = "ai_usage"
    __table_args__ = (db.Index("ix_ai_usage_user_feature_at", "user_id", "feature", "created_at"),)

    id            = db.Column(db.Integer, primary_key=True)
    user_id       = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    feature       = db.Column(db.String(50), nullable=False)
    model         = db.Column(db.String(80), nullable=False)
    input_tokens  = db.Column(db.Integer, nullable=False, default=0)
    output_tokens = db.Column(db.Integer, nullable=False, default=0)
    created_at    = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
