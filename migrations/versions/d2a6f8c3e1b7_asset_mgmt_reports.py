"""Asset Management P4: company-wide reports page + app settings

Additive and idempotent. Adds the feature page am_asset_reports_org next to
am_asset_register (only if missing) and the WhatsApp switch for asset alerts
(off). No tables.

Revision ID: d2a6f8c3e1b7
Revises: c5e9a2d7f4b1
"""
import sqlalchemy as sa
from alembic import op

revision = "d2a6f8c3e1b7"
down_revision = "c5e9a2d7f4b1"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    conn.execute(sa.text("""
        INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order)
        SELECT fp.submodule_id, 'Asset Reports (Company)', 'am_asset_reports_org',
               '/asset-management/org-dashboard', TRUE, COALESCE(fp.sort_order, 0) + 25
        FROM feature_pages fp
        WHERE fp.page_code = 'am_asset_register'
          AND NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = 'am_asset_reports_org')
        LIMIT 1"""))
    insp = sa.inspect(conn)
    if "app_setting" in insp.get_table_names():
        conn.execute(sa.text("""
            INSERT INTO app_setting (key, value)
            SELECT 'asset_alerts_whatsapp', CAST('{"enabled": false}' AS JSON)
            WHERE NOT EXISTS (SELECT 1 FROM app_setting WHERE key = 'asset_alerts_whatsapp')"""))


def downgrade():
    # Rows are left in place: permissions may already point at the page.
    pass
