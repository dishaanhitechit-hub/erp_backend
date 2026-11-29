"""fund head manual balance adjustments (opening balance / correction)

Revision ID: d2b8e4f6a1c3
Revises: c1f7a9d3e5b2
Create Date: 2026-11-29 18:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'd2b8e4f6a1c3'
down_revision = 'c1f7a9d3e5b2'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'fund_head_adjustments',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('adjustment_no', sa.String(50), nullable=False, unique=True),
        sa.Column('adjustment_date', sa.Date(), nullable=False),
        sa.Column('head_id', sa.Integer(), sa.ForeignKey('fund_heads.id'), nullable=False),
        sa.Column('project_code', sa.String(50), sa.ForeignKey('projects.project_code'), nullable=False),
        sa.Column('direction', sa.String(3), nullable=False),
        sa.Column('amount', sa.Numeric(14, 2), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('is_opening', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('status', sa.String(20), nullable=False, server_default='Active'),
        sa.Column('reversed_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('reversed_at', sa.DateTime(), nullable=True),
        sa.Column('reversal_reason', sa.Text(), nullable=True),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.CheckConstraint('amount > 0', name='ck_fund_adj_positive'),
        sa.CheckConstraint("direction IN ('IN', 'OUT')", name='ck_fund_adj_direction'),
        sa.CheckConstraint("status IN ('Active', 'Reversed')", name='ck_fund_adj_status'),
    )
    op.create_index('ix_fund_head_adjustments_head_id', 'fund_head_adjustments', ['head_id'])


def downgrade():
    op.drop_index('ix_fund_head_adjustments_head_id', table_name='fund_head_adjustments')
    op.drop_table('fund_head_adjustments')
