"""fund heads: share a root head with chosen bank / cash accounts; drag & drop order

Revision ID: e1a7c3d5f9b2
Revises: d9f3b5a7c2e4
Create Date: 2026-12-01
"""
from alembic import op
import sqlalchemy as sa


revision = "e1a7c3d5f9b2"
down_revision = "d9f3b5a7c2e4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "fund_head_shares",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("head_id", sa.Integer(), sa.ForeignKey("fund_heads.id", ondelete="CASCADE"), nullable=False),
        sa.Column("bank_cash_id", sa.Integer(), sa.ForeignKey("bank_cash.id", ondelete="CASCADE"), nullable=False),
        sa.Column("created_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("head_id", "bank_cash_id", name="uq_fund_head_share"),
    )
    op.create_index("ix_fund_head_shares_head_id", "fund_head_shares", ["head_id"])
    op.add_column("fund_heads", sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"))
    # keep today's alphabetical order as the starting position
    op.execute("""
        UPDATE fund_heads h SET sort_order = o.rn
          FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY parent_id, bank_cash_id, is_shared
                                              ORDER BY LOWER(head_name), id) AS rn FROM fund_heads) o
         WHERE o.id = h.id
    """)


def downgrade():
    op.drop_column("fund_heads", "sort_order")
    op.drop_index("ix_fund_head_shares_head_id", table_name="fund_head_shares")
    op.drop_table("fund_head_shares")
