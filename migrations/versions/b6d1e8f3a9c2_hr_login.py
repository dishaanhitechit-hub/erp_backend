"""HR login: HR and Payroll ticks on the user, who changed them, and who raised a vacancy or notice

Revision ID: b6d1e8f3a9c2
Revises: a4f7c2e9d5b1
Create Date: 2026-12-28
"""
from alembic import op
import sqlalchemy as sa

revision = "b6d1e8f3a9c2"
down_revision = "a4f7c2e9d5b1"
branch_labels = None
depends_on = None

L = "hr_access_log"


def upgrade():
    for c in ("hr_access", "hr_payroll"):
        op.add_column("users", sa.Column(c, sa.Boolean(), nullable=False, server_default=sa.false()))
    op.create_table(
        L,
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("hr_access", sa.Boolean(), nullable=False),
        sa.Column("hr_payroll", sa.Boolean(), nullable=False),
        sa.Column("changed_by", sa.Integer(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("changed_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_hr_access_log_user_id", L, ["user_id"])
    for t in ("job_openings", "hr_notices"):
        op.add_column(t, sa.Column("raised_by", sa.Integer(), sa.ForeignKey("users.id", name=f"fk_{t}_raised_by", ondelete="SET NULL")))


def downgrade():
    for t in ("hr_notices", "job_openings"):
        op.drop_column(t, "raised_by")
    op.drop_table(L)
    for c in ("hr_payroll", "hr_access"):
        op.drop_column("users", c)
