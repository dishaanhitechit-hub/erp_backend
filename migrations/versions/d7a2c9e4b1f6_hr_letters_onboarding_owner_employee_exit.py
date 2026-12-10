"""HR letters, onboarding task owner, employee exit / F&F

Revision ID: d7a2c9e4b1f6
Revises: c3f8a1d2e7b4
Create Date: 2026-12-10
"""
from alembic import op
import sqlalchemy as sa

revision = "d7a2c9e4b1f6"
down_revision = "c3f8a1d2e7b4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "hr_letters",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("letter_type", sa.String(20), nullable=False),
        sa.Column("ref_no", sa.String(40), unique=True),
        sa.Column("candidate_id", sa.Integer(), sa.ForeignKey("candidates.id")),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id")),
        sa.Column("letter_date", sa.Date()),
        sa.Column("status", sa.String(20), nullable=False, server_default="Draft"),
        sa.Column("details", sa.Text()),
        sa.Column("print_uuid", sa.String(36), unique=True),
        sa.Column("issued_at", sa.DateTime()),
        sa.Column("issued_by", sa.String(100)),
        sa.Column("responded_at", sa.DateTime()),
        sa.Column("response_remarks", sa.Text()),
        sa.Column("created_by", sa.String(100)),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_hr_letters_letter_type", "hr_letters", ["letter_type"])
    op.create_index("ix_hr_letters_candidate_id", "hr_letters", ["candidate_id"])
    op.create_index("ix_hr_letters_employee_id", "hr_letters", ["employee_id"])

    op.create_table(
        "employee_exits",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("exit_no", sa.String(40), unique=True),
        sa.Column("employee_id", sa.Integer(), sa.ForeignKey("employees.id"), nullable=False),
        sa.Column("exit_type", sa.String(30), nullable=False),
        sa.Column("resignation_date", sa.Date()),
        sa.Column("notice_days", sa.Integer()),
        sa.Column("last_working_day", sa.Date()),
        sa.Column("reason", sa.Text()),
        sa.Column("remarks", sa.Text()),
        sa.Column("leave_balance_days", sa.Numeric(6, 1)),
        sa.Column("clearance", sa.Text()),
        sa.Column("lines", sa.Text()),
        sa.Column("net_payable", sa.Numeric(14, 2)),
        sa.Column("status", sa.String(20), nullable=False, server_default="Draft"),
        sa.Column("submitted_by", sa.String(100)),
        sa.Column("submitted_at", sa.DateTime()),
        sa.Column("approved_by", sa.String(100)),
        sa.Column("approved_at", sa.DateTime()),
        sa.Column("paid_at", sa.DateTime()),
        sa.Column("payment_ref", sa.String(100)),
        sa.Column("print_uuid", sa.String(36), unique=True),
        sa.Column("created_by", sa.String(100)),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now()),
    )
    op.create_index("ix_employee_exits_employee_id", "employee_exits", ["employee_id"])

    op.add_column("onboarding_tasks", sa.Column("owner", sa.String(100)))
    op.add_column("onboarding_tasks", sa.Column("done_by", sa.String(100)))


def downgrade():
    op.drop_column("onboarding_tasks", "done_by")
    op.drop_column("onboarding_tasks", "owner")
    op.drop_index("ix_employee_exits_employee_id", table_name="employee_exits")
    op.drop_table("employee_exits")
    op.drop_index("ix_hr_letters_employee_id", table_name="hr_letters")
    op.drop_index("ix_hr_letters_candidate_id", table_name="hr_letters")
    op.drop_index("ix_hr_letters_letter_type", table_name="hr_letters")
    op.drop_table("hr_letters")
