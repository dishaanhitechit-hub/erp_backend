"""sale order amendment: the sequence the items were dragged into

- og_sale_order_amendment.sequence     every line of the order and every new item, in the arranged order
- og_sale_order_amendment.old_places   the places before approval, to undo it exactly
- og_sale_order_amendment_items.moved / old_serial   an existing item dragged to another place, and its number before

Amendments saved before this have no sequence: place_type / place_sl_no still say where their new items go.

Revision ID: f2c6a8e4b0d9
Revises: e8b1d5f3a7c2
Create Date: 2026-12-31 18:30:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'f2c6a8e4b0d9'
down_revision = 'e8b1d5f3a7c2'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('og_sale_order_amendment', sa.Column('sequence', sa.JSON(), nullable=True))
    op.add_column('og_sale_order_amendment', sa.Column('old_places', sa.JSON(), nullable=True))
    op.add_column('og_sale_order_amendment_items',
                  sa.Column('moved', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('og_sale_order_amendment_items', sa.Column('old_serial', sa.Integer(), nullable=True))


def downgrade():
    op.drop_column('og_sale_order_amendment_items', 'old_serial')
    op.drop_column('og_sale_order_amendment_items', 'moved')
    op.drop_column('og_sale_order_amendment', 'old_places')
    op.drop_column('og_sale_order_amendment', 'sequence')
