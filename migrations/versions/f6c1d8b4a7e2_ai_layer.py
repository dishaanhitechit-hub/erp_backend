"""AI layer: cost and status per call, saved answers, suggestions audit

Revision ID: f6c1d8b4a7e2
Revises: e5b9c3a7d2f4
Create Date: 2027-01-02 22:30:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'f6c1d8b4a7e2'
down_revision = 'e5b9c3a7d2f4'
branch_labels = None
depends_on = None

NEW = [
    sa.Column('request_id', sa.String(36), nullable=True),
    sa.Column('company_id', sa.Integer(), nullable=True),
    sa.Column('project_code', sa.String(50), nullable=True),
    sa.Column('module', sa.String(50), nullable=True),
    sa.Column('provider', sa.String(20), nullable=True),
    sa.Column('cached_tokens', sa.Integer(), nullable=False, server_default='0'),
    sa.Column('cost_inr', sa.Numeric(14, 6), nullable=True),
    sa.Column('status', sa.String(10), nullable=False, server_default='ok'),
    sa.Column('error', sa.String(300), nullable=True),
    sa.Column('provider_ref', sa.String(80), nullable=True),
    sa.Column('duration_ms', sa.Integer(), nullable=True),
]


def upgrade():
    for column in NEW:
        op.add_column('ai_usage', column)
    op.create_unique_constraint('uq_ai_usage_request_id', 'ai_usage', ['request_id'])
    op.create_foreign_key('fk_ai_usage_company', 'ai_usage', 'companies', ['company_id'], ['id'], ondelete='SET NULL')
    op.create_index('ix_ai_usage_created_at', 'ai_usage', ['created_at'])
    # the rows so far are all from Ask AI and the advisor
    op.execute("UPDATE ai_usage SET module = 'finance', provider = 'sarvam'")
    op.create_table(
        'ai_answers',
        sa.Column('key', sa.String(64), primary_key=True),
        sa.Column('feature', sa.String(50), nullable=False),
        sa.Column('model', sa.String(80), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('expires_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_ai_answers_expires_at', 'ai_answers', ['expires_at'])
    op.create_table(
        'ai_suggestions',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('uuid', sa.String(36), nullable=False, unique=True),
        sa.Column('usage_id', sa.Integer(), sa.ForeignKey('ai_usage.id', ondelete='SET NULL'), nullable=True),
        sa.Column('user_id', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('module', sa.String(50), nullable=False),
        sa.Column('project_code', sa.String(50), nullable=True),
        sa.Column('file_name', sa.String(200), nullable=True),
        sa.Column('file_hash', sa.String(64), nullable=True),
        sa.Column('document', sa.JSON(), nullable=False),
        sa.Column('proposal', sa.JSON(), nullable=False),
        sa.Column('decision', sa.String(10), nullable=False),
        sa.Column('saved', sa.JSON(), nullable=True),
        sa.Column('changes', sa.JSON(), nullable=True),
        sa.Column('party_id', sa.Integer(), nullable=True),
        sa.Column('record_type', sa.String(30), nullable=True),
        sa.Column('record_id', sa.Integer(), nullable=True),
        sa.Column('record_no', sa.String(50), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('decided_at', sa.DateTime(), nullable=True),
    )
    op.create_index('ix_ai_suggestions_module_at', 'ai_suggestions', ['module', 'created_at'])
    for name in ('project_code', 'file_hash', 'party_id'):
        op.create_index(f'ix_ai_suggestions_{name}', 'ai_suggestions', [name])


def downgrade():
    op.drop_table('ai_suggestions')
    op.drop_table('ai_answers')
    op.drop_index('ix_ai_usage_created_at', table_name='ai_usage')
    op.drop_constraint('fk_ai_usage_company', 'ai_usage', type_='foreignkey')
    op.drop_constraint('uq_ai_usage_request_id', 'ai_usage', type_='unique')
    for column in reversed(NEW):
        op.drop_column('ai_usage', column.name)
