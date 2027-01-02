"""ai usage: tokens used per AI call

Revision ID: c4a8e2f6d1b7
Revises: b3e7d1a9c5f4
Create Date: 2027-01-02 19:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'c4a8e2f6d1b7'
down_revision = 'b3e7d1a9c5f4'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'ai_usage',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('feature', sa.String(50), nullable=False),
        sa.Column('model', sa.String(80), nullable=False),
        sa.Column('input_tokens', sa.Integer(), nullable=False),
        sa.Column('output_tokens', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_ai_usage_user_feature_at', 'ai_usage', ['user_id', 'feature', 'created_at'])


def downgrade():
    op.drop_index('ix_ai_usage_user_feature_at', table_name='ai_usage')
    op.drop_table('ai_usage')
