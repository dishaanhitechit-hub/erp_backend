"""dlr_master.order_id -> pw_order_master (service order)

The DLR form picks approved service (PW) orders, but order_id pointed at the
material order table (order_master), so saving a DLR raised
ForeignKeyViolation "dlr_master_order_id_fkey".

Revision ID: b4d8f2a6c901
Revises: a7c3e9d1f420
Create Date: 2026-12-11 12:00:00

"""
from alembic import op


revision = 'b4d8f2a6c901'
down_revision = 'a7c3e9d1f420'
branch_labels = None
depends_on = None


def upgrade():
    op.execute("ALTER TABLE dlr_master DROP CONSTRAINT IF EXISTS dlr_master_order_id_fkey")
    # rows saved earlier carry ids that are not service orders — clear them
    op.execute(
        "UPDATE dlr_master SET order_id = NULL "
        "WHERE order_id IS NOT NULL "
        "AND order_id NOT IN (SELECT id FROM pw_order_master)"
    )
    op.create_foreign_key(
        'dlr_master_order_id_fkey', 'dlr_master', 'pw_order_master',
        ['order_id'], ['id'], ondelete='SET NULL',
    )


def downgrade():
    op.drop_constraint('dlr_master_order_id_fkey', 'dlr_master', type_='foreignkey')
    op.execute(
        "UPDATE dlr_master SET order_id = NULL "
        "WHERE order_id IS NOT NULL "
        "AND order_id NOT IN (SELECT id FROM order_master)"
    )
    op.create_foreign_key(
        'dlr_master_order_id_fkey', 'dlr_master', 'order_master',
        ['order_id'], ['id'], ondelete='SET NULL',
    )
