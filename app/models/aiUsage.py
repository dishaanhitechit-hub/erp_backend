"""
Records of the AI layer (app/modules/ai).

ai_usage        one row per AI request: who, for what, tokens, cost, result
ai_answers      saved answers, so that the same question or file is not paid for twice
ai_suggestions  audit: what was proposed to a user, and what the user made of it
"""
import uuid
from datetime import datetime

from app.extensions import db


def _uuid():
    return str(uuid.uuid4())


class AiUsage(db.Model):
    __tablename__ = "ai_usage"
    __table_args__ = (db.Index("ix_ai_usage_user_feature_at", "user_id", "feature", "created_at"),
                      db.Index("ix_ai_usage_created_at", "created_at"))

    id            = db.Column(db.Integer, primary_key=True)
    request_id    = db.Column(db.String(36), nullable=True, unique=True, default=_uuid)
    user_id       = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    company_id    = db.Column(db.Integer, db.ForeignKey("companies.id", ondelete="SET NULL"), nullable=True)
    project_code  = db.Column(db.String(50), nullable=True)
    module        = db.Column(db.String(50), nullable=True)
    feature       = db.Column(db.String(50), nullable=False)
    provider      = db.Column(db.String(20), nullable=True)
    model         = db.Column(db.String(80), nullable=False)
    input_tokens  = db.Column(db.Integer, nullable=False, default=0)      # all input, the cached part included
    cached_tokens = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    output_tokens = db.Column(db.Integer, nullable=False, default=0)
    pages         = db.Column(db.Integer, nullable=True)                  # of a document reader that is billed per page
    cost_inr      = db.Column(db.Numeric(14, 6), nullable=True)           # NULL: the price of the model is not known
    status        = db.Column(db.String(10), nullable=False, default="ok", server_default="ok")  # ok | failed | saved
    error         = db.Column(db.String(300), nullable=True)
    provider_ref  = db.Column(db.String(80), nullable=True)               # the provider's own id of the request
    duration_ms   = db.Column(db.Integer, nullable=True)
    created_at    = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)


class AiAnswer(db.Model):
    __tablename__ = "ai_answers"

    key        = db.Column(db.String(64), primary_key=True)               # hash of content + prompt + model
    feature    = db.Column(db.String(50), nullable=False)
    model      = db.Column(db.String(80), nullable=False)
    payload    = db.Column(db.JSON, nullable=False)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    expires_at = db.Column(db.DateTime, nullable=False, index=True)


class AiSuggestion(db.Model):
    __tablename__ = "ai_suggestions"
    __table_args__ = (db.Index("ix_ai_suggestions_module_at", "module", "created_at"),)

    id           = db.Column(db.Integer, primary_key=True)
    uuid         = db.Column(db.String(36), nullable=False, unique=True, default=_uuid)
    usage_id     = db.Column(db.Integer, db.ForeignKey("ai_usage.id", ondelete="SET NULL"), nullable=True)
    user_id      = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    module       = db.Column(db.String(50), nullable=False)
    project_code = db.Column(db.String(50), nullable=True, index=True)
    file_name    = db.Column(db.String(200), nullable=True)
    file_hash    = db.Column(db.String(64), nullable=True, index=True)
    document     = db.Column(db.JSON, nullable=False)                     # what was read, with the confidence
    proposal     = db.Column(db.JSON, nullable=False)                     # what was proposed for the form
    decision     = db.Column(db.String(10), nullable=False, default="open")  # open | accepted | corrected | discarded
    saved        = db.Column(db.JSON, nullable=True)                      # what the user saved
    changes      = db.Column(db.JSON, nullable=True)                      # [{field, proposed, saved}]
    party_id     = db.Column(db.Integer, nullable=True, index=True)       # vendor of the saved document
    record_type  = db.Column(db.String(30), nullable=True)
    record_id    = db.Column(db.Integer, nullable=True)
    record_no    = db.Column(db.String(50), nullable=True)
    created_at   = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    decided_at   = db.Column(db.DateTime, nullable=True)
