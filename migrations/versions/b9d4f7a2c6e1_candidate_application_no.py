"""candidates: application number and private tracking key

People who already applied on the website get both, so HR can share their link.

Revision ID: b9d4f7a2c6e1
Revises: a6e2c9f4d1b8
Create Date: 2026-12-23
"""
import secrets

from alembic import op
import sqlalchemy as sa

revision = "b9d4f7a2c6e1"
down_revision = "a6e2c9f4d1b8"
branch_labels = None
depends_on = None

LETTERS = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"


def upgrade():
    with op.batch_alter_table("candidates") as b:
        b.add_column(sa.Column("application_no", sa.String(length=20), nullable=True))
        b.add_column(sa.Column("track_key", sa.String(length=64), nullable=True))
    conn = op.get_bind()
    used = set()
    for cid, year in conn.execute(sa.text(
            "SELECT id, EXTRACT(YEAR FROM COALESCE(applied_date, CURRENT_DATE))::int FROM candidates "
            "WHERE created_by = 'Website' ORDER BY id")).all():
        while True:
            no = f"DHT-{year % 100:02d}-" + "".join(secrets.choice(LETTERS) for _ in range(6))
            if no not in used:
                break
        used.add(no)
        conn.execute(sa.text("UPDATE candidates SET application_no = :n, track_key = :k WHERE id = :i"),
                     {"n": no, "k": secrets.token_urlsafe(24), "i": cid})
    op.create_index("ix_candidates_application_no", "candidates", ["application_no"], unique=True)
    op.create_index("ix_candidates_track_key", "candidates", ["track_key"], unique=True)


def downgrade():
    op.drop_index("ix_candidates_track_key", table_name="candidates")
    op.drop_index("ix_candidates_application_no", table_name="candidates")
    with op.batch_alter_table("candidates") as b:
        b.drop_column("track_key")
        b.drop_column("application_no")
