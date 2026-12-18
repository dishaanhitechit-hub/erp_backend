"""traceability: indexes on document link columns

Each trace walks documents by these foreign keys with ``WHERE fk IN (...)``.
Without an index every step scans the whole table, so trace time grows with
the size of the business rather than with the size of the flow.

Only transaction tables that grow every day are indexed. Small master tables
(enquiry, transit request, budget, hold release, voucher header) are left as
they are: there an index costs more on writes than it saves on reads.
Nullable links get partial indexes (``WHERE col IS NOT NULL``) so rows that
do not use the link take no space.

Built CONCURRENTLY so tables stay writable while the indexes are created.

Revision ID: a7d3e9c41f60
Revises: f4c2a8e6b1d3
Create Date: 2026-12-17
"""
from alembic import op


revision = "a7d3e9c41f60"
down_revision = "f4c2a8e6b1d3"
branch_labels = None
depends_on = None


# (index name, table, columns, partial where-clause or None)
INDEXES = [
    # procurement: BRR → BRB / Purchase Bill → payment (every procurement trace)
    ("ix_trace_brb_brr", "brb_master", "brr_id", "brr_id IS NOT NULL"),
    ("ix_trace_pb_brr", "purchase_bill_master", "brr_id", "brr_id IS NOT NULL"),
    ("ix_trace_bpr_pb", "bill_payment_receipt_master", "purchase_bill_id", "purchase_bill_id IS NOT NULL"),
    ("ix_trace_bpr_journal", "bill_payment_receipt_master", "journal_entry_id", "journal_entry_id IS NOT NULL"),
    ("ix_trace_debit_note_brr", "debit_note_master", "brr_id", "brr_id IS NOT NULL"),
    # sales: order → claim / certified → invoice → credit note / receipt
    ("ix_trace_billing_claim", "billing_master", "claim_bill_id", "claim_bill_id IS NOT NULL"),
    ("ix_trace_sale_bill_order", "sale_bill_master", "sale_order_id", "sale_order_id IS NOT NULL"),
    ("ix_trace_srb_order", "sale_receipt_billing", "og_sale_order_id", "og_sale_order_id IS NOT NULL"),
    ("ix_trace_credit_note_bill", "credit_note_master", "sale_bill_id", "sale_bill_id IS NOT NULL"),
    ("ix_trace_ua_line_ua", "uncertain_allocation_lines", "ua_id", None),
    ("ix_trace_ua_line_order", "uncertain_allocation_lines", "og_sale_order_id", "og_sale_order_id IS NOT NULL"),
    ("ix_trace_ua_line_billing", "uncertain_allocation_lines", "billing_id", "billing_id IS NOT NULL"),
    # daily site documents against a service order
    ("ix_trace_dlr_order", "dlr_master", "order_id", "order_id IS NOT NULL"),
    ("ix_trace_log_book_order", "machinery_log_book", "party_order_id", "party_order_id IS NOT NULL"),
    ("ix_trace_batching_order", "batching_plant_master", "pw_order_id", "pw_order_id IS NOT NULL"),
    # logistics
    ("ix_trace_dc_transit", "dc_master", "transit_request_id", "transit_request_id IS NOT NULL"),
    ("ix_trace_lb_challan_lb", "logistics_bill_challans", "lb_id", None),
    ("ix_trace_lb_challan_dc", "logistics_bill_challans", "dc_id", None),
    # finance
    ("ix_trace_journal_ref_bill", "journal_entry_master", "ref_bill_type, ref_bill_id", "ref_bill_id IS NOT NULL"),
    ("ix_trace_pc_jv_line_voucher", "petty_cash_journal_line", "journal_voucher_id", None),
    ("ix_trace_pc_jv_line_docket", "petty_cash_journal_line", "docket_voucher_id", None),
]


def upgrade():
    with op.get_context().autocommit_block():
        for name, table, cols, where in INDEXES:
            op.execute(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {name} ON {table} ({cols})"
                + (f" WHERE {where}" if where else "")
            )


def downgrade():
    with op.get_context().autocommit_block():
        for name, _table, _cols, _where in reversed(INDEXES):
            op.execute(f"DROP INDEX CONCURRENTLY IF EXISTS {name}")
