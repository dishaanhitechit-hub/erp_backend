"""sale order amendment: an approved amendment can be edited

- og_sale_order_amendment.revises_id    set on an edit: the approved amendment it changes
- og_sale_order_amendment.revision_no   0 = the amendment itself, 1, 2, 3 … = its edits

An edit has the AMD number of its amendment, so the number is unique together with revision_no.

Revision ID: a9d4c7e2f5b1
Revises: e8c1f4a6b2d9
Create Date: 2027-01-02 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'a9d4c7e2f5b1'
down_revision = 'e8c1f4a6b2d9'
branch_labels = None
depends_on = None

T = 'og_sale_order_amendment'


def upgrade():
    op.add_column(T, sa.Column('revises_id', sa.Integer(), nullable=True))
    op.add_column(T, sa.Column('revision_no', sa.Integer(), nullable=False, server_default='0'))
    op.create_foreign_key('fk_og_so_amendment_revises', T, T, ['revises_id'], ['id'], ondelete='CASCADE')
    op.create_index('ix_og_sale_order_amendment_revises_id', T, ['revises_id'])
    op.drop_constraint('uq_og_so_amendment_seq', T, type_='unique')
    op.create_unique_constraint('uq_og_so_amendment_seq', T, ['og_sale_order_id', 'amendment_seq', 'revision_no'])


def downgrade():
    # edits already approved are part of their amendment; the edit records themselves go
    op.execute(f"DELETE FROM {T} WHERE revises_id IS NOT NULL")
    op.drop_constraint('uq_og_so_amendment_seq', T, type_='unique')
    op.create_unique_constraint('uq_og_so_amendment_seq', T, ['og_sale_order_id', 'amendment_seq'])
    op.drop_index('ix_og_sale_order_amendment_revises_id', table_name=T)
    op.drop_constraint('fk_og_so_amendment_revises', T, type_='foreignkey')
    op.drop_column(T, 'revision_no')
    op.drop_column(T, 'revises_id')
