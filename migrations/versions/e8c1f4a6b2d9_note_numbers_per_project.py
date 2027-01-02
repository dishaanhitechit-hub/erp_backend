"""numbers of debit and credit notes: DB/<project>/01 and CN/<project>/01

* notes that never stood in the accounts (Draft, Reback) get the new form: 001 of SIRO → CN/SIRO/01
* a submitted, approved, rejected or cancelled note keeps the number it was given and printed with
* unique per project, in the database

Revision ID: e8c1f4a6b2d9
Revises: d5b2f7c9e1a4
Create Date: 2027-01-02 11:00:00
"""
from alembic import op
import sqlalchemy as sa

revision = 'e8c1f4a6b2d9'
down_revision = 'd5b2f7c9e1a4'
branch_labels = None
depends_on = None

NOTES = (("debit_note", "DB"), ("credit_note", "CN"))


def renumber(conn):
    for name, short in NOTES:
        table, column = f"{name}_master", f"{name}_no"
        rows = conn.execute(sa.text(f"SELECT id, project_code, {column} AS no, workflow_status FROM {table} ORDER BY id")).fetchall()
        used = {(r.project_code, r.no) for r in rows}
        for r in rows:
            old = (r.no or "").strip()
            if r.workflow_status not in ("Draft", "Reback") or not old.isdigit():
                continue
            number = max(int(old), 1)
            while (r.project_code, f"{short}/{r.project_code}/{number:02d}") in used:
                number += 1
            new = f"{short}/{r.project_code}/{number:02d}"
            used.add((r.project_code, new))
            conn.execute(sa.text(f"UPDATE {table} SET {column} = :n WHERE id = :i"), {"n": new, "i": r.id})


def upgrade():
    renumber(op.get_bind())
    for name, short in NOTES:
        where = sa.text(f"substr({name}_no, 1, 3) = '{short}/'")
        # finds a number, the next number and the notes of a project; the unique one below guards new numbers only
        op.create_index(f"ix_{name}_project_no", f"{name}_master", ["project_code", f"{name}_no"])
        op.create_index(f"ux_{name}_project_no", f"{name}_master", ["project_code", f"{name}_no"], unique=True,
                        postgresql_where=where, sqlite_where=where)


def downgrade():
    for name, _ in NOTES:
        op.drop_index(f"ix_{name}_project_no", table_name=f"{name}_master")
        op.drop_index(f"ux_{name}_project_no", table_name=f"{name}_master")
