"""Page guide (F1): guide_feedback table

Additive only. Stores "Was this helpful?" answers from the web guide panel.

Revision ID: e7b3c1a9d5f2
Revises: d2a6f8c3e1b7
"""
import sqlalchemy as sa
from alembic import op

revision = "e7b3c1a9d5f2"
down_revision = "d2a6f8c3e1b7"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "guide_feedback",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("guide_id", sa.String(80), nullable=False),
        sa.Column("route", sa.String(255), nullable=True),
        sa.Column("item", sa.String(200), nullable=True),
        sa.Column("helpful", sa.Boolean(), nullable=False),
        sa.Column("comment", sa.Text(), nullable=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_guide_feedback_guide_id", "guide_feedback", ["guide_id"])


def downgrade():
    op.drop_index("ix_guide_feedback_guide_id", table_name="guide_feedback")
    op.drop_table("guide_feedback")
