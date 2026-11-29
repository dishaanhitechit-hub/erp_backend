"""gang leader is a Gang Tracker member (labour_gangs.member_id)

Revision ID: e7a1c3f9d2b6
Revises: d4e9a2b7c5f1
Create Date: 2026-11-29 14:00:00

Links each gang to the member with the same leader name, registering a member for
any leader who is not in Gang Tracker yet.
"""
from alembic import op
import sqlalchemy as sa


revision = 'e7a1c3f9d2b6'
down_revision = 'd4e9a2b7c5f1'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('labour_gangs', sa.Column('member_id', sa.Integer(), nullable=True))
    op.create_foreign_key('fk_labour_gangs_member_id', 'labour_gangs', 'gang_members',
                          ['member_id'], ['id'], ondelete='SET NULL')
    op.create_index('ix_labour_gangs_member_id', 'labour_gangs', ['member_id'])

    # leaders not in Gang Tracker yet become members
    op.execute("""
        INSERT INTO gang_members (name, mobile, skill, status, created_at, updated_at, created_by)
        SELECT DISTINCT ON (lower(g.leader_name)) g.leader_name, g.leader_phone, g.trade, 'Available', NOW(), NOW(), g.created_by
        FROM labour_gangs g
        WHERE NOT EXISTS (SELECT 1 FROM gang_members m WHERE lower(m.name) = lower(g.leader_name))
        ORDER BY lower(g.leader_name), g.id
    """)
    op.execute("""
        UPDATE labour_gangs g SET member_id = (
            SELECT m.id FROM gang_members m WHERE lower(m.name) = lower(g.leader_name) ORDER BY m.id LIMIT 1)
    """)


def downgrade():
    op.drop_index('ix_labour_gangs_member_id', table_name='labour_gangs')
    op.drop_constraint('fk_labour_gangs_member_id', 'labour_gangs', type_='foreignkey')
    op.drop_column('labour_gangs', 'member_id')
