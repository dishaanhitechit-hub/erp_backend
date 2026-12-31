"""sale order lines: place in the whole order, and item details in an amendment

- og_sale_order_items.position / og_sale_order_boq_items.position
      place of the line among ALL lines of the order (Non-BOQ and BOQ together), as in the
      Excel / form it came from. NULL = saved before this: Non-BOQ first, then BOQ, then amendments.
      sl_no stays the number inside each table; bills match by it.
- og_sale_order_amendment_items.old_details
      code, name, description, unit and GST % of a changed line before the change

Revision ID: c4e7a2d9b6f1
Revises: b8d3f6a1c9e5
Create Date: 2026-12-31 15:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'c4e7a2d9b6f1'
down_revision = 'b8d3f6a1c9e5'
branch_labels = None
depends_on = None


def upgrade():
    for t in ('og_sale_order_items', 'og_sale_order_boq_items'):
        op.add_column(t, sa.Column('position', sa.Integer(), nullable=True))
    op.add_column('og_sale_order_amendment_items', sa.Column('old_details', sa.JSON(), nullable=True))


def downgrade():
    op.drop_column('og_sale_order_amendment_items', 'old_details')
    for t in ('og_sale_order_boq_items', 'og_sale_order_items'):
        op.drop_column(t, 'position')
