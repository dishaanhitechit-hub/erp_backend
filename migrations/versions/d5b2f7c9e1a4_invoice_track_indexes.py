"""indexes for the invoice track report and the open-amount rules

The look-ups "payments of these bills", "receipts of this invoice" and "ledger of these parties" had no
index and read whole tables.

Revision ID: d5b2f7c9e1a4
Revises: c4e8a1d7f3b6
Create Date: 2027-01-02 10:00:00
"""
from alembic import op

revision = 'd5b2f7c9e1a4'
down_revision = 'c4e8a1d7f3b6'
branch_labels = None
depends_on = None

INDEXES = (
    ("ix_purchase_bill_master_project_status", "purchase_bill_master", "project_code, workflow_status"),
    ("ix_purchase_bill_items_bill_id", "purchase_bill_items", "purchase_bill_id"),
    ("ix_sale_bill_master_project_status", "sale_bill_master", "project_code, workflow_status"),
    ("ix_sale_bill_items_bill_id", "sale_bill_items", "sale_bill_id"),
    ("ix_sale_bill_sources_bill_id", "sale_bill_sources", "sale_bill_id"),
    ("ix_sale_receipt_billing_project_invoice", "sale_receipt_billing", "project_code, invoice_no"),
    ("ix_bill_payment_receipt_master_bill_id", "bill_payment_receipt_master", "purchase_bill_id"),
    ("ix_bill_payment_receipt_master_request_id", "bill_payment_receipt_master", "payment_request_id"),
    ("ix_bill_payment_receipt_items_receipt_id", "bill_payment_receipt_items", "receipt_id"),
    ("ix_bill_payment_receipt_items_pb_item_id", "bill_payment_receipt_items", "pb_item_id"),
    ("ix_bill_payment_receipt_gst_receipt_id", "bill_payment_receipt_gst", "receipt_id"),
    ("ix_accounting_ledger_lines_vendor_id", "accounting_ledger_lines", "vendor_id"),
    ("ix_accounting_ledger_lines_posting_id", "accounting_ledger_lines", "posting_id"),
)


def upgrade():
    for name, table, columns in INDEXES:
        op.execute(f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({columns})")


def downgrade():
    for name, _, _ in INDEXES:
        op.execute(f"DROP INDEX IF EXISTS {name}")
