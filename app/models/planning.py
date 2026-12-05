"""Planning: L1 Schedule, Monthly / Micro plan, Promise Schedule, Job Achievement.

Activities come from an Approved Sale Order's lines. They are joined across
tables by ``activity_key`` ("boq:<id>" / "non_boq:<id>") instead of row ids, so a
revised L1 or monthly plan keeps every target and progress entry made before.
See PLANNING_PLAN.md.
"""
from datetime import datetime

from app.extensions import db


class _Workflow:
    """Approval-path columns (same meaning as BudgetMaster)."""
    workflow_status = db.Column(db.String(30), default="Draft")
    status = db.Column(db.String(30), default="Active")
    current_level = db.Column(db.Integer, default=0)
    locked = db.Column(db.Boolean, default=False)

    revision_no = db.Column(db.Integer, default=0, nullable=False)
    is_current = db.Column(db.Boolean, default=False, nullable=False)  # latest Approved revision
    remarks = db.Column(db.Text)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    submitted_at = db.Column(db.DateTime)
    final_approved_at = db.Column(db.DateTime)
    rejected_at = db.Column(db.DateTime)
    correction_sent_at = db.Column(db.DateTime)


class PlanL1Schedule(_Workflow, db.Model):
    __tablename__ = "plan_l1_schedules"

    id = db.Column(db.Integer, primary_key=True)
    l1_no = db.Column(db.String(50), unique=True, nullable=False)
    l1_uuid = db.Column(db.String(36), unique=True, nullable=False, index=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False, index=True)
    sale_order_id = db.Column(db.Integer, db.ForeignKey("og_sale_order_master.id"), nullable=False, index=True)
    sale_order_no = db.Column(db.String(50))        # snapshot (ERP no)
    sale_order_title = db.Column(db.String(200))    # snapshot
    title = db.Column(db.String(200))
    parent_id = db.Column(db.Integer, db.ForeignKey("plan_l1_schedules.id"))

    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    submitted_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    approved_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    rejected_by = db.Column(db.Integer, db.ForeignKey("users.id"))

    activities = db.relationship("PlanL1Activity", backref="l1", cascade="all,delete-orphan",
                                 order_by="PlanL1Activity.sl_no")
    creator = db.relationship("User", foreign_keys=[created_by])


class PlanL1Activity(db.Model):
    __tablename__ = "plan_l1_activities"

    id = db.Column(db.Integer, primary_key=True)
    l1_id = db.Column(db.Integer, db.ForeignKey("plan_l1_schedules.id", ondelete="CASCADE"), nullable=False, index=True)
    sl_no = db.Column(db.Integer, nullable=False)
    activity_key = db.Column(db.String(40), nullable=False)   # "boq:<id>" | "non_boq:<id>"
    item_type = db.Column(db.String(10), nullable=False)      # boq | non_boq
    so_item_id = db.Column(db.Integer, nullable=False)
    item_code = db.Column(db.String(50))
    item_name = db.Column(db.String(2000))
    unit = db.Column(db.String(30))
    order_qty = db.Column(db.Numeric(17, 4), default=0)
    rate = db.Column(db.Numeric(17, 4), default=0)
    planned_qty = db.Column(db.Numeric(17, 4), default=0, nullable=False)
    planned_start = db.Column(db.Date)
    planned_finish = db.Column(db.Date)
    location = db.Column(db.String(200))
    remarks = db.Column(db.Text)


class PlanMonthlyPlan(_Workflow, db.Model):
    __tablename__ = "plan_monthly_plans"

    id = db.Column(db.Integer, primary_key=True)
    monthly_no = db.Column(db.String(50), unique=True, nullable=False)
    monthly_uuid = db.Column(db.String(36), unique=True, nullable=False, index=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False, index=True)
    plan_month = db.Column(db.Date, nullable=False)   # 1st of the month
    parent_id = db.Column(db.Integer, db.ForeignKey("plan_monthly_plans.id"))

    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    submitted_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    approved_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    rejected_by = db.Column(db.Integer, db.ForeignKey("users.id"))

    items = db.relationship("PlanMonthlyItem", backref="plan", cascade="all,delete-orphan",
                            order_by="PlanMonthlyItem.sl_no")
    creator = db.relationship("User", foreign_keys=[created_by])


