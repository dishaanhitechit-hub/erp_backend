"""gang mobilization register (planned vs deployed manpower per gang / site)

Revision ID: c3d8f1a6b2e4
Revises: ae995fd5ff32
Create Date: 2026-11-28 18:10:00

"""
from alembic import op
import sqlalchemy as sa


revision = 'c3d8f1a6b2e4'
down_revision = 'ae995fd5ff32'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('gang_mobilizations',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('gang_code', sa.String(length=40), nullable=True),
    sa.Column('leader_id', sa.Integer(), nullable=True),
    sa.Column('trade', sa.String(length=100), nullable=True),
    sa.Column('contractor', sa.String(length=200), nullable=True),
    sa.Column('site', sa.String(length=200), nullable=True),
    sa.Column('origin_state', sa.String(length=100), nullable=True),
    sa.Column('planned', sa.Integer(), nullable=False, server_default='0'),
    sa.Column('actual', sa.Integer(), nullable=False, server_default='0'),
    sa.Column('planned_report_date', sa.Date(), nullable=True),
    sa.Column('actual_report_date', sa.Date(), nullable=True),
    sa.Column('status', sa.String(length=30), nullable=False, server_default='Pending'),
    sa.Column('remarks', sa.Text(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.Column('created_by', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['leader_id'], ['gang_members.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_gang_mobilizations_gang_code', 'gang_mobilizations', ['gang_code'])
    op.create_index('ix_gang_mobilizations_leader_id', 'gang_mobilizations', ['leader_id'])
    op.create_index('ix_gang_mobilizations_site', 'gang_mobilizations', ['site'])


def downgrade():
    op.drop_index('ix_gang_mobilizations_site', table_name='gang_mobilizations')
    op.drop_index('ix_gang_mobilizations_leader_id', table_name='gang_mobilizations')
    op.drop_index('ix_gang_mobilizations_gang_code', table_name='gang_mobilizations')
    op.drop_table('gang_mobilizations')
