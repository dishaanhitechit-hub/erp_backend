"""MIS Calendar: events, meetings and notices

Revision ID: b7d21f4e90a3
Revises: c58da46de48c
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "b7d21f4e90a3"
down_revision = "c58da46de48c"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "mis_calendar_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(10), nullable=False),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("details", sa.Text()),
        sa.Column("place", sa.String(200)),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("start_time", sa.Time()),
        sa.Column("end_time", sa.Time()),
        sa.Column("rule", sa.JSON()),
        sa.Column("repeat_until", sa.Date()),
        sa.Column("max_count", sa.Integer()),
        sa.Column("skipped", sa.JSON()),
        sa.Column("audience", sa.String(10), nullable=False),
        sa.Column("project_id", sa.Integer(), sa.ForeignKey("projects.id")),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=False),
        sa.Column("is_cancelled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
    )
    for c in ("start_date", "project_id", "created_by"):
        op.create_index(f"ix_mis_calendar_entries_{c}", "mis_calendar_entries", [c])
    op.create_table(
        "mis_calendar_guests",
        sa.Column("entry_id", sa.Integer(), sa.ForeignKey("mis_calendar_entries.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
    )
    op.create_index("ix_mis_calendar_guests_user_id", "mis_calendar_guests", ["user_id"])


def downgrade():
    op.drop_table("mis_calendar_guests")
    op.drop_table("mis_calendar_entries")
