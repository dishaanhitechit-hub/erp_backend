"""gang members: active-gang switch + no. of people they can provide

Revision ID: e1b5d9c7a3f2
Revises: d7f9b1c3e5a8
Create Date: 2026-12-04 12:40:00

Backfill: a member whose gang is Active and already on a mobilization starts as an active
gang, and their capacity comes from that gang's strength.
"""
from alembic import op
import sqlalchemy as sa


revision = "e1b5d9c7a3f2"
down_revision = "d7f9b1c3e5a8"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("gang_members", sa.Column("gang_active", sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column("gang_members", sa.Column("capacity", sa.Integer(), nullable=True))
    op.execute("""
        UPDATE gang_members m
           SET gang_active = TRUE,
               capacity = COALESCE(m.capacity, g.strength)
          FROM labour_gangs g
         WHERE g.member_id = m.id
           AND g.status = 'Active'
           AND EXISTS (SELECT 1 FROM gang_mobilizations x WHERE x.gang_id = g.id)
    """)
    # one case for trades: first letter capital, the rest small (not undone by downgrade)
    op.execute(r"""
        UPDATE gang_members
           SET skill = NULLIF(upper(left(t, 1)) || lower(substr(t, 2)), '')
          FROM (SELECT id AS mid, regexp_replace(btrim(skill), '\s+', ' ', 'g') AS t
                  FROM gang_members WHERE skill IS NOT NULL) s
         WHERE gang_members.id = s.mid
    """)


def downgrade():
    op.drop_column("gang_members", "capacity")
    op.drop_column("gang_members", "gang_active")
