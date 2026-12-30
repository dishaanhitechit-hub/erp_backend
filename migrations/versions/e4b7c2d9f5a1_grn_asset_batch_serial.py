"""asset lines of a GRN: vendor batch / lot no. and serial numbers

Revision ID: e4b7c2d9f5a1
Revises: b9d2e5f8a3c6
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa


revision = "e4b7c2d9f5a1"
down_revision = "b9d2e5f8a3c6"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("grn_items", sa.Column("supplier_batch_no", sa.String(60), nullable=True))
    op.add_column("grn_items", sa.Column("unit_serials", sa.JSON(), nullable=True))
    op.add_column("asset_batches", sa.Column("supplier_batch_no", sa.String(60), nullable=True))


def downgrade():
    op.drop_column("asset_batches", "supplier_batch_no")
    op.drop_column("grn_items", "unit_serials")
    op.drop_column("grn_items", "supplier_batch_no")
