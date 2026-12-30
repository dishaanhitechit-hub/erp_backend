"""GSTR-1: which month's return each sale invoice is in + register the page

Only a new table and one feature page. No existing invoice is changed.

Revision ID: a6c9e3f1b7d4
Revises: f7a3d8e1c6b2
Create Date: 2026-12-30
"""
from alembic import op
import sqlalchemy as sa


revision = "a6c9e3f1b7d4"
down_revision = "f7a3d8e1c6b2"
branch_labels = None
depends_on = None

# pages of the same menu group, else any other finance page: the new page goes in their sub-module
_SIBLINGS = ("gst_reconciliation", "balance_sheet", "profit_loss", "cash_flow", "sale")


def upgrade():
    op.create_table(
        "gstr1_entries",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("sale_bill_id", sa.Integer(), sa.ForeignKey("sale_bill_master.id", ondelete="CASCADE"),
                  nullable=False, unique=True),
        sa.Column("month", sa.String(7), nullable=False),
        sa.Column("added_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("added_at", sa.DateTime(), nullable=True),
    )
    op.create_index("ix_gstr1_entries_month", "gstr1_entries", ["month"])

    conn = op.get_bind()
    if conn.execute(sa.text("SELECT 1 FROM feature_pages WHERE page_code = 'gstr_1'")).fetchone():
        return
    for code in _SIBLINGS:
        row = conn.execute(sa.text("SELECT submodule_id FROM feature_pages WHERE page_code = :c LIMIT 1"),
                           {"c": code}).fetchone()
        if row:
            conn.execute(sa.text(
                """INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
                VALUES (:sid, 'GSTR-1', 'gstr_1', '/finance-management/report/gst/gstr-1', TRUE, 100)"""
            ), {"sid": row[0]})
            return
    raise RuntimeError("No finance page found in feature_pages: cannot place the GSTR-1 page")


def downgrade():
    op.drop_index("ix_gstr1_entries_month", table_name="gstr1_entries")
    op.drop_table("gstr1_entries")
    # feature page kept on purpose: permissions may reference it
