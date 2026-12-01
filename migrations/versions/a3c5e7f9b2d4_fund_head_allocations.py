"""split one receipt / payment across several fund heads (fund_head_allocations)

Revision ID: a3c5e7f9b2d4
Revises: f2b4d6e8a1c3
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa


revision = "a3c5e7f9b2d4"
down_revision = "f2b4d6e8a1c3"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fund_head_allocations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("receipt_id", sa.Integer(), sa.ForeignKey("sale_receipt_master.id", ondelete="CASCADE"), nullable=True),
        sa.Column("payment_id", sa.Integer(), sa.ForeignKey("bill_payment_receipt_master.id", ondelete="CASCADE"), nullable=True),
        sa.Column("head_id", sa.Integer(), sa.ForeignKey("fund_heads.id"), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("sl_no", sa.Integer(), nullable=False, server_default="1"),
        sa.CheckConstraint(
            "(CASE WHEN receipt_id IS NULL THEN 0 ELSE 1 END + CASE WHEN payment_id IS NULL THEN 0 ELSE 1 END) = 1",
            name="ck_fund_head_alloc_one_doc"),
        sa.CheckConstraint("amount > 0", name="ck_fund_head_alloc_amount"),
    )
    op.create_index("ix_fund_head_allocations_receipt_id", "fund_head_allocations", ["receipt_id"])
    op.create_index("ix_fund_head_allocations_payment_id", "fund_head_allocations", ["payment_id"])
    op.create_index("ix_fund_head_allocations_head_id", "fund_head_allocations", ["head_id"])


def downgrade():
    op.drop_index("ix_fund_head_allocations_head_id", table_name="fund_head_allocations")
    op.drop_index("ix_fund_head_allocations_payment_id", table_name="fund_head_allocations")
    op.drop_index("ix_fund_head_allocations_receipt_id", table_name="fund_head_allocations")
    op.drop_table("fund_head_allocations")
