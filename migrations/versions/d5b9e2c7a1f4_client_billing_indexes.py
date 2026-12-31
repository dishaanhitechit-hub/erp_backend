"""client billing and approval history: indexes on the links read on every screen

A bill reads its lines by billing_id, the invoice picker reads invoices by certified bill, and every
document reads its approval history by record. Without an index each of these scans the whole table.

Built CONCURRENTLY so the tables stay writable meanwhile. No data is changed.

Revision ID: d5b9e2c7a1f4
Revises: c2f8a4d6e9b1
Create Date: 2026-12-31
"""
from alembic import op


revision = "d5b9e2c7a1f4"
down_revision = "c2f8a4d6e9b1"
branch_labels = None
depends_on = None


# (index name, table, columns)
INDEXES = [
    ("ix_billing_items_billing_id", "billing_items", "billing_id"),
    ("ix_billing_boq_items_billing_id", "billing_boq_items", "billing_id"),
    ("ix_og_sale_order_items_order", "og_sale_order_items", "og_sale_order_id"),
    ("ix_og_sale_order_boq_items_order", "og_sale_order_boq_items", "og_sale_order_id"),
    ("ix_sale_bill_sources_certified", "sale_bill_sources", "certified_bill_id"),
    ("ix_sale_bill_sources_sale_bill", "sale_bill_sources", "sale_bill_id"),
    ("ix_sale_bill_items_source", "sale_bill_items", "source_id"),
    ("ix_sale_bill_items_sale_bill", "sale_bill_items", "sale_bill_id"),
    ("ix_approval_history_record", "approval_history", "record_id, module_code"),
]


def upgrade():
    with op.get_context().autocommit_block():
        for name, table, cols in INDEXES:
            op.execute(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({cols})")


def downgrade():
    with op.get_context().autocommit_block():
        for name, _table, _cols in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
