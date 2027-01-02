"""financial advisor: alerts, saved insights, page permission

Revision ID: d7b2f9a4c8e3
Revises: c4a8e2f6d1b7
Create Date: 2027-01-02 21:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'd7b2f9a4c8e3'
down_revision = 'c4a8e2f6d1b7'
branch_labels = None
depends_on = None

# the new page goes in the sub-module of one of these
_SIBLINGS = ("profit_loss", "balance_sheet", "cash_flow", "gstr_1", "sale")


def upgrade():
    op.create_table(
        'fin_alerts',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('rule', sa.String(40), nullable=False),
        sa.Column('key', sa.String(160), nullable=False),
        sa.Column('severity', sa.String(10), nullable=False),
        sa.Column('title', sa.String(300), nullable=False),
        sa.Column('reason', sa.Text(), nullable=False),
        sa.Column('action', sa.Text(), nullable=True),
        sa.Column('project_code', sa.String(50), nullable=True),
        sa.Column('amount', sa.Numeric(16, 2), nullable=False),
        sa.Column('confidence', sa.Integer(), nullable=False),
        sa.Column('refs', sa.JSON(), nullable=False),
        sa.Column('event_date', sa.Date(), nullable=True),
        sa.Column('status', sa.String(15), nullable=False),
        sa.Column('first_seen', sa.DateTime(), nullable=False),
        sa.Column('last_seen', sa.DateTime(), nullable=False),
        sa.Column('closed_by', sa.Integer(), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('closed_at', sa.DateTime(), nullable=True),
        sa.Column('closed_severity', sa.String(10), nullable=True),
        sa.Column('closed_amount', sa.Numeric(16, 2), nullable=True),
        sa.Column('history', sa.JSON(), nullable=False),
        sa.UniqueConstraint('rule', 'key', name='uq_fin_alert'),
    )
    op.create_index('ix_fin_alert_status', 'fin_alerts', ['status', 'severity'])
    op.create_index('ix_fin_alerts_project_code', 'fin_alerts', ['project_code'])
    op.create_table(
        'fin_insights',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('kind', sa.String(20), nullable=False),
        sa.Column('input_hash', sa.String(64), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=False),
        sa.Column('model', sa.String(80), nullable=True),
        sa.Column('tokens', sa.Integer(), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('checked_at', sa.DateTime(), nullable=False),
    )
    op.create_index('ix_fin_insights_kind', 'fin_insights', ['kind'])

    conn = op.get_bind()
    if conn.execute(sa.text("SELECT 1 FROM feature_pages WHERE page_code = 'financial_advisor'")).fetchone():
        return
    for code in _SIBLINGS:
        row = conn.execute(sa.text("SELECT submodule_id FROM feature_pages WHERE page_code = :c LIMIT 1"), {"c": code}).fetchone()
        if row:
            conn.execute(sa.text(
                """INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
                VALUES (:sid, 'Financial Advisor', 'financial_advisor', '/finance-management/report/financial-advisor', TRUE, 101)"""
            ), {"sid": row[0]})
            return
    raise RuntimeError("No finance page found in feature_pages: cannot place the Financial Advisor page")


def downgrade():
    op.drop_table('fin_insights')
    op.drop_table('fin_alerts')
    # feature page kept on purpose: permissions may reference it
