"""fund heads: head tree per bank / cash, money entries, head transfers

  * fund_heads, fund_head_entries, fund_head_transfers
  * fund_head_id on sale_receipt_master and bill_payment_receipt_master
  * 'fund_head' feature page (next to the 'payment' page) and module_master
    row, so permissions and L1/L2 approval paths can be set for transfers

Revision ID: c1f7a9d3e5b2
Revises: b8c4f2e6d1a7
Create Date: 2026-11-29 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'c1f7a9d3e5b2'
down_revision = 'b8c4f2e6d1a7'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'fund_heads',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('head_name', sa.String(150), nullable=False),
        sa.Column('parent_id', sa.Integer(), sa.ForeignKey('fund_heads.id'), nullable=True),
        sa.Column('bank_cash_id', sa.Integer(), sa.ForeignKey('bank_cash.id'), nullable=True),
        sa.Column('is_shared', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('remarks', sa.Text(), nullable=True),
        sa.Column('status', sa.String(20), nullable=False, server_default='Active'),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.CheckConstraint('is_shared OR bank_cash_id IS NOT NULL', name='ck_fund_head_bank_or_shared'),
    )
    op.create_index('ix_fund_heads_parent_id', 'fund_heads', ['parent_id'])
    op.create_index('ix_fund_heads_bank_cash_id', 'fund_heads', ['bank_cash_id'])

    op.create_table(
        'fund_head_entries',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('head_id', sa.Integer(), sa.ForeignKey('fund_heads.id'), nullable=False),
        sa.Column('bank_cash_id', sa.Integer(), sa.ForeignKey('bank_cash.id'), nullable=True),
        sa.Column('entry_date', sa.Date(), nullable=False),
        sa.Column('direction', sa.String(3), nullable=False),
        sa.Column('amount', sa.Numeric(14, 2), nullable=False),
        sa.Column('state', sa.String(10), nullable=False),
        sa.Column('source_type', sa.String(40), nullable=False),
        sa.Column('source_id', sa.Integer(), nullable=False),
        sa.Column('source_no', sa.String(100), nullable=True),
        sa.Column('project_code', sa.String(50), nullable=True),
        sa.Column('reverses_entry_id', sa.Integer(), sa.ForeignKey('fund_head_entries.id'), nullable=True),
        sa.Column('is_reversed', sa.Boolean(), nullable=False, server_default=sa.text('false')),
        sa.Column('remarks', sa.Text(), nullable=True),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.CheckConstraint('amount > 0', name='ck_fund_entry_positive'),
        sa.CheckConstraint("direction IN ('IN', 'OUT')", name='ck_fund_entry_direction'),
        sa.CheckConstraint("state IN ('RESERVED', 'POSTED', 'RELEASED')", name='ck_fund_entry_state'),
    )
    op.create_index('ix_fund_head_entries_head_id', 'fund_head_entries', ['head_id'])
    op.create_index('ix_fund_entry_source', 'fund_head_entries', ['source_type', 'source_id'])

    op.create_table(
        'fund_head_transfers',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('transfer_no', sa.String(50), nullable=False, unique=True),
        sa.Column('transfer_uuid', sa.String(36), nullable=True, unique=True),
        sa.Column('transfer_date', sa.Date(), nullable=False),
        sa.Column('project_code', sa.String(50), sa.ForeignKey('projects.project_code'), nullable=False),
        sa.Column('transfer_type', sa.String(12), nullable=False, server_default='LOAN'),
        sa.Column('from_head_id', sa.Integer(), sa.ForeignKey('fund_heads.id'), nullable=False),
        sa.Column('to_head_id', sa.Integer(), sa.ForeignKey('fund_heads.id'), nullable=False),
        sa.Column('amount', sa.Numeric(14, 2), nullable=False),
        sa.Column('reason', sa.Text(), nullable=True),
        sa.Column('workflow_status', sa.String(30), nullable=True),
        sa.Column('current_level', sa.Integer(), nullable=True),
        sa.Column('locked', sa.Boolean(), nullable=True),
        sa.Column('status', sa.String(20), nullable=True),
        sa.Column('submitted_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('submitted_at', sa.DateTime(), nullable=True),
        sa.Column('approved_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('final_approved_at', sa.DateTime(), nullable=True),
        sa.Column('rejected_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('rejected_at', sa.DateTime(), nullable=True),
        sa.Column('correction_sent_at', sa.DateTime(), nullable=True),
        sa.Column('created_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=True),
        sa.Column('updated_by', sa.Integer(), sa.ForeignKey('users.id'), nullable=True),
        sa.Column('updated_at', sa.DateTime(), nullable=True),
        sa.CheckConstraint('amount > 0', name='ck_fund_transfer_positive'),
        sa.CheckConstraint('from_head_id <> to_head_id', name='ck_fund_transfer_two_heads'),
        sa.CheckConstraint("transfer_type IN ('LOAN', 'REPAYMENT', 'TRANSFER')", name='ck_fund_transfer_type'),
    )

    for table in ('sale_receipt_master', 'bill_payment_receipt_master'):
        op.add_column(table, sa.Column('fund_head_id', sa.Integer(), nullable=True))
        op.create_foreign_key(f'fk_{table}_fund_head', table, 'fund_heads', ['fund_head_id'], ['id'])

    conn = op.get_bind()
    # feature page next to the 'payment' page (same sub-module), if that page exists
    sub = conn.execute(sa.text("SELECT submodule_id FROM feature_pages WHERE page_code = 'payment' LIMIT 1")).fetchone()
    if sub:
        conn.execute(sa.text(
            """INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
            SELECT :sid, 'Fund Heads', 'fund_head', '/finance-management/account/fund-heads', TRUE, 99
            WHERE NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = 'fund_head')"""
        ), {"sid": sub[0]})
    conn.execute(sa.text(
        """INSERT INTO module_master (module_code, module_name, status)
        SELECT 'fund_head', 'Fund Heads', 'Active'
        WHERE NOT EXISTS (SELECT 1 FROM module_master WHERE module_code = 'fund_head')"""
    ))


def downgrade():
    for table in ('sale_receipt_master', 'bill_payment_receipt_master'):
        op.drop_constraint(f'fk_{table}_fund_head', table, type_='foreignkey')
        op.drop_column(table, 'fund_head_id')
    op.drop_table('fund_head_transfers')
    op.drop_index('ix_fund_entry_source', table_name='fund_head_entries')
    op.drop_index('ix_fund_head_entries_head_id', table_name='fund_head_entries')
    op.drop_table('fund_head_entries')
    op.drop_index('ix_fund_heads_bank_cash_id', table_name='fund_heads')
    op.drop_index('ix_fund_heads_parent_id', table_name='fund_heads')
    op.drop_table('fund_heads')
    # feature page / module_master rows kept: permissions may reference them
