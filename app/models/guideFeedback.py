# app/models/guideFeedback.py
"""
Page guide feedback (F1 guide panel, web).

One row each time someone answers "Was this helpful?" on a guide section or
an FAQ. Used to see which guides need more work. Append-only.
"""

from app.extensions import db


class GuideFeedback(db.Model):
    __tablename__ = "guide_feedback"

    id = db.Column(db.Integer, primary_key=True)
    guide_id = db.Column(db.String(80), nullable=False, index=True)   # e.g. "purchase.indent", "_common"
    route = db.Column(db.String(255), nullable=True)                   # page basePath / pathname
    item = db.Column(db.String(200), nullable=True)                    # tab or FAQ question key
    helpful = db.Column(db.Boolean, nullable=False)
    comment = db.Column(db.Text, nullable=True)                        # what was missing (optional)

    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, server_default=db.func.now())