class PlanMonthlyItem(db.Model):
    __tablename__ = "plan_monthly_items"

    id = db.Column(db.Integer, primary_key=True)
    monthly_id = db.Column(db.Integer, db.ForeignKey("plan_monthly_plans.id", ondelete="CASCADE"), nullable=False, index=True)
    sl_no = db.Column(db.Integer, nullable=False)
    activity_key = db.Column(db.String(40), nullable=False)
    item_code = db.Column(db.String(50))
    item_name = db.Column(db.String(2000))
    unit = db.Column(db.String(30))
    target_qty = db.Column(db.Numeric(17, 4), default=0, nullable=False)
    remarks = db.Column(db.Text)


class PlanMicroItem(db.Model):
    """Week-wise split of an approved monthly plan (no approval)."""
    __tablename__ = "plan_micro_items"

    id = db.Column(db.Integer, primary_key=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False, index=True)
    monthly_id = db.Column(db.Integer, db.ForeignKey("plan_monthly_plans.id", ondelete="CASCADE"), nullable=False, index=True)
    activity_key = db.Column(db.String(40), nullable=False)
    week_start = db.Column(db.Date, nullable=False)   # Monday
    target_qty = db.Column(db.Numeric(17, 4), default=0, nullable=False)
    responsible_user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    responsible_name = db.Column(db.String(120))
    location = db.Column(db.String(200))
    remarks = db.Column(db.Text)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    __table_args__ = (db.UniqueConstraint("monthly_id", "activity_key", "week_start", name="uq_plan_micro_week"),)


class PlanProgressEntry(db.Model):
    """Quantity done on one day for one activity — the Job Achievement source."""
    __tablename__ = "plan_progress_entries"

    id = db.Column(db.Integer, primary_key=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False, index=True)
    activity_key = db.Column(db.String(40), nullable=False, index=True)
    entry_date = db.Column(db.Date, nullable=False, index=True)
    qty = db.Column(db.Numeric(17, 4), nullable=False)
    location = db.Column(db.String(200))
    remarks = db.Column(db.Text)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    creator = db.relationship("User", foreign_keys=[created_by])


class PlanPromiseMilestone(db.Model):
    """A date promised to the client; revisions keep every change and its reason."""
    __tablename__ = "plan_promise_milestones"

    id = db.Column(db.Integer, primary_key=True)
    milestone_no = db.Column(db.String(50), unique=True, nullable=False)
    milestone_uuid = db.Column(db.String(36), unique=True, nullable=False, index=True)
    project_code = db.Column(db.String(50), db.ForeignKey("projects.project_code"), nullable=False, index=True)
    title = db.Column(db.String(300), nullable=False)
    description = db.Column(db.Text)
    client_ref = db.Column(db.String(200))            # letter / meeting where it was promised
    promised_date = db.Column(db.Date, nullable=False)  # first promise, never changes
    revised_date = db.Column(db.Date, nullable=False)   # latest promise (= promised_date until revised)
    actual_date = db.Column(db.Date)
    activity_keys = db.Column(db.JSON)                # linked L1 activities (optional)
    status = db.Column(db.String(20), default="Active")   # Active | Deleted
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    revisions = db.relationship("PlanPromiseRevision", backref="milestone", cascade="all,delete-orphan",
                                order_by="PlanPromiseRevision.id")
    creator = db.relationship("User", foreign_keys=[created_by])


class PlanPromiseRevision(db.Model):
    __tablename__ = "plan_promise_revisions"

    id = db.Column(db.Integer, primary_key=True)
    milestone_id = db.Column(db.Integer, db.ForeignKey("plan_promise_milestones.id", ondelete="CASCADE"),
                             nullable=False, index=True)
    old_date = db.Column(db.Date, nullable=False)
    new_date = db.Column(db.Date, nullable=False)
    reason = db.Column(db.Text, nullable=False)
    revised_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    revised_at = db.Column(db.DateTime, default=datetime.utcnow)

    reviser = db.relationship("User", foreign_keys=[revised_by])
