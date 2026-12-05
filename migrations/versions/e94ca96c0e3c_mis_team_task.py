"""MIS Team Task: mis_tasks.is_team + mis_task_members (each member's own part)

Revision ID: e94ca96c0e3c
Revises: 62b4ca7b0761
Create Date: 2026-12-05
"""
from alembic import op
import sqlalchemy as sa

revision = 'e94ca96c0e3c'
down_revision = '62b4ca7b0761'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('mis_tasks') as b:
        b.add_column(sa.Column('is_team', sa.Boolean(), nullable=False, server_default=sa.false()))
        b.create_index('ix_mis_tasks_is_team', ['is_team'])

    op.create_table(
        'mis_task_members',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('task_id', sa.Integer(), sa.ForeignKey('mis_tasks.id', ondelete='CASCADE'), nullable=False),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('part', sa.Text()),
        sa.Column('status', sa.String(20), nullable=False, server_default='Pending'),
        sa.Column('started_at', sa.DateTime()),
        sa.Column('completed_at', sa.DateTime()),
        sa.Column('completion_note', sa.Text()),
        sa.Column('rework_count', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('added_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=False),
        sa.Column('added_at', sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column('is_removed', sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.create_index('ix_mis_task_members_task_id', 'mis_task_members', ['task_id'])
    op.create_index('ix_mis_task_members_user_id', 'mis_task_members', ['user_id'])
    op.create_index('ix_mis_task_members_task_user', 'mis_task_members', ['task_id', 'user_id'])


def downgrade():
    op.drop_table('mis_task_members')
    with op.batch_alter_table('mis_tasks') as b:
        b.drop_index('ix_mis_tasks_is_team')
        b.drop_column('is_team')
