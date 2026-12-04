"""gang members: communication status, linked status Interested / Not interested

  * gang_members + comm_status (Talk scheduled / Yet to be confirmed / Plan for site visit / Plan for office discussion)
  * gang_members.status is now the linked status: Talking → Interested, Inactive → Not interested
  * trades in one case: first letter capital, the rest small (same as in e1b5d9c7a3f2; safe to run again)

Revision ID: a3c7e9b2d4f6
Revises: f4a8c2e6b1d9
Create Date: 2026-12-04 18:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = "a3c7e9b2d4f6"
down_revision = "f4a8c2e6b1d9"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("gang_members", sa.Column("comm_status", sa.String(40), nullable=True))
    op.execute("UPDATE gang_members SET status = 'Interested' WHERE status IS NULL OR status IN ('Talking', '')")
    op.execute("UPDATE gang_members SET status = 'Not interested' WHERE status = 'Inactive'")
    op.execute(r"""
        UPDATE gang_members
           SET skill = NULLIF(upper(left(t, 1)) || lower(substr(t, 2)), '')
          FROM (SELECT id AS mid, regexp_replace(btrim(skill), '\s+', ' ', 'g') AS t
                  FROM gang_members WHERE skill IS NOT NULL) s
         WHERE gang_members.id = s.mid
    """)


def downgrade():
    op.execute("UPDATE gang_members SET status = 'Inactive' WHERE status = 'Not interested'")
    op.drop_column("gang_members", "comm_status")
