"""HR circulars and notices: records, recipients, who has read them, and the two permission pages

Revision ID: c7e5a1b8d3f2
Revises: b9d4f7a2c6e1
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa

revision = "c7e5a1b8d3f2"
down_revision = "b9d4f7a2c6e1"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "hr_notices",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("kind", sa.String(20), nullable=False),
        sa.Column("ref_no", sa.String(40), nullable=False, unique=True),
        sa.Column("title", sa.String(200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("status", sa.String(20), nullable=False),
        sa.Column("audience", sa.String(20), nullable=False),
        sa.Column("show_until", sa.Date()),
        sa.Column("on_website", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("send_whatsapp", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("created_by", sa.String(100)),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("published_by", sa.String(100)),
        sa.Column("published_at", sa.DateTime()),
        sa.Column("withdrawn_at", sa.DateTime()),
    )
    op.create_index("ix_hr_notices_kind", "hr_notices", ["kind"])
    op.create_index("ix_hr_notices_status", "hr_notices", ["status"])
    op.create_table(
        "hr_notice_recipients",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("notice_id", sa.Integer(), sa.ForeignKey("hr_notices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False),
        sa.Column("phone", sa.String(20)),
        sa.UniqueConstraint("notice_id", "employee_id", name="uq_hr_notice_recipient"),
    )
    op.create_index("ix_hr_notice_recipients_notice_id", "hr_notice_recipients", ["notice_id"])
    op.create_index("ix_hr_notice_recipients_employee_id", "hr_notice_recipients", ["employee_id"])
    op.create_table(
        "hr_notice_reads",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("notice_id", sa.Integer(), sa.ForeignKey("hr_notices.id", ondelete="CASCADE"), nullable=False),
        sa.Column("user_id", sa.Integer(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("read_at", sa.DateTime(), server_default=sa.func.now()),
        sa.UniqueConstraint("notice_id", "user_id", name="uq_hr_notice_read"),
    )
    op.create_index("ix_hr_notice_reads_notice_id", "hr_notice_reads", ["notice_id"])
    op.create_index("ix_hr_notice_reads_user_id", "hr_notice_reads", ["user_id"])

    # the rights can only be given when the page rows exist
    conn = op.get_bind()
    sub_id = conn.execute(sa.text(
        "SELECT submodule_id FROM feature_pages WHERE page_code IN "
        "('circular','notice','employee_management','recruitment','leave') ORDER BY id LIMIT 1")).scalar()
    if sub_id is None:
        main_id = conn.execute(sa.text("SELECT id FROM main_modules WHERE module_name = 'HRMS'")).scalar() or conn.execute(
            sa.text("INSERT INTO main_modules (module_name, icon) VALUES ('HRMS', 'Users') RETURNING id")).scalar()
        sub_id = conn.execute(sa.text(
            "INSERT INTO sub_modules (main_module_id, submodule_name) VALUES (:m, 'HRMS') RETURNING id"), {"m": main_id}).scalar()
    for name, code in (("Circular", "circular"), ("Notice", "notice")):
        conn.execute(sa.text(
            "INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order) "
            "SELECT :s, CAST(:n AS varchar), CAST(:c AS varchar), CAST(:r AS varchar), TRUE, 99 "
            "WHERE NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = CAST(:c AS varchar))"),
            {"s": sub_id, "n": name, "c": code, "r": f"/hr-management/{code}"})


def downgrade():
    # the permission pages stay: rights may already use them
    op.drop_table("hr_notice_reads")
    op.drop_table("hr_notice_recipients")
    op.drop_table("hr_notices")
