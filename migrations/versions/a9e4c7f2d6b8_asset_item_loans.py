"""Item loans on the inter-project loan GIN

Additive. A loan line / return line may now be an Item master line (no batch):
  asset_loan_lines        asset_code, batch_id → nullable; + item_id, item_code,
                          stock_location, rate; CHECK one kind or the other
  asset_loan_return_lines batch_id → nullable; + stock_location; mode may be ITEM
  asset_receipt_lines     + stock_location
Existing rows are all asset lines and satisfy the new checks.

Revision ID: a9e4c7f2d6b8
Revises: f4c2a8e6b1d3
"""
import sqlalchemy as sa
from alembic import op

revision = "a9e4c7f2d6b8"
down_revision = "f4c2a8e6b1d3"
branch_labels = None
depends_on = None


def _cols(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _checks(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_check_constraints(table)}


def upgrade():
    have = _cols("asset_loan_lines")
    op.alter_column("asset_loan_lines", "asset_code", existing_type=sa.String(50), nullable=True)
    op.alter_column("asset_loan_lines", "batch_id", existing_type=sa.Integer(), nullable=True)
    if "item_id" not in have:
        op.add_column("asset_loan_lines", sa.Column("item_id", sa.Integer(), sa.ForeignKey("items.id"), nullable=True))
    if "item_code" not in have:
        op.add_column("asset_loan_lines", sa.Column("item_code", sa.String(100), nullable=True))
    if "stock_location" not in have:
        op.add_column("asset_loan_lines", sa.Column("stock_location", sa.String(150), nullable=True))
    if "rate" not in have:
        op.add_column("asset_loan_lines", sa.Column("rate", sa.Numeric(14, 4), nullable=True))
    if "ck_asset_loan_line_kind" not in _checks("asset_loan_lines"):
        op.create_check_constraint(
            "ck_asset_loan_line_kind", "asset_loan_lines",
            "(batch_id IS NOT NULL AND asset_code IS NOT NULL AND item_id IS NULL) "
            "OR (item_id IS NOT NULL AND batch_id IS NULL AND unit_id IS NULL)")

    op.alter_column("asset_loan_return_lines", "batch_id", existing_type=sa.Integer(), nullable=True)
    if "stock_location" not in _cols("asset_loan_return_lines"):
        op.add_column("asset_loan_return_lines", sa.Column("stock_location", sa.String(150), nullable=True))
    if "ck_asset_return_line_mode" in _checks("asset_loan_return_lines"):
        op.drop_constraint("ck_asset_return_line_mode", "asset_loan_return_lines", type_="check")
    op.create_check_constraint("ck_asset_return_line_mode", "asset_loan_return_lines",
                               "mode IN ('ORIGINAL', 'EQUIVALENT', 'ITEM')")

    if "stock_location" not in _cols("asset_receipt_lines"):
        op.add_column("asset_receipt_lines", sa.Column("stock_location", sa.String(150), nullable=True))


def downgrade():
    # Only safe while no item loans exist (asset columns become NOT NULL again).
    op.drop_column("asset_receipt_lines", "stock_location")
    op.drop_constraint("ck_asset_return_line_mode", "asset_loan_return_lines", type_="check")
    op.create_check_constraint("ck_asset_return_line_mode", "asset_loan_return_lines",
                               "mode IN ('ORIGINAL', 'EQUIVALENT')")
    op.drop_column("asset_loan_return_lines", "stock_location")
    op.alter_column("asset_loan_return_lines", "batch_id", existing_type=sa.Integer(), nullable=False)
    op.drop_constraint("ck_asset_loan_line_kind", "asset_loan_lines", type_="check")
    for c in ("rate", "stock_location", "item_code", "item_id"):
        op.drop_column("asset_loan_lines", c)
    op.alter_column("asset_loan_lines", "batch_id", existing_type=sa.Integer(), nullable=False)
    op.alter_column("asset_loan_lines", "asset_code", existing_type=sa.String(50), nullable=False)
