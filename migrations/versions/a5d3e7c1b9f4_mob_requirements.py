"""mobilization requirements (site · skill · manpower · by when), gangs assigned against them

Revision ID: a5d3e7c1b9f4
Revises: f2c6b8d4a9e1
Create Date: 2026-11-29 22:00:00

Each existing gang mobilization line becomes a requirement of the same site, skill,
manpower and reporting date, with that gang assigned to it.
"""
from alembic import op
import sqlalchemy as sa


revision = 'a5d3e7c1b9f4'
down_revision = 'f2c6b8d4a9e1'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('mob_requirements',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('site', sa.String(length=200), nullable=False),
    sa.Column('skill', sa.String(length=100), nullable=False),
    sa.Column('required', sa.Integer(), nullable=False, server_default='0'),
    sa.Column('required_by', sa.Date(), nullable=True),
    sa.Column('remarks', sa.Text(), nullable=True),
    sa.Column('thread_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.Column('created_by', sa.Integer(), nullable=True),
    sa.Column('src_mob_id', sa.Integer(), nullable=True),   # backfill helper, dropped below
    sa.ForeignKeyConstraint(['thread_id'], ['gang_threads.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_mob_requirements_site', 'mob_requirements', ['site'])
    op.create_index('ix_mob_requirements_skill', 'mob_requirements', ['skill'])

    op.create_table('mob_requirement_history',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('requirement_id', sa.Integer(), nullable=False),
    sa.Column('action', sa.String(length=20), nullable=False, server_default='updated'),
    sa.Column('changes', sa.JSON(), nullable=True),
    sa.Column('note', sa.Text(), nullable=True),
    sa.Column('changed_at', sa.DateTime(), nullable=True),
    sa.Column('changed_by', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['requirement_id'], ['mob_requirements.id'], ondelete='CASCADE'),
    sa.ForeignKeyConstraint(['changed_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_mob_requirement_history_requirement_id', 'mob_requirement_history', ['requirement_id'])

    op.add_column('gang_mobilizations', sa.Column('requirement_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_gang_mobilizations_requirement_id', 'gang_mobilizations', 'mob_requirements',
                          ['requirement_id'], ['id'], ondelete='RESTRICT')
    op.create_index('ix_gang_mobilizations_requirement_id', 'gang_mobilizations', ['requirement_id'])

    # gang_mobilizations.skill was added to f2c6b8d4a9e1 after an earlier copy of that migration had
    # already run on some databases (live), so make sure the column exists before using it.
    op.execute("ALTER TABLE gang_mobilizations ADD COLUMN IF NOT EXISTS skill VARCHAR(100)")
    op.execute("CREATE INDEX IF NOT EXISTS ix_gang_mobilizations_skill ON gang_mobilizations (skill)")
    op.execute("""
        UPDATE gang_mobilizations m SET skill = COALESCE(g.trade, m.trade)
        FROM labour_gangs g WHERE g.id = m.gang_id AND m.skill IS NULL
    """)

    # backfill: one requirement per existing gang line
    op.execute("""
        INSERT INTO mob_requirements (site, skill, required, required_by, thread_id, created_at, updated_at, created_by, src_mob_id)
        SELECT COALESCE(NULLIF(m.site, ''), 'Unknown site'), COALESCE(NULLIF(m.skill, ''), NULLIF(m.trade, ''), 'Unspecified'),
               m.planned, m.planned_report_date, m.thread_id, COALESCE(m.created_at, NOW()), NOW(), m.created_by, m.id
        FROM gang_mobilizations m
    """)
    op.execute("UPDATE gang_mobilizations m SET requirement_id = r.id FROM mob_requirements r WHERE r.src_mob_id = m.id")
    op.execute("""
        INSERT INTO mob_requirement_history (requirement_id, action, changes, changed_at, changed_by)
        SELECT id, 'created', '{}'::json, created_at, created_by FROM mob_requirements
    """)
    op.drop_column('mob_requirements', 'src_mob_id')


def downgrade():
    op.drop_index('ix_gang_mobilizations_requirement_id', table_name='gang_mobilizations')
    op.drop_constraint('fk_gang_mobilizations_requirement_id', 'gang_mobilizations', type_='foreignkey')
    op.drop_column('gang_mobilizations', 'requirement_id')
    op.drop_index('ix_mob_requirement_history_requirement_id', table_name='mob_requirement_history')
    op.drop_table('mob_requirement_history')
    op.drop_index('ix_mob_requirements_skill', table_name='mob_requirements')
    op.drop_index('ix_mob_requirements_site', table_name='mob_requirements')
    op.drop_table('mob_requirements')
