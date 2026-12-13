"""indexes for the history suggestions (/suggestions)

Revision ID: f3a1c9d7e2b4
Revises: e7c3f1a9b250
Create Date: 2026-12-13

Item-wise / line-wise look-ups ("last 10 orders of this item", "GRNs on this
order line", "bills on this GRN line", "entries on this cost code") had no
index on the line tables. Built CONCURRENTLY so live tables stay writable.
Read-only feature: no data changes.
"""
from alembic import op

revision = "f3a1c9d7e2b4"
down_revision = "e7c3f1a9b250"
branch_labels = None
depends_on = None

INDEXES = [
    ("ix_order_items_item_code", "order_items", "item_code"),
    ("ix_order_master_vendor_id", "order_master", "vendor_id"),
    ("ix_pw_order_items_item_code", "pw_order_items", "item_code"),
    ("ix_indent_items_item_code", "indent_items", "item_code"),
    ("ix_grn_items_order_item_id", "grn_items", "order_item_id"),
    ("ix_srn_items_pw_order_item_id", "srn_items", "pw_order_item_id"),
    ("ix_brb_items_grn_item_id", "brb_items", "grn_item_id"),
    ("ix_brb_items_srn_item_id", "brb_items", "srn_item_id"),
    ("ix_bvs_items_grn_item_id", "bvs_items", "grn_item_id"),
    ("ix_bss_items_srn_item_id", "bss_items", "srn_item_id"),
    ("ix_og_sale_order_items_item_code", "og_sale_order_items", "item_code"),
    ("ix_billing_master_og_sale_order_id", "billing_master", "og_sale_order_id"),
    ("ix_petty_cash_docket_voucher_detail_cc_code", "petty_cash_docket_voucher_detail", "cc_code"),
    ("ix_payment_voucher_items_cc_code", "payment_voucher_items", "cc_code"),
    ("ix_payment_voucher_master_vendor_id", "payment_voucher_master", "vendor_id"),
    ("ix_purchase_bill_items_cc_code", "purchase_bill_items", "cc_code"),
    ("ix_journal_entry_lines_cc_id", "journal_entry_lines", "cc_id"),
    ("ix_brr_master_vendor_id", "brr_master", "vendor_id"),
    ("ix_stock_item_code_date", "stock_ledger", "item_code, transaction_date"),
]


def upgrade():
    with op.get_context().autocommit_block():
        for name, table, cols in INDEXES:
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({cols})")


def downgrade():
    with op.get_context().autocommit_block():
        for name, _table, _cols in INDEXES:
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
