"""sale order amendment: change qty / rate of an existing order line

og_sale_order_amendment_items gets
- change_sl_no                    Sl. No. of the order line this row changes (NULL = a new item)
- old_qty / old_rate / old_amount / old_gst_amount
                                  the order line before the change (checked on approval, used to undo)

Revision ID: b8d3f6a1c9e5
Revises: d5b9e2c7a1f4
Create Date: 2026-12-31 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'b8d3f6a1c9e5'
down_revision = 'd5b9e2c7a1f4'
branch_labels = None
depends_on = None

_T = 'og_sale_order_amendment_items'


def upgrade():
    op.add_column(_T, sa.Column('change_sl_no', sa.Integer(), nullable=True))
    op.add_column(_T, sa.Column('old_qty', sa.Numeric(17, 4), nullable=True))
    op.add_column(_T, sa.Column('old_rate', sa.Numeric(17, 4), nullable=True))
    op.add_column(_T, sa.Column('old_amount', sa.Numeric(14, 2), nullable=True))
    op.add_column(_T, sa.Column('old_gst_amount', sa.Numeric(14, 2), nullable=True))


def downgrade():
    for c in ('old_gst_amount', 'old_amount', 'old_rate', 'old_qty', 'change_sl_no'):
        op.drop_column(_T, c)
