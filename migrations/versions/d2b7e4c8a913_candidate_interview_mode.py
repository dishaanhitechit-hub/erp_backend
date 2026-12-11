"""candidates.interview_mode: how the candidate will be interviewed (set on shortlisting)

Revision ID: d2b7e4c8a913
Revises: c5e1a9d3b7f2
Create Date: 2026-12-11
"""
from alembic import op
import sqlalchemy as sa

revision = 'd2b7e4c8a913'
down_revision = 'c5e1a9d3b7f2'
branch_labels = None
depends_on = None


def upgrade():
    with op.batch_alter_table('candidates') as b:
        b.add_column(sa.Column('interview_mode', sa.String(length=30), nullable=True))


def downgrade():
    with op.batch_alter_table('candidates') as b:
        b.drop_column('interview_mode')
