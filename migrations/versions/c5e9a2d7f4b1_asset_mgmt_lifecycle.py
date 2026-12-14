"""asset management P3: custody (issue / return), maintenance, disposal

Additive only (ASSET_MANAGEMENT_PLAN.md §11 "P3 design"):
  * asset_units: custodian_type, custodian_employee_id, custodian_name
  * asset_custody(+lines), asset_custody_returns(+lines)
  * asset_maintenance
  * asset_disposals(+lines)
  * feature pages am_daily_issue_return / am_maintenance_repair /
    am_depreciation_disposal (only if missing — they exist as sidebar pages)
    and approval module am_depreciation_disposal

Revision ID: c5e9a2d7f4b1
Revises: b8d4e2f6a1c3
"""
import sqlalchemy as sa
from alembic import op

revision = "c5e9a2d7f4b1"
down_revision = "b8d4e2f6a1c3"
branch_labels = None
depends_on = None

NUM = sa.Numeric(14, 3)


def _tables():
    return set(sa.inspect(op.get_bind()).get_table_names())


def _cols(table):
    return {c["name"] for c in sa.inspect(op.get_bind()).get_columns(table)}


def _workflow_cols():
    return [
        sa.Column("workflow_status", sa.String(30), server_default="Draft"),
        sa.Column("status", sa.String(30), server_default="Active"),
        sa.Column("current_level", sa.Integer, server_default="0"),
        sa.Column("locked", sa.Boolean, server_default=sa.false()),
        sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("updated_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("submitted_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("approved_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("rejected_by", sa.Integer, sa.ForeignKey("users.id")),
        sa.Column("created_at", sa.DateTime),
        sa.Column("updated_at", sa.DateTime),
        sa.Column("submitted_at", sa.DateTime),
        sa.Column("final_approved_at", sa.DateTime),
        sa.Column("rejected_at", sa.DateTime),
        sa.Column("correction_sent_at", sa.DateTime),
    ]


def upgrade():
    tables = _tables()
    proj = lambda: sa.ForeignKey("projects.project_code")  # noqa: E731

    have = _cols("asset_units")
    if "custodian_type" not in have:
        op.add_column("asset_units", sa.Column("custodian_type", sa.String(10), nullable=True))
    if "custodian_employee_id" not in have:
        op.add_column("asset_units", sa.Column("custodian_employee_id", sa.Integer,
                                               sa.ForeignKey("employees.id"), nullable=True))
    if "custodian_name" not in have:
        op.add_column("asset_units", sa.Column("custodian_name", sa.String(150), nullable=True))

    if "asset_custody" not in tables:
        op.create_table(
            "asset_custody",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("custody_no", sa.String(30), nullable=False, unique=True),
            sa.Column("project_code", sa.String(50), proj(), nullable=False, index=True),
            sa.Column("issue_date", sa.Date, nullable=False),
            sa.Column("custodian_type", sa.String(10), nullable=False),
            sa.Column("employee_id", sa.Integer, sa.ForeignKey("employees.id"), nullable=True),
            sa.Column("custodian_name", sa.String(150), nullable=False),
            sa.Column("location", sa.String(150)),
            sa.Column("purpose", sa.String(500)),
            sa.Column("expected_return_date", sa.Date),
            sa.Column("status", sa.String(20), nullable=False, server_default="OPEN"),
            sa.Column("remarks", sa.Text),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("created_at", sa.DateTime),
            sa.Column("updated_at", sa.DateTime),
            sa.Column("cancelled_by", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("cancelled_at", sa.DateTime),
            sa.Column("cancel_remarks", sa.Text),
            sa.CheckConstraint("custodian_type IN ('EMPLOYEE', 'OTHER')", name="ck_asset_custody_type"),
            sa.CheckConstraint("custodian_type <> 'EMPLOYEE' OR employee_id IS NOT NULL",
                               name="ck_asset_custody_employee"),
        )
    if "asset_custody_lines" not in tables:
        op.create_table(
            "asset_custody_lines",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("custody_id", sa.Integer, sa.ForeignKey("asset_custody.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"), nullable=False),
            sa.Column("batch_id", sa.Integer, sa.ForeignKey("asset_batches.id"), nullable=False),
            sa.Column("unit_id", sa.Integer, sa.ForeignKey("asset_units.id"), nullable=True),
            sa.Column("owner_project_code", sa.String(50), proj(), nullable=False),
            sa.Column("qty", NUM, nullable=False),
            sa.Column("qty_returned", NUM, nullable=False, server_default="0"),
            sa.Column("qty_damaged", NUM, nullable=False, server_default="0"),
            sa.CheckConstraint("qty > 0", name="ck_asset_custody_line_qty"),
            sa.CheckConstraint("qty_returned >= 0 AND qty_returned <= qty", name="ck_asset_custody_line_ret"),
            sa.CheckConstraint("qty_damaged >= 0 AND qty_damaged <= qty_returned", name="ck_asset_custody_line_dmg"),
        )
    if "asset_custody_returns" not in tables:
        op.create_table(
            "asset_custody_returns",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("custody_id", sa.Integer, sa.ForeignKey("asset_custody.id"), nullable=False, index=True),
            sa.Column("return_date", sa.Date, nullable=False),
            sa.Column("remarks", sa.Text),
            sa.Column("is_reversed", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("created_at", sa.DateTime),
        )
    if "asset_custody_return_lines" not in tables:
        op.create_table(
            "asset_custody_return_lines",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("return_id", sa.Integer, sa.ForeignKey("asset_custody_returns.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("custody_line_id", sa.Integer, sa.ForeignKey("asset_custody_lines.id"), nullable=False),
            sa.Column("qty", NUM, nullable=False),
            sa.Column("damaged", sa.Boolean, nullable=False, server_default=sa.false()),
            sa.Column("remark", sa.String(500)),
            sa.CheckConstraint("qty > 0", name="ck_asset_custody_ret_line_qty"),
        )
    if "asset_maintenance" not in tables:
        op.create_table(
            "asset_maintenance",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("maint_no", sa.String(30), nullable=False, unique=True),
            sa.Column("project_code", sa.String(50), proj(), nullable=False, index=True),
            sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"), nullable=False, index=True),
            sa.Column("batch_id", sa.Integer, sa.ForeignKey("asset_batches.id"), nullable=False),
            sa.Column("unit_id", sa.Integer, sa.ForeignKey("asset_units.id"), nullable=True, index=True),
            sa.Column("owner_project_code", sa.String(50), proj(), nullable=False),
            sa.Column("qty", NUM, nullable=False),
            sa.Column("from_bucket", sa.String(20), nullable=False),
            sa.Column("maint_type", sa.String(20), nullable=False),
            sa.Column("done_by", sa.String(10), nullable=False, server_default="IN_HOUSE"),
            sa.Column("vendor_name", sa.String(200)),
            sa.Column("order_ref", sa.String(100)),
            sa.Column("start_date", sa.Date, nullable=False),
            sa.Column("problem", sa.Text),
            sa.Column("status", sa.String(20), nullable=False, server_default="OPEN"),
            sa.Column("end_date", sa.Date),
            sa.Column("outcome", sa.String(20)),
            sa.Column("work_done", sa.Text),
            sa.Column("downtime_hours", sa.Numeric(10, 2)),
            sa.Column("cost", sa.Numeric(14, 2)),
            sa.Column("next_service_due", sa.Date),
            sa.Column("created_by", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("created_at", sa.DateTime),
            sa.Column("closed_by", sa.Integer, sa.ForeignKey("users.id")),
            sa.Column("closed_at", sa.DateTime),
            sa.Column("updated_at", sa.DateTime),
            sa.CheckConstraint("qty > 0", name="ck_asset_maint_qty"),
            sa.CheckConstraint("from_bucket IN ('AVAILABLE', 'DAMAGED')", name="ck_asset_maint_from"),
            sa.CheckConstraint("maint_type IN ('PREVENTIVE', 'BREAKDOWN')", name="ck_asset_maint_type"),
            sa.CheckConstraint("done_by IN ('IN_HOUSE', 'VENDOR')", name="ck_asset_maint_by"),
        )
    if "asset_disposals" not in tables:
        op.create_table(
            "asset_disposals",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("disposal_no", sa.String(30), nullable=False, unique=True),
            sa.Column("disposal_uuid", sa.String(36), nullable=False, unique=True, index=True),
            sa.Column("project_code", sa.String(50), proj(), nullable=False, index=True),
            sa.Column("disposal_date", sa.Date, nullable=False),
            sa.Column("disposal_type", sa.String(20), nullable=False),
            sa.Column("reason", sa.Text),
            sa.Column("buyer_name", sa.String(200)),
            sa.Column("expected_proceeds", sa.Numeric(14, 2)),
            sa.Column("source_incident_id", sa.Integer, sa.ForeignKey("asset_loan_incidents.id"),
                      nullable=True, index=True),
            sa.Column("total_value", sa.Numeric(14, 2)),
            *_workflow_cols(),
            sa.CheckConstraint("disposal_type IN ('SCRAP', 'SALE', 'WRITE_OFF')", name="ck_asset_disposal_type"),
        )
    if "asset_disposal_lines" not in tables:
        op.create_table(
            "asset_disposal_lines",
            sa.Column("id", sa.Integer, primary_key=True),
            sa.Column("disposal_id", sa.Integer, sa.ForeignKey("asset_disposals.id", ondelete="CASCADE"),
                      nullable=False, index=True),
            sa.Column("asset_code", sa.String(50), sa.ForeignKey("assets.asset_code"), nullable=False),
            sa.Column("batch_id", sa.Integer, sa.ForeignKey("asset_batches.id"), nullable=False),
            sa.Column("unit_id", sa.Integer, sa.ForeignKey("asset_units.id"), nullable=True),
            sa.Column("from_bucket", sa.String(20), nullable=True),
            sa.Column("qty", NUM, nullable=False),
            sa.Column("unit_cost", sa.Numeric(14, 2)),
            sa.Column("amount", sa.Numeric(14, 2)),
            sa.Column("remarks", sa.String(500)),
            sa.CheckConstraint("qty > 0", name="ck_asset_disposal_line_qty"),
            sa.CheckConstraint("from_bucket IS NULL OR from_bucket IN ('AVAILABLE', 'DAMAGED')",
                               name="ck_asset_disposal_line_from"),
        )

    conn = op.get_bind()
    for code, name, path, order in (
            ("am_daily_issue_return", "Asset Custody (Issue / Return)", "/asset-management/daily-issue-return", 20),
            ("am_maintenance_repair", "Maintenance & Repair", "/asset-management/maintenance-repair", 21),
            ("am_depreciation_disposal", "Asset Disposal", "/asset-management/depreciation-disposal", 22)):
        conn.execute(sa.text("""
            INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
            SELECT fp.submodule_id, :name, :code, :path, TRUE, COALESCE(fp.sort_order, 0) + :ord
            FROM feature_pages fp
            WHERE fp.page_code = 'am_asset_register'
              AND NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = :code)
            LIMIT 1"""), {"name": name, "code": code, "path": path, "ord": order})
    conn.execute(sa.text("""
        INSERT INTO module_master (module_code, module_name, status)
        SELECT 'am_depreciation_disposal', 'Asset Disposal', 'Active'
        WHERE NOT EXISTS (SELECT 1 FROM module_master WHERE module_code = 'am_depreciation_disposal')"""))


def downgrade():
    tables = _tables()
    for t in ("asset_disposal_lines", "asset_disposals", "asset_maintenance", "asset_custody_return_lines",
              "asset_custody_returns", "asset_custody_lines", "asset_custody"):
        if t in tables:
            op.drop_table(t)
    have = _cols("asset_units")
    for c in ("custodian_name", "custodian_employee_id", "custodian_type"):
        if c in have:
            op.drop_column("asset_units", c)
    # feature_pages / module_master rows are left in place (they may have existed before P3)
