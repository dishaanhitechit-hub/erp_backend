"""Cash Flow: figures typed by people on the Manual Input tab

Only a new table.

Revision ID: c2f8a4d6e9b1
Revises: a6c9e3f1b7d4
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa


revision = "c2f8a4d6e9b1"
down_revision = "a6c9e3f1b7d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "cash_flow_inputs",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("scope", sa.String(50), nullable=False),
        sa.Column("month", sa.String(7), nullable=False),
        sa.Column("week_no", sa.Integer(), nullable=False),
        sa.Column("field", sa.String(10), nullable=False),
        sa.Column("amount", sa.Numeric(16, 2), nullable=False),
        sa.Column("updated_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("scope", "month", "week_no", "field", name="uq_cash_flow_input"),
    )


def downgrade():
    op.drop_table("cash_flow_inputs")
