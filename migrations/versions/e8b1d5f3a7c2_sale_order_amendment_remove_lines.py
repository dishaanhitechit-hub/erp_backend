"""sale order amendment: delete an order line, put a new item at a chosen place

- order lines: position becomes a decimal (a new line can go between two others),
  removed_by_amendment_id  set when an amendment deleted the line. The row stays, with qty and
                           amount 0, so the order keeps its numbering and the deletion can be undone
  place_taken              a new item was put in the deleted line's place, so it takes its number
- amendment lines: remove_line, and place_type / place_sl_no = the order line a new item goes under
  (in its place, when that line is deleted). Empty = at the end of the order

Revision ID: e8b1d5f3a7c2
Revises: c4e7a2d9b6f1
Create Date: 2026-12-31 17:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'e8b1d5f3a7c2'
down_revision = 'c4e7a2d9b6f1'
branch_labels = None
depends_on = None

_LINES = ('og_sale_order_items', 'og_sale_order_boq_items')
_AMD = 'og_sale_order_amendment_items'


def upgrade():
    for t in _LINES:
        op.alter_column(t, 'position', type_=sa.Numeric(20, 10), existing_type=sa.Integer(), existing_nullable=True)
        op.add_column(t, sa.Column('removed_by_amendment_id', sa.Integer(),
                                   sa.ForeignKey('og_sale_order_amendment.id', ondelete='SET NULL'), nullable=True))
        op.add_column(t, sa.Column('place_taken', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column(_AMD, sa.Column('remove_line', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column(_AMD, sa.Column('place_type', sa.String(10), nullable=True))
    op.add_column(_AMD, sa.Column('place_sl_no', sa.Integer(), nullable=True))


def downgrade():
    for c in ('place_sl_no', 'place_type', 'remove_line'):
        op.drop_column(_AMD, c)
    for t in _LINES:
        op.drop_column(t, 'place_taken')
        op.drop_column(t, 'removed_by_amendment_id')
        op.alter_column(t, 'position', type_=sa.Integer(), existing_type=sa.Numeric(20, 10),
                        existing_nullable=True, postgresql_using='round(position)::integer')
