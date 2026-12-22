"""
Organization Structure — one tree of roles per project (HRMS → Organization Structure).

A node is a role of the project: designation + team, exactly as set in
Settings → Role & Designation. The PEOPLE of a node are never stored here; they are read
from project_user_roles, so changing the user of a designation moves the access with it.

parent_id NULL = top level. Several top-level nodes are allowed.
What the tree means for tasks: app/modules/hr/org/hierarchy.py
"""
from datetime import datetime

from app.extensions import db


class OrgNode(db.Model):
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
