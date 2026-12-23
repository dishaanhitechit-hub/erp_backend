from app.extensions import db


def designation_key(name):
    """Name as compared for uniqueness: case and extra spaces do not count,
    so "Site  Engineer" and "site engineer" are the same designation."""
    return " ".join(str(name or "").split()).lower()


class ProjectTeam(db.Model):
    """One designation of one project, in its HO or SITE section. Only designations from before
    the organization chart (org_positions) are kept here."""
    __tablename__ = "project_teams"

    id = db.Column(db.Integer, primary_key=True)

    project_id = db.Column(db.Integer, db.ForeignKey("projects.id"))
    designation_id = db.Column(db.Integer, db.ForeignKey("designations.id"))

    team_id = db.Column(db.Integer, db.ForeignKey("teams.id"))  # "SITE 2", "HO 1"

    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True)

    # designation_key(name), unique per project + section (index below). Rows that were
    # already duplicated before this rule hold "<key>#dup<id>" until they are renamed.
    name_key = db.Column(db.String(160), nullable=True)

    # NOT USED: reporting lines live in org_nodes (app/models/orgStructure.py). The two
    # columns were created by migration b8d4e1f7a3c6 and are kept until they are dropped.
    parent_id = db.Column(
        db.Integer,
        db.ForeignKey("project_teams.id", name="fk_project_teams_parent", ondelete="SET NULL"),
        nullable=True,
    )
    sort_order = db.Column(db.Integer, nullable=True)

    # relationships
    project = db.relationship("Project", backref="teams")
    designation = db.relationship("Designation")
    user = db.relationship("User")
    team = db.relationship("Team")

    __table_args__ = (
        db.UniqueConstraint("project_id", "team_id", "name_key", name="uq_project_team_name"),
        db.Index("idx_project_teams_parent", "parent_id"),
    )
