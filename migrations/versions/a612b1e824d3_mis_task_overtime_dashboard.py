"""MIS task clock: overtime + Task Dashboard permission page

* mis_tasks.overtime_seconds / run_overtime — the task clock now counts only company working
  hours; time after hours is kept apart as overtime when the person chose to continue.
* feature page `mis_task_dashboard` (MIS → Task Dashboard) so super admin can grant it in
  Settings → Role & Designation: VIEW = dashboard, EDIT = also set the working hours.

Revision ID: a612b1e824d3
Revises: d2b7e4c8a913
Create Date: 2026-12-12 12:00:00.000000

"""
from alembic import op
import sqlalchemy as sa


revision = 'a612b1e824d3'
down_revision = 'd2b7e4c8a913'
branch_labels = None
depends_on = None


def upgrade():
    op.add_column('mis_tasks', sa.Column('overtime_seconds', sa.Integer(), nullable=False, server_default='0'))
    op.add_column('mis_tasks', sa.Column('run_overtime', sa.Boolean(), nullable=False, server_default=sa.false()))

    conn = op.get_bind()
    sub_id = conn.execute(sa.text(
        "SELECT submodule_id FROM feature_pages WHERE page_code IN ('to_do_list','task_tracker','self_task_all') "
        "ORDER BY id LIMIT 1")).scalar()
    if sub_id is not None:
        conn.execute(sa.text(
            "INSERT INTO feature_pages (submodule_id, page_name, page_code, route_path, is_menu_visible, sort_order) "
            "SELECT :s, 'Task Dashboard', 'mis_task_dashboard', '/task-management/dashboard', TRUE, 0 "
            "WHERE NOT EXISTS (SELECT 1 FROM feature_pages WHERE page_code = 'mis_task_dashboard')"), {"s": sub_id})


def downgrade():
    op.drop_column('mis_tasks', 'run_overtime')
    op.drop_column('mis_tasks', 'overtime_seconds')
    # the feature page is kept on purpose (role permissions may reference it)
