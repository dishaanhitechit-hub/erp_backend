"""stock items: every receipt is a batch with its own rate

Only new tables and one empty column. Nothing already posted is changed: stock
received before this has no batch and is issued first, at its average rate.

Revision ID: f7a3d8e1c6b2
Revises: e4b7c2d9f5a1
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa


revision = "f7a3d8e1c6b2"
down_revision = "e4b7c2d9f5a1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "stock_batches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("batch_no", sa.String(30), nullable=False, unique=True),
        sa.Column("stock_entry_id", sa.Integer(), sa.ForeignKey("stock_ledger.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("item_id", sa.Integer(), nullable=False),
        sa.Column("item_code", sa.String(100)),
        sa.Column("project_code", sa.String(50), sa.ForeignKey("projects.project_code")),
        sa.Column("location_id", sa.String(150)),
        sa.Column("receipt_date", sa.Date(), nullable=False),
        sa.Column("supplier_batch_no", sa.String(60)),
        sa.Column("order_item_id", sa.Integer()),
        sa.Column("grn_id", sa.Integer()),
        sa.Column("grn_item_id", sa.Integer()),
        sa.Column("qty_received", sa.Numeric(14, 3), nullable=False),
        sa.Column("rate", sa.Numeric(14, 2), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("is_reversed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_at", sa.DateTime()),
    )
    op.create_index("ix_stock_batch_position", "stock_batches", ["project_code", "item_id", "location_id"])
    op.create_index("ix_stock_batch_grn_item", "stock_batches", ["grn_item_id"])
    op.create_table(
        "stock_batch_issues",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("batch_id", sa.Integer(), sa.ForeignKey("stock_batches.id"), nullable=False),
        sa.Column("stock_entry_id", sa.Integer(), sa.ForeignKey("stock_ledger.id", ondelete="CASCADE"),
                  nullable=False),
        sa.Column("qty", sa.Numeric(14, 3), nullable=False),
        sa.Column("amount", sa.Numeric(14, 2), nullable=False),
        sa.Column("is_reversed", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.CheckConstraint("qty > 0", name="ck_stock_batch_issue_qty"),
    )
    op.create_index("ix_stock_batch_issues_batch_id", "stock_batch_issues", ["batch_id"])
    op.create_index("ix_stock_batch_issues_stock_entry_id", "stock_batch_issues", ["stock_entry_id"])
    op.add_column("gin_items", sa.Column(
        "stock_batch_id", sa.Integer(),
        sa.ForeignKey("stock_batches.id", ondelete="SET NULL", name="fk_gin_items_stock_batch"), nullable=True))


def downgrade():
    op.drop_column("gin_items", "stock_batch_id")
    op.drop_table("stock_batch_issues")
    op.drop_table("stock_batches")
