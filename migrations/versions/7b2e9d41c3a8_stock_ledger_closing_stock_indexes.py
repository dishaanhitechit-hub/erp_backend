"""stock ledger and closing stock indexes

Revision ID: 7b2e9d41c3a8
Revises: 51e5648c385e
Create Date: 2026-12-01 12:00:00.000000

"""
from alembic import op


revision = '7b2e9d41c3a8'
down_revision = '51e5648c385e'
branch_labels = None
depends_on = None


def upgrade():
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_stock_proj_item_loc "
            "ON stock_ledger (project_code, item_id, location_id, id) "
            "INCLUDE (transaction_date, is_reversal, item_code)"
        )
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_stock_project")

    op.drop_index('ix_closing_stock_master_fy', table_name='closing_stock_master')
    op.drop_index('ix_closing_stock_master_project', table_name='closing_stock_master')
    op.create_index(
        'ix_closing_stock_master_project', 'closing_stock_master',
        ['project_code', 'closing_date'], unique=False,
    )


def downgrade():
    op.drop_index('ix_closing_stock_master_project', table_name='closing_stock_master')
    op.create_index('ix_closing_stock_master_project', 'closing_stock_master', ['project_code'], unique=False)
    op.create_index('ix_closing_stock_master_fy', 'closing_stock_master', ['financial_year_id'], unique=False)

    with op.get_context().autocommit_block():
        op.execute("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_stock_project ON stock_ledger (project_code)")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS ix_stock_proj_item_loc")
