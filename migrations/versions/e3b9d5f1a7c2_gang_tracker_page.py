"""register the Gang Tracker permission page (hr_gang_tracker)

The menu and Settings > Roles use page code hr_gang_tracker, but no feature_pages row
existed, so the right could not be saved and the menu item stayed hidden.

Revision ID: e3b9d5f1a7c2
Revises: c8e1a3b5d7f9
Create Date: 2026-12-23
"""
from alembic import op
import sqlalchemy as sa


revision = "e3b9d5f1a7c2"
down_revision = "c8e1a3b5d7f9"
branch_labels = None
depends_on = None


def upgrade():
    conn = op.get_bind()
    # same sub-module as the other Contact Dairy pages, else any Resources Management page
    sub_id = conn.execute(sa.text(
        "SELECT submodule_id FROM feature_pages WHERE page_code IN "
        "('contact_dairy_plant_machinery','contact_dairy_work_force','contact_dairy_materials','indent') "
        "ORDER BY (page_code = 'indent'), id LIMIT 1")).scalar()
    if sub_id is None:
        main_id = conn.execute(sa.text(
            "SELECT id FROM main_modules WHERE module_name = 'Resources Management'")).scalar() or conn.execute(sa.text(
            "INSERT INTO main_modules (module_name, icon) VALUES ('Resources Management', 'Users') RETURNING id")).scalar()
        sub_id = conn.execute(sa.text(
            "INSERT INTO sub_modules (main_module_id, submodule_name) VALUES (:m, 'Contact Dairy') RETURNING id"),
            {"m": main_id}).scalar()
    conn.execute(sa.text(
        "INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order) "
        "SELECT :s, 'Gang Tracker', 'hr_gang_tracker', '/resource-management/contact-dairy/gang-tracker', TRUE, 99 "
        "WHERE NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = 'hr_gang_tracker')"), {"s": sub_id})


def downgrade():
    # row kept on purpose: saved permissions may reference it
    pass
