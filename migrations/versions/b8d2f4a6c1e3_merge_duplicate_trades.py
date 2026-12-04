"""merge trades that are the same but spelled differently ("Unskil" / "Unskill", "Mason" / "masons")

One spelling per trade across the whole gang pipeline, so lists, filters and requirement
matching all agree:
  gang_members.skill, labour_gangs.trade, mob_requirements.skill,
  gang_mobilizations.skill, gang_mobilizations.trade
Kept spelling: the fixed Gang Tracker trade if it matches, else the one used on most rows.
Two lines of one requirement that end up with the same trade are folded into one
(manpower added up; gangs and history moved to the line that is kept).
Not undone by downgrade.

Revision ID: b8d2f4a6c1e3
Revises: a3c7e9b2d4f6
Create Date: 2026-12-04 20:00:00.000000

"""
import re
from collections import Counter, defaultdict

from alembic import op
import sqlalchemy as sa

revision = "b8d2f4a6c1e3"
down_revision = "a3c7e9b2d4f6"
branch_labels = None
depends_on = None

# same as app.models.gang_tracker (copied: a migration must not change when the app does)
FIXED = ("Electrician", "Plumber", "Welder", "Mason", "Carpenter", "Painter",
         "Helper", "Supervisor", "Driver", "Fitter", "Scaffolder")
COLS = (("gang_members", "skill"), ("labour_gangs", "trade"), ("mob_requirements", "skill"),
        ("gang_mobilizations", "skill"), ("gang_mobilizations", "trade"))


def _case(v):
    s = " ".join(str(v or "").split())[:100]
    return s[:1].upper() + s[1:].lower()


def _key(v):
    s = re.sub(r"[^0-9a-z]", "", str(v or "").lower())
    s = re.sub(r"(.)\1+", r"\1", s)
    return s[:-1] if len(s) > 3 and s.endswith("s") else s


def upgrade():
    conn = op.get_bind()

    raw = Counter()        # exact stored value → rows
    for t, c in COLS:
        for v, n in conn.execute(sa.text(f"SELECT {c}, count(*) FROM {t} WHERE {c} IS NOT NULL GROUP BY 1")):
            raw[v] += n

    spellings = defaultdict(Counter)   # key → {cased spelling: rows}
    for v, n in raw.items():
        if _key(v):
            spellings[_key(v)][_case(v)] += n
    keep = {}
    for k, cnt in spellings.items():
        fixed = [f for f in FIXED if _key(f) == k]
        keep[k] = fixed[0] if fixed else sorted(cnt.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0]))[0][0]

    for v in raw:
        k = _key(v)
        if k and keep[k] != v:
            for t, c in COLS:
                conn.execute(sa.text(f"UPDATE {t} SET {c} = :new WHERE {c} = :old"), {"new": keep[k], "old": v})

    # one line per trade within a requirement
    dups = conn.execute(sa.text("""
        SELECT set_id, skill, array_agg(id ORDER BY id) AS ids
          FROM mob_requirements WHERE set_id IS NOT NULL
         GROUP BY set_id, skill HAVING count(*) > 1
    """)).fetchall()
    for _set_id, _skill, ids in dups:
        main, rest = ids[0], list(ids[1:])
        p = {"main": main, "rest": rest}
        conn.execute(sa.text("""
            UPDATE mob_requirements m
               SET required = (SELECT COALESCE(sum(required), 0) FROM mob_requirements WHERE id = :main OR id = ANY(:rest)),
                   required_by = (SELECT min(required_by) FROM mob_requirements WHERE id = :main OR id = ANY(:rest))
             WHERE m.id = :main
        """), p)
        conn.execute(sa.text("UPDATE gang_mobilizations SET requirement_id = :main WHERE requirement_id = ANY(:rest)"), p)
        conn.execute(sa.text("UPDATE mob_requirement_history SET requirement_id = :main WHERE requirement_id = ANY(:rest)"), p)
        conn.execute(sa.text("DELETE FROM mob_requirements WHERE id = ANY(:rest)"), p)


def downgrade():
    pass   # merged spellings cannot be told apart again
