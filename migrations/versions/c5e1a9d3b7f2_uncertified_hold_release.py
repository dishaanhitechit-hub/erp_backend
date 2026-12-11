"""uncertified_hold_release — holds of an uncertified statement certified later

Records which hold quantities (statement line + justification field) were
moved into a certified bill raised from the statement, so a hold is never
certified twice and the certified bill's posting can release it.

Revision ID: c5e1a9d3b7f2
Revises: b4d8f2a6c901
Create Date: 2026-12-11 18:00:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'c5e1a9d3b7f2'
down_revision = 'b4d8f2a6c901'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'uncertified_hold_release',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('ua_id', sa.Integer(),
                  sa.ForeignKey('uncertain_allocation_master.id', ondelete='CASCADE'), nullable=False),
        sa.Column('ua_line_id', sa.Integer(),
                  sa.ForeignKey('uncertain_allocation_lines.id', ondelete='CASCADE'), nullable=False),
        sa.Column('certified_bill_id', sa.Integer(),
                  sa.ForeignKey('billing_master.id', ondelete='CASCADE'), nullable=False),
        sa.Column('item_type', sa.String(20), nullable=True),
        sa.Column('item_code', sa.String(100), nullable=True),
        sa.Column('hold_field', sa.String(60), nullable=False),
        sa.Column('qty', sa.Numeric(17, 4), nullable=False, server_default='0'),
        sa.Column('rate', sa.Numeric(17, 4), nullable=False, server_default='0'),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
    )
    op.create_index('ix_uhr_ua_id', 'uncertified_hold_release', ['ua_id'])
    op.create_index('ix_uhr_ua_line_id', 'uncertified_hold_release', ['ua_line_id'])
    op.create_index('ix_uhr_certified_bill_id', 'uncertified_hold_release', ['certified_bill_id'])


def downgrade():
    op.drop_index('ix_uhr_certified_bill_id', table_name='uncertified_hold_release')
    op.drop_index('ix_uhr_ua_line_id', table_name='uncertified_hold_release')
    op.drop_index('ix_uhr_ua_id', table_name='uncertified_hold_release')
    op.drop_table('uncertified_hold_release')
