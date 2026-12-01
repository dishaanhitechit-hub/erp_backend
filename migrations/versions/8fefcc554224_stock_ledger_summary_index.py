"""add composite index on stock_ledger for summary queries

Revision ID: 8fefcc554224
Revises: ff0205dd9c6f
Create Date: 2026-12-01 12:00:00.000000

"""
from alembic import op


# revision identifiers, used by Alembic.
revision = '8fefcc554224'
down_revision = 'ff0205dd9c6f'
branch_labels = None
depends_on = None


def upgrade():
    # Partial covering index for the "latest row per (item, location)" subquery
    # used by stock summary, stock report, and GIN stock-items endpoints.
    # Only non-reversal rows are indexed — reversals are excluded at the
    # partial-index level so the planner never touches them.
    op.execute("""
        CREATE INDEX CONCURRENTLY ix_stock_summary
        ON stock_ledger (project_code, item_id, location_id, transaction_date, id)
        WHERE is_reversal = FALSE
    """)


def downgrade():
    op.drop_index("ix_stock_summary", table_name="stock_ledger")
