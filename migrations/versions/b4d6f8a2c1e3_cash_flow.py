"""Cash Flow: saved weekly ranges + register the page

  * table cash_flow_weeks (scope = 'ALL' or project_code, month 'YYYY-MM', W1..W5)
  * feature_pages 'cash_flow' (route /finance-management/account/cash-flow), in the
    same sub-module as the other Finance › Accounts pages

Revision ID: b4d6f8a2c1e3
Revises: a3c5e7f9b2d4
Create Date: 2026-12-02
"""
from alembic import op
import sqlalchemy as sa

revision = "b4d6f8a2c1e3"
down_revision = "a3c5e7f9b2d4"
branch_labels = None
depends_on = None

_SIBLINGS = ("fund_head", "bank_statement", "receipt", "payment", "contra", "journal", "sale", "purchases")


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
    op.create_table(
        "cash_flow_weeks",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("scope", sa.String(50), nullable=False),
        sa.Column("month", sa.String(7), nullable=False),
        sa.Column("week_no", sa.Integer(), nullable=False),
        sa.Column("start_date", sa.Date(), nullable=False),
        sa.Column("end_date", sa.Date(), nullable=False),
        sa.Column("updated_by", sa.Integer(), sa.ForeignKey("users.id"), nullable=True),
        sa.Column("updated_at", sa.DateTime(), nullable=True),
        sa.UniqueConstraint("scope", "month", "week_no", name="uq_cash_flow_week"),
    )
    op.create_index("ix_cash_flow_weeks_scope", "cash_flow_weeks", ["scope"])

    conn = op.get_bind()
    if not conn.execute(sa.text("SELECT 1 FROM feature_pages WHERE page_code = 'cash_flow'")).fetchone():
        conn.execute(sa.text(
            """INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
            VALUES (:sid, 'Cash Flow', 'cash_flow', '/finance-management/account/cash-flow', TRUE, 100)"""
        ), {"sid": _submodule_id(conn)})


def downgrade():
    op.drop_index("ix_cash_flow_weeks_scope", table_name="cash_flow_weeks")
    op.drop_table("cash_flow_weeks")
    # feature page kept on purpose: permissions may reference it
