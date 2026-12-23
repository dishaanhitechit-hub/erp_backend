"""
Organization Structure (HRMS → Organization Structure).

org_positions    the company's chart, one for all projects: departments and posts (Admin 2 login)
                 and the designations inside the departments (HR)
org_assignments  who holds each position in which project (HR and Admin 2)
org_nodes        the older per-project trees. No longer edited: they only keep the task
                 access of people whose old designation is not moved to a position yet.

What the chart means for tasks: app/modules/hr/org/hierarchy.py
"""
from datetime import datetime

from app.extensions import db


class OrgNode(db.Model):
    """Older per-project tree: a role (designation + team) and the one it reports to."""
    __tablename__ = "org_nodes"

    id = db.Column(db.Integer, primary_key=True)
    project_id = db.Column(db.Integer, db.ForeignKey("projects.id", ondelete="CASCADE"), nullable=False, index=True)
    designation_id = db.Column(db.Integer, db.ForeignKey("designations.id", ondelete="CASCADE"), nullable=False)
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id", ondelete="CASCADE"), nullable=True)
    parent_id = db.Column(db.Integer, db.ForeignKey("org_nodes.id", ondelete="SET NULL"), nullable=True, index=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    # how far the card was dragged from its automatic place on the canvas (px). Relative, so the
    # branch below moves along and new positions still find room. Looks only, no meaning for access.
    offset_x = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    offset_y = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    # more looks only: 2 = drawn as a grandchild (one row lower, that level's colour) though it still
    # reports straight to parent_id; child_side = where the people below are drawn (NULL = automatic)
    level_gap = db.Column(db.Integer, nullable=False, default=1, server_default="1")
    child_side = db.Column(db.String(10))               # bottom | left | right

    updated_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    designation = db.relationship("Designation")
    team = db.relationship("Team")

    __table_args__ = (
        # a role sits in its project's tree once (team may be empty, so COALESCE)
        db.Index("uq_org_nodes_role", "project_id", "designation_id", db.text("COALESCE(team_id, 0)"), unique=True),
    )

    @property
    def role_key(self):
        return self.designation_id, self.team_id


class OrgPosition(db.Model):
    """One entry of the company's organization chart — the same chart for every project.

    kind "department"   Finance & Accounts, QA/QC …: a box that holds designations. No people itself.
    kind "designation"  a job people hold: inside a department (Accountant), or a post directly on
                        the line of command (MD, CEO, Project Coordinator, Site In-charge).

    designation + team is the "slot" that page rights (project_designation_permissions) and people
    (project_user_roles) are stored under, so it works with every permission check of the ERP.
    parent_id NULL = top of the company. The 1.1.3 numbers are worked out from the order.

    scope, on departments and posts (designations in a department follow it):
      organisation  one person for the whole organisation
      company       people work for every project, or for chosen ones
      project       people are always assigned to chosen projects"""
    __tablename__ = "org_positions"

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(12), nullable=False)
    name = db.Column(db.String(100))                                               # departments
    designation_id = db.Column(db.Integer, db.ForeignKey("designations.id"))       # designations
    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"), nullable=False)      # HO | SITE
    parent_id = db.Column(db.Integer, db.ForeignKey("org_positions.id", ondelete="SET NULL"), index=True)
    sort_order = db.Column(db.Integer, nullable=False, default=0, server_default="0")
    scope = db.Column(db.String(12))
    icon = db.Column(db.String(20), nullable=False, default="general", server_default="general")
    # JSON list of rights ("page.VIEW") a new project starts with; set by "all projects" in
    # Settings → Role & Designation
    default_rights = db.Column(db.Text)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow, onupdate=datetime.utcnow)

    designation = db.relationship("Designation")
    team = db.relationship("Team")

    __table_args__ = (
        db.UniqueConstraint("designation_id", "team_id", name="uq_org_position_slot"),
        db.CheckConstraint("(kind = 'department' AND name IS NOT NULL AND designation_id IS NULL) "
                           "OR (kind = 'designation' AND designation_id IS NOT NULL)", name="ck_org_position_kind"),
    )

    @property
    def is_department(self):
        return self.kind == "department"

    @property
    def slot(self):
        return self.designation_id, self.team_id


class OrgAssignment(db.Model):
    """Who holds a position, and in which project. project_id NULL = in every project,
    also the ones made later. project_user_roles is filled from here (positions.sync_roles)."""
    __tablename__ = "org_assignments"

    id = db.Column(db.Integer, primary_key=True)
    position_id = db.Column(db.Integer, db.ForeignKey("org_positions.id", ondelete="CASCADE"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    project_id = db.Column(db.Integer, db.ForeignKey("projects.id", ondelete="CASCADE"), index=True)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, nullable=False, default=datetime.utcnow)

    __table_args__ = (
        db.Index("uq_org_assignment", "position_id", "user_id", db.text("COALESCE(project_id, 0)"), unique=True),
    )
