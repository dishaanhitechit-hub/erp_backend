"""requirement history, skill per requirement, mobilization ← conversation link, member statuses

Revision ID: f2c6b8d4a9e1
Revises: e7a1c3f9d2b6
Create Date: 2026-11-29 18:00:00

Member status is now only how the talk stands (Interested / Talking / Inactive); whether
their gang is mobilising or deployed comes from Gang Mobilization. Old values map:
Available, Deployed → Interested · Follow-up, Pending → Talking · Unavailable → Inactive.
"""
from alembic import op
import sqlalchemy as sa


revision = 'f2c6b8d4a9e1'
down_revision = 'e7a1c3f9d2b6'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('gang_mobilization_history',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('mobilization_id', sa.Integer(), nullable=False),
    sa.Column('action', sa.String(length=20), nullable=False, server_default='updated'),
    sa.Column('changes', sa.JSON(), nullable=True),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('changed_at', sa.DateTime(), nullable=True),
    sa.Column('changed_by', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['mobilization_id'], ['gang_mobilizations.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['changed_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_gang_mobilization_history_mobilization_id', 'gang_mobilization_history', ['mobilization_id'])
    # every existing requirement starts its history with a "created" entry
    op.execute("""
        INSERT INTO gang_mobilization_history (mobilization_id, action, changes, changed_at, changed_by)
        SELECT id, 'created', '{}'::json, COALESCE(created_at, NOW()), created_by FROM gang_mobilizations
    """)

    # requirements are skill-wise; existing rows take their gang's trade
    op.add_column('gang_mobilizations', sa.Column('skill', sa.String(length=100), nullable=True))
    op.create_index('ix_gang_mobilizations_skill', 'gang_mobilizations', ['skill'])
    op.execute("""
        UPDATE gang_mobilizations m SET skill = COALESCE(g.trade, m.trade)
        FROM labour_gangs g WHERE g.id = m.gang_id
    """)

    op.add_column('gang_mobilizations', sa.Column('thread_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_gang_mobilizations_thread_id', 'gang_mobilizations', 'gang_threads',
                          ['thread_id'], ['id'], ondelete='SET NULL')
    op.create_index('ix_gang_mobilizations_thread_id', 'gang_mobilizations', ['thread_id'])

    op.execute("""
        UPDATE gang_members SET status = CASE
            WHEN status IN ('Follow-up', 'Pending') THEN 'Talking'
            WHEN status = 'Unavailable' THEN 'Inactive'
            WHEN status IN ('Interested', 'Talking', 'Inactive') THEN status
            ELSE 'Interested' END
    """)


def downgrade():
    op.execute("""
        UPDATE gang_members SET status = CASE
            WHEN status = 'Talking' THEN 'Follow-up'
            WHEN status = 'Inactive' THEN 'Unavailable'
            ELSE 'Available' END
    """)
    op.drop_index('ix_gang_mobilizations_thread_id', table_name='gang_mobilizations')
    op.drop_constraint('fk_gang_mobilizations_thread_id', 'gang_mobilizations', type_='foreignkey')
    op.drop_column('gang_mobilizations', 'thread_id')
    op.drop_index('ix_gang_mobilizations_skill', table_name='gang_mobilizations')
    op.drop_column('gang_mobilizations', 'skill')
    op.drop_index('ix_gang_mobilization_history_mobilization_id', table_name='gang_mobilization_history')
    op.drop_table('gang_mobilization_history')
