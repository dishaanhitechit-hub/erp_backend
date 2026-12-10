import json
import uuid

from app.extensions import db
from app.utils.date_utils import created_ts_db

EXIT_TYPES = ["Resignation", "Termination", "Retirement", "End of Contract", "Absconding", "Death"]

# Draft (notice / clearance going on) → Submitted (settlement ready) → Approved → Paid.
# Draft / Submitted → Cancelled (resignation withdrawn). Approved can be sent back to Draft.
EXIT_STATUSES = ["Draft", "Submitted", "Approved", "Paid", "Cancelled"]

DEFAULT_CLEARANCE = [
    ("Reporting Manager", "Handover of work and files"),
    ("IT", "Laptop / desktop returned"),
    ("IT", "Email and ERP access removed"),
    ("Admin", "ID card and access card returned"),
    ("Admin", "Site / office assets returned (tools, PPE, SIM)"),
    ("Stores", "No material pending against the employee"),
    ("Accounts", "Advances, imprest and petty cash settled"),
    ("HR", "Exit interview done"),
    ("HR", "Resignation acceptance on file"),
]


class EmployeeExit(db.Model):
    __tablename__ = "employee_exits"

    id = db.Column(db.Integer, primary_key=True)
    exit_no = db.Column(db.String(40), unique=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=False, index=True)
    exit_type = db.Column(db.String(30), nullable=False)
    resignation_date = db.Column(db.Date)        # date notice was given / termination date
    notice_days = db.Column(db.Integer)          # notice period required by policy
    last_working_day = db.Column(db.Date)
    reason = db.Column(db.Text)
    remarks = db.Column(db.Text)
    leave_balance_days = db.Column(db.Numeric(6, 1))
    clearance = db.Column(db.Text)               # JSON list of checklist items
    lines = db.Column(db.Text)                   # JSON list of settlement lines
    net_payable = db.Column(db.Numeric(14, 2))
    status = db.Column(db.String(20), default="Draft", nullable=False)
    submitted_by = db.Column(db.String(100))
    submitted_at = db.Column(db.DateTime)
    approved_by = db.Column(db.String(100))
    approved_at = db.Column(db.DateTime)
    paid_at = db.Column(db.DateTime)
    payment_ref = db.Column(db.String(100))
    print_uuid = db.Column(db.String(36), unique=True, default=lambda: str(uuid.uuid4()))
    created_by = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now())

    employee = db.relationship("Employee", backref=db.backref("exits", lazy=True))

    @staticmethod
    def _load(text, default):
        try:
            return json.loads(text) if text else default
        except (TypeError, ValueError):
            return default

    @property
    def clearance_list(self):
        return self._load(self.clearance, [])

    @property
    def lines_list(self):
        return self._load(self.lines, [])

    def to_dict(self, full=False):
        emp = self.employee
        clearance = self.clearance_list
        done = sum(1 for c in clearance if c.get("status") in ("Cleared", "NA"))
        d = {
            "id": self.id,
            "exit_no": self.exit_no,
            "employee_id": self.employee_id,
            "emp_code": emp.emp_code if emp else None,
            "full_name": emp.full_name if emp else None,
            "designation": emp.designation if emp else None,
            "department": emp.department if emp else None,
            "date_of_joining": str(emp.date_of_joining) if emp and emp.date_of_joining else None,
            "exit_type": self.exit_type,
            "resignation_date": str(self.resignation_date) if self.resignation_date else None,
            "notice_days": self.notice_days,
            "last_working_day": str(self.last_working_day) if self.last_working_day else None,
            "reason": self.reason,
            "status": self.status,
            "net_payable": float(self.net_payable) if self.net_payable is not None else None,
            "clearance_done": done,
            "clearance_total": len(clearance),
            "createdTs": created_ts_db(self.created_at),
        }
        if full:
            d.update({
                "remarks": self.remarks,
                "leave_balance_days": float(self.leave_balance_days) if self.leave_balance_days is not None else None,
                "clearance": clearance,
                "lines": self.lines_list,
                "submitted_by": self.submitted_by,
                "submitted_at": created_ts_db(self.submitted_at),
                "approved_by": self.approved_by,
                "approved_at": created_ts_db(self.approved_at),
                "paid_at": created_ts_db(self.paid_at),
                "payment_ref": self.payment_ref,
                "print_uuid": self.print_uuid,
                "created_by": self.created_by,
                "employee": emp.to_detail_dict() if emp else None,
            })
        return d
