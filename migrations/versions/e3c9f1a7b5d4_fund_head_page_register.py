"""register the Fund Heads page + approval module (always)

c1f7a9d3e5b2 only added the 'fund_head' feature page when a page with code
'payment' existed; on live it did not, so Fund Heads could not be given
permissions. This one always registers it:

  * sub-module: the one holding bank_statement / receipt / payment / contra /
    journal (Finance › Accounts), else an 'Accounts' sub-module under
    'Finance Management' (created if missing)
  * feature_pages 'fund_head'  (route /finance-management/account/fund-heads)
  * module_master 'fund_head'  (approval paths for Fund Head Transfers)

Idempotent — does nothing for rows that already exist.

Revision ID: e3c9f1a7b5d4
Revises: d2b8e4f6a1c3
Create Date: 2026-11-30 10:00:00.000000

"""
from alembic import op
import sqlalchemy as sa

revision = 'e3c9f1a7b5d4'
down_revision = 'd2b8e4f6a1c3'
branch_labels = None
depends_on = None

_SIBLINGS = ('bank_statement', 'receipt', 'payment', 'contra', 'journal', 'petty_cash')


def _submodule_id(conn):
    for code in _SIBLINGS:
        row = conn.execute(sa.text("SELECT submodule_id FROM feature_pages WHERE page_code = :c LIMIT 1"),
                           {"c": code}).fetchone()
        if row:
            return row[0]
    main = conn.execute(sa.text(
        "SELECT id FROM main_modules WHERE module_name = 'Finance Management' LIMIT 1")).fetchone()
    if not main:
        main = conn.execute(sa.text(
            "INSERT INTO main_modules (module_name, icon) VALUES ('Finance Management', 'Wallet') RETURNING id")).fetchone()
    sub = conn.execute(sa.text(
        "SELECT id FROM sub_modules WHERE main_module_id = :m AND submodule_name = 'Accounts' LIMIT 1"),
        {"m": main[0]}).fetchone()
    if not sub:
        sub = conn.execute(sa.text(
            "INSERT INTO sub_modules (main_module_id, submodule_name) VALUES (:m, 'Accounts') RETURNING id"),
            {"m": main[0]}).fetchone()
    return sub[0]


def upgrade():
    conn = op.get_bind()
    exists = conn.execute(sa.text("SELECT 1 FROM feature_pages WHERE page_code = 'fund_head'")).fetchone()
    if not exists:
        conn.execute(sa.text(
            """INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
            VALUES (:sid, 'Fund Heads', 'fund_head', '/finance-management/account/fund-heads', TRUE, 99)"""
        ), {"sid": _submodule_id(conn)})
    conn.execute(sa.text(
        """INSERT INTO module_master (module_code, module_name, status)
        SELECT 'fund_head', 'Fund Heads', 'Active'
        WHERE NOT EXISTS (SELECT 1 FROM module_master WHERE module_code = 'fund_head')"""
    ))


def downgrade():
    # rows kept on purpose: permissions / approval paths may reference them
    pass
