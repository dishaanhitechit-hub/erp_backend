"""central requirement: one requirement (site · required-by) with many skill lines

Revision ID: b8c4f2e6d1a7
Revises: a5d3e7c1b9f4
Create Date: 2026-11-29 20:00:00

mob_requirements rows become skill lines of a new mob_requirement_sets row. Existing lines
are grouped into one requirement per site (earliest required-by date, remarks joined);
their history moves onto that requirement.
"""
from alembic import op
import sqlalchemy as sa


revision = 'b8c4f2e6d1a7'
down_revision = 'a5d3e7c1b9f4'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('mob_requirement_sets',
    sa.Column('id', sa.Integer(), nullable=False),
    sa.Column('site', sa.String(length=200), nullable=False),
    sa.Column('required_by', sa.Date(), nullable=True),
    sa.Column('remarks', sa.Text(), nullable=True),
    sa.Column('thread_id', sa.Integer(), nullable=True),
    sa.Column('created_at', sa.DateTime(), nullable=True),
    sa.Column('updated_at', sa.DateTime(), nullable=True),
    sa.Column('created_by', sa.Integer(), nullable=True),
    sa.ForeignKeyConstraint(['thread_id'], ['gang_threads.id'], ondelete='SET NULL'),
    sa.ForeignKeyConstraint(['created_by'], ['users.id'], ondelete='SET NULL'),
    sa.PrimaryKeyConstraint('id')
    )
    op.create_index('ix_mob_requirement_sets_site', 'mob_requirement_sets', ['site'])

    op.add_column('mob_requirements', sa.Column('set_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_mob_requirements_set_id', 'mob_requirements', 'mob_requirement_sets',
                          ['set_id'], ['id'], ondelete='CASCADE')
    op.create_index('ix_mob_requirements_set_id', 'mob_requirements', ['set_id'])

    op.add_column('mob_requirement_history', sa.Column('set_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_mob_requirement_history_set_id', 'mob_requirement_history', 'mob_requirement_sets',
                          ['set_id'], ['id'], ondelete='CASCADE')
    op.create_index('ix_mob_requirement_history_set_id', 'mob_requirement_history', ['set_id'])
    op.alter_column('mob_requirement_history', 'requirement_id', existing_type=sa.Integer(), nullable=True)

    # backfill: one requirement per site, its existing lines become the skill lines
    op.execute("""
        INSERT INTO mob_requirement_sets (site, required_by, remarks, thread_id, created_at, updated_at, created_by)
        SELECT site, MIN(required_by),
               NULLIF(STRING_AGG(DISTINCT NULLIF(remarks, ''), '; '), ''),
               MIN(thread_id), MIN(created_at), NOW(),
               (ARRAY_AGG(created_by ORDER BY id))[1]
        FROM mob_requirements GROUP BY site
    """)
    op.execute("UPDATE mob_requirements r SET set_id = s.id FROM mob_requirement_sets s WHERE s.site = r.site")
    op.execute("""
        UPDATE mob_requirement_history h SET set_id = r.set_id
        FROM mob_requirements r WHERE r.id = h.requirement_id
    """)


def downgrade():
    op.execute("DELETE FROM mob_requirement_history WHERE requirement_id IS NULL")
    op.alter_column('mob_requirement_history', 'requirement_id', existing_type=sa.Integer(), nullable=False)
    op.drop_index('ix_mob_requirement_history_set_id', table_name='mob_requirement_history')
    op.drop_constraint('fk_mob_requirement_history_set_id', 'mob_requirement_history', type_='foreignkey')
    op.drop_column('mob_requirement_history', 'set_id')
    op.drop_index('ix_mob_requirements_set_id', table_name='mob_requirements')
    op.drop_constraint('fk_mob_requirements_set_id', 'mob_requirements', type_='foreignkey')
    op.drop_column('mob_requirements', 'set_id')
    op.drop_index('ix_mob_requirement_sets_site', table_name='mob_requirement_sets')
    op.drop_table('mob_requirement_sets')
