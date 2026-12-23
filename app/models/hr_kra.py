import json

from app.extensions import db

# Draft → With Employee → Active → Manager Review → HR Review → Closed
STATUSES = ("Draft", "With Employee", "Active", "Manager Review", "HR Review", "Closed")
UNITS = ("₹", "%", "Days", "Number")


class KraSheet(db.Model):
    """The Financial KRA of one employee for one financial year."""
    __tablename__ = "hr_kra_sheets"
    __table_args__ = (db.UniqueConstraint("employee_id", "fy", name="uq_hr_kra_sheet"),)

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    fy = db.Column(db.String(10), nullable=False, index=True)        # 2026-27
    status = db.Column(db.String(20), nullable=False, default="Draft")
    final_score = db.Column(db.Numeric(6, 2))                        # frozen when closed
    created_by = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    closed_at = db.Column(db.DateTime)

    employee = db.relationship("Employee")
    items = db.relationship("KraItem", backref="sheet", order_by="KraItem.sl_no", cascade="all, delete-orphan")
    history = db.relationship("KraHistory", backref="sheet", order_by="KraHistory.id", cascade="all, delete-orphan")


class KraItem(db.Model):
    __tablename__ = "hr_kra_items"

    id = db.Column(db.Integer, primary_key=True)
    sheet_id = db.Column(db.Integer, db.ForeignKey("hr_kra_sheets.id", ondelete="CASCADE"), nullable=False, index=True)
    sl_no = db.Column(db.Integer, nullable=False)
    area = db.Column(db.String(150), nullable=False)                 # the KRA: "Revenue"
    measure = db.Column(db.String(300), nullable=False)              # how it is measured
    unit = db.Column(db.String(10), nullable=False)
    lower_is_better = db.Column(db.Boolean, nullable=False, default=False)
    target = db.Column(db.Numeric(18, 2), nullable=False)
    weight = db.Column(db.Numeric(5, 2), nullable=False)
    source = db.Column(db.String(30), nullable=False, default="manual")   # manual or a key of metrics.METRICS
    projects = db.Column(db.Text)                                    # JSON list of project codes; empty = company
    self_actual = db.Column(db.Numeric(18, 2))
    self_remark = db.Column(db.Text)
    manager_actual = db.Column(db.Numeric(18, 2))
    manager_remark = db.Column(db.Text)
    final_actual = db.Column(db.Numeric(18, 2))                      # frozen when closed
    final_score = db.Column(db.Numeric(6, 2))

    @property
    def project_codes(self):
        return json.loads(self.projects) if self.projects else []


class KraHistory(db.Model):
    __tablename__ = "hr_kra_history"

    id = db.Column(db.Integer, primary_key=True)
    sheet_id = db.Column(db.Integer, db.ForeignKey("hr_kra_sheets.id", ondelete="CASCADE"), nullable=False, index=True)
    action = db.Column(db.String(60), nullable=False)
    comment = db.Column(db.Text)
    done_by = db.Column(db.String(100))
    done_at = db.Column(db.DateTime, server_default=db.func.now())
