"""Attendance, leave and comp-off.

Leave balances are a ledger: every credit (yearly quota, comp-off for working on a
Sunday / holiday, HR adjustment) and every debit (approved leave) is one row, and
the balance is the sum. Nothing is overwritten, so HR can always see why a balance
is what it is.
"""
import json

from app.cloudinary_uploader import https_url
from app.extensions import db
from app.utils.date_utils import created_ts_db

HOLIDAY_TYPES = ["National", "Festival", "Company", "Optional"]
LEDGER_TYPES = ["Opening", "Quota", "Comp-off", "Taken", "Adjustment", "Reversal"]
SELFIE_RULES = ["off", "optional", "required"]
REQUEST_STATUSES = ["Pending", "Approved", "Rejected", "Cancelled"]
DAY_STATUSES = ["Present", "Half Day", "Absent", "On Leave", "Holiday", "Week Off"]

# Rules HR sets on the Leave › Settings tab. "sunday" covers every weekly off day.
DEFAULT_SETTINGS = {
    "week_off_days": [6],            # Python weekday(): Monday 0 … Sunday 6
    "approver_user_ids": [],         # get every leave request, besides the reporting manager
    "email_notify": True,
    "comp_off": {
        "auto_approve": False,
        "rules": {
            # day type → which leave goes up, and by how much
            "sunday":   {"enabled": True, "leave_type_id": None, "full_day_hours": 8, "full_day_credit": 1, "half_day_hours": 4, "half_day_credit": 0.5},
            "national": {"enabled": True, "leave_type_id": None, "full_day_hours": 8, "full_day_credit": 2, "half_day_hours": 4, "half_day_credit": 1},
            "holiday":  {"enabled": True, "leave_type_id": None, "full_day_hours": 8, "full_day_credit": 1, "half_day_hours": 4, "half_day_credit": 0.5},
        },
    },
    "attendance": {
        "full_day_hours": 8,
        "half_day_hours": 4,                 # with timing_from set, a shorter day is Absent
        "timing_from": None,                 # attendance follows the office timing from this date (timing.py); None = not yet
        "grace_minutes": 15,                 # late / early only when it is more than this
        "allow_outside_if_no_site": False,   # no longer used: people without a site may always check in, with a warning
        "tracking_from": None,               # absences count from this date (default: first attendance marked)
        "device_lock": True,                 # only from the Edox Flow app, one phone per employee (HR approves a change)
        "selfie": "optional",                # off / optional / required at check-in and check-out
    },
}

DEFAULT_LEAVE_TYPES = [
    ("CL", "Casual Leave", 12, False),
    ("SL", "Sick Leave", 7, False),
    ("EL", "Earned Leave", 15, True),
    ("CO", "Compensatory Off", 0, False),
    ("LOP", "Loss of Pay", 0, False),
]


def _f(v):
    return float(v) if v is not None else None


class HrSetting(db.Model):
    __tablename__ = "hr_settings"

    key = db.Column(db.String(60), primary_key=True)
    value = db.Column(db.Text)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now())


class HrHoliday(db.Model):
    __tablename__ = "hr_holidays"

    id = db.Column(db.Integer, primary_key=True)
    holiday_date = db.Column(db.Date, nullable=False, unique=True, index=True)
    name = db.Column(db.String(120), nullable=False)
    holiday_type = db.Column(db.String(20), nullable=False, default="Festival")
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    def to_dict(self):
        return {
            "id": self.id,
            "holiday_date": str(self.holiday_date),
            "name": self.name,
            "holiday_type": self.holiday_type,
            "createdTs": created_ts_db(self.created_at),
        }


class HrLeaveType(db.Model):
    __tablename__ = "hr_leave_types"

    id = db.Column(db.Integer, primary_key=True)
    code = db.Column(db.String(10), nullable=False, unique=True)
    name = db.Column(db.String(60), nullable=False)
    annual_quota = db.Column(db.Numeric(6, 2), default=0)
    carry_forward = db.Column(db.Boolean, default=False)
    allow_half_day = db.Column(db.Boolean, default=True)
    allow_negative = db.Column(db.Boolean, default=False)   # e.g. Loss of Pay — no balance needed
    is_paid = db.Column(db.Boolean, default=True)
    is_active = db.Column(db.Boolean, default=True)
    sort_order = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    def to_dict(self):
        return {
            "id": self.id,
            "code": self.code,
            "name": self.name,
            "annual_quota": _f(self.annual_quota) or 0,
            "carry_forward": bool(self.carry_forward),
            "allow_half_day": bool(self.allow_half_day),
            "allow_negative": bool(self.allow_negative),
            "is_paid": bool(self.is_paid),
            "is_active": bool(self.is_active),
            "sort_order": self.sort_order or 0,
        }


class HrLeaveLedger(db.Model):
    __tablename__ = "hr_leave_ledger"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=False, index=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey("hr_leave_types.id"), nullable=False, index=True)
    year = db.Column(db.Integer, nullable=False, index=True)
    entry_type = db.Column(db.String(20), nullable=False)
    days = db.Column(db.Numeric(6, 2), nullable=False)     # + credit, − debit
    entry_date = db.Column(db.Date)
    ref_type = db.Column(db.String(20))                   # request / attendance
    ref_id = db.Column(db.Integer)
    remarks = db.Column(db.Text)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    leave_type = db.relationship("HrLeaveType")

    def to_dict(self):
        return {
            "id": self.id,
            "employee_id": self.employee_id,
            "leave_type_id": self.leave_type_id,
            "leave_code": self.leave_type.code if self.leave_type else None,
            "leave_name": self.leave_type.name if self.leave_type else None,
            "year": self.year,
            "entry_type": self.entry_type,
            "days": _f(self.days),
            "entry_date": str(self.entry_date) if self.entry_date else None,
            "ref_type": self.ref_type,
            "ref_id": self.ref_id,
            "remarks": self.remarks,
            "createdTs": created_ts_db(self.created_at),
        }


class HrLeaveRequest(db.Model):
    __tablename__ = "hr_leave_requests"

    id = db.Column(db.Integer, primary_key=True)
    request_no = db.Column(db.String(40), unique=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=False, index=True)
    leave_type_id = db.Column(db.Integer, db.ForeignKey("hr_leave_types.id"), nullable=False)
    from_date = db.Column(db.Date, nullable=False)
    to_date = db.Column(db.Date, nullable=False)
    half_day = db.Column(db.String(10))          # None / First half / Second half (single day only)
    days = db.Column(db.Numeric(6, 2), nullable=False)
    reason = db.Column(db.Text)
    contact_during_leave = db.Column(db.String(60))
    status = db.Column(db.String(20), nullable=False, default="Pending", index=True)
    approver_user_ids = db.Column(db.Text)       # JSON — who was asked
    applied_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    decided_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    decided_at = db.Column(db.DateTime)
    decision_remarks = db.Column(db.Text)
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    employee = db.relationship("Employee")
    leave_type = db.relationship("HrLeaveType")
    applier = db.relationship("User", foreign_keys=[applied_by])
    decider = db.relationship("User", foreign_keys=[decided_by])

    def approvers(self):
        try:
            return [int(x) for x in json.loads(self.approver_user_ids or "[]")]
        except (ValueError, TypeError):
            return []

    def to_dict(self):
        e = self.employee
        return {
            "id": self.id,
            "request_no": self.request_no,
            "employee_id": self.employee_id,
            "employee_name": e.full_name if e else None,
            "emp_code": e.emp_code if e else None,
            "department": e.department if e else None,
            "leave_type_id": self.leave_type_id,
            "leave_code": self.leave_type.code if self.leave_type else None,
            "leave_name": self.leave_type.name if self.leave_type else None,
            "from_date": str(self.from_date),
            "to_date": str(self.to_date),
            "half_day": self.half_day,
            "days": _f(self.days),
            "reason": self.reason,
            "contact_during_leave": self.contact_during_leave,
            "status": self.status,
            "approver_user_ids": self.approvers(),
            "applied_by_name": self.applier.username if self.applier else None,
            "decided_by_name": self.decider.username if self.decider else None,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "decision_remarks": self.decision_remarks,
            "createdTs": created_ts_db(self.created_at),
        }


class HrAttendanceSite(db.Model):
    __tablename__ = "hr_attendance_sites"

    id = db.Column(db.Integer, primary_key=True)
    name = db.Column(db.String(120), nullable=False)
    address = db.Column(db.Text)
    latitude = db.Column(db.Numeric(10, 7), nullable=False)
    longitude = db.Column(db.Numeric(10, 7), nullable=False)
    radius_m = db.Column(db.Integer, nullable=False, default=200)
    # people of this project mark here. None = a common site, open to everybody (for example Head Office)
    project_id = db.Column(db.Integer, db.ForeignKey("projects.id"), index=True)
    is_active = db.Column(db.Boolean, default=True)
    deleted_at = db.Column(db.DateTime)      # deleted after it was used: kept only for the name on old attendance
    project = db.relationship("Project")
    created_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    def to_dict(self, members=None):
        d = {
            "id": self.id,
            "name": self.name,
            "address": self.address,
            "latitude": _f(self.latitude),
            "longitude": _f(self.longitude),
            "radius_m": self.radius_m,
            "project_id": self.project_id,
            "project_code": self.project.project_code if self.project else None,
            "project_name": self.project.project_name if self.project else None,
            "is_active": bool(self.is_active),
            "createdTs": created_ts_db(self.created_at),
        }
        if members is not None:
            d["member_count"] = members
        return d


class HrSiteMember(db.Model):
    """Extra sites HR gave one employee, besides the sites of their projects."""
    __tablename__ = "hr_attendance_site_members"

    id = db.Column(db.Integer, primary_key=True)
    site_id = db.Column(db.Integer, db.ForeignKey("hr_attendance_sites.id", ondelete="CASCADE"), nullable=False, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)

    __table_args__ = (db.UniqueConstraint("site_id", "employee_id", name="uq_hr_site_member"),)


class HrAttendance(db.Model):
    __tablename__ = "hr_attendance"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), nullable=False, index=True)
    att_date = db.Column(db.Date, nullable=False, index=True)
    day_type = db.Column(db.String(20), default="Working")      # Working / Sunday / National / Holiday
    status = db.Column(db.String(20), default="Present")

    check_in_at = db.Column(db.DateTime)
    check_in_lat = db.Column(db.Numeric(10, 7))
    check_in_lng = db.Column(db.Numeric(10, 7))
    check_in_accuracy = db.Column(db.Integer)
    check_in_site_id = db.Column(db.Integer, db.ForeignKey("hr_attendance_sites.id"))
    check_in_distance_m = db.Column(db.Integer)

    check_in_selfie = db.Column(db.Text)

    check_out_at = db.Column(db.DateTime)
    check_out_lat = db.Column(db.Numeric(10, 7))
    check_out_lng = db.Column(db.Numeric(10, 7))
    check_out_accuracy = db.Column(db.Integer)
    check_out_site_id = db.Column(db.Integer, db.ForeignKey("hr_attendance_sites.id"))
    check_out_distance_m = db.Column(db.Integer)
    check_out_selfie = db.Column(db.Text)

    # Marked outside every site by somebody who has no site of their own: the day counts,
    # and the warning stays Open until HR settles it with a reason.
    check_in_place = db.Column(db.Text)                          # address of the point
    check_out_place = db.Column(db.Text)
    site_warning = db.Column(db.String(10), index=True)          # None / Open / Settled
    site_warning_reason = db.Column(db.Text)
    site_warning_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    site_warning_at = db.Column(db.DateTime)

    work_hours = db.Column(db.Numeric(5, 2))                      # lunch taken off when the day follows the office timing
    # set only for a day that follows the office timing (timing.py); 0 = on time
    late_minutes = db.Column(db.Integer)
    early_minutes = db.Column(db.Integer)
    lunch_minutes = db.Column(db.Integer)
    source = db.Column(db.String(10), default="GPS")           # GPS / HR
    remarks = db.Column(db.Text)
    edited_by = db.Column(db.Integer, db.ForeignKey("users.id"))

    # Worked on a Sunday / holiday → leave credit, once approved
    comp_off_status = db.Column(db.String(20))                   # None / Pending / Approved / Rejected
    comp_off_days = db.Column(db.Numeric(4, 2))
    comp_off_leave_type_id = db.Column(db.Integer, db.ForeignKey("hr_leave_types.id"))
    comp_off_decided_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    comp_off_decided_at = db.Column(db.DateTime)
    comp_off_remarks = db.Column(db.Text)

    created_at = db.Column(db.DateTime, server_default=db.func.now())
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now())

    employee = db.relationship("Employee")
    check_in_site = db.relationship("HrAttendanceSite", foreign_keys=[check_in_site_id])
    check_out_site = db.relationship("HrAttendanceSite", foreign_keys=[check_out_site_id])
    comp_off_leave_type = db.relationship("HrLeaveType")
    settled_by = db.relationship("User", foreign_keys=[site_warning_by])

    __table_args__ = (db.UniqueConstraint("employee_id", "att_date", name="uq_hr_attendance_day"),)

    def to_dict(self):
        e = self.employee
        return {
            "id": self.id,
            "employee_id": self.employee_id,
            "employee_name": e.full_name if e else None,
            "emp_code": e.emp_code if e else None,
            "department": e.department if e else None,
            "att_date": str(self.att_date),
            "day_type": self.day_type,
            "status": self.status,
            "check_in_at": self.check_in_at.isoformat() if self.check_in_at else None,
            "check_in_site": self.check_in_site.name if self.check_in_site else None,
            "check_in_distance_m": self.check_in_distance_m,
            "check_in_lat": _f(self.check_in_lat),
            "check_in_lng": _f(self.check_in_lng),
            "check_in_selfie": https_url(self.check_in_selfie),
            "check_out_at": self.check_out_at.isoformat() if self.check_out_at else None,
            "check_out_site": self.check_out_site.name if self.check_out_site else None,
            "check_out_distance_m": self.check_out_distance_m,
            "check_out_lat": _f(self.check_out_lat),
            "check_out_lng": _f(self.check_out_lng),
            "check_out_selfie": https_url(self.check_out_selfie),
            "check_in_accuracy": self.check_in_accuracy,
            "check_out_accuracy": self.check_out_accuracy,
            "check_in_place": self.check_in_place,
            "check_out_place": self.check_out_place,
            "site_warning": self.site_warning,
            "site_warning_reason": self.site_warning_reason,
            "site_warning_by": self.settled_by.username if self.settled_by else None,
            "site_warning_at": self.site_warning_at.isoformat() if self.site_warning_at else None,
            "work_hours": _f(self.work_hours),
            "late_minutes": self.late_minutes,
            "early_minutes": self.early_minutes,
            "lunch_minutes": self.lunch_minutes,
            "source": self.source,
            "remarks": self.remarks,
            "comp_off_status": self.comp_off_status,
            "comp_off_days": _f(self.comp_off_days),
            "comp_off_leave": self.comp_off_leave_type.name if self.comp_off_leave_type else None,
            "comp_off_remarks": self.comp_off_remarks,
            "createdTs": created_ts_db(self.created_at),
        }


class HrAccessLog(db.Model):
    """Who gave or took away HR access, and when."""
    __tablename__ = "hr_access_log"

    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    hr_access = db.Column(db.Boolean, nullable=False)
    hr_payroll = db.Column(db.Boolean, nullable=False)
    changed_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    changed_at = db.Column(db.DateTime, server_default=db.func.now())


class HrAttendanceDevice(db.Model):
    """The phone an employee marks attendance from, and their requests to change it.

    One Active row per employee and per phone (the database enforces both), so a phone stays with its
    employee when the app is deleted, or when somebody else logs in on it."""
    __tablename__ = "hr_attendance_devices"

    id = db.Column(db.Integer, primary_key=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    device_hash = db.Column(db.String(64), nullable=False, index=True)   # sha256 of the phone's own id
    model = db.Column(db.String(120))
    status = db.Column(db.String(20), nullable=False)          # Active / Pending / Rejected / Removed
    reason = db.Column(db.Text)                                # why the employee asks for a change
    remarks = db.Column(db.Text)
    decided_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    decided_at = db.Column(db.DateTime)
    last_used_at = db.Column(db.DateTime)
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    employee = db.relationship("Employee")
    decider = db.relationship("User")

    __table_args__ = (
        db.Index("uq_hr_att_device_phone", "device_hash", unique=True, postgresql_where=db.text("status = 'Active'")),
        db.Index("uq_hr_att_device_employee", "employee_id", unique=True, postgresql_where=db.text("status = 'Active'")),
        db.Index("uq_hr_att_device_pending", "employee_id", unique=True, postgresql_where=db.text("status = 'Pending'")),
    )

    def to_dict(self):
        e = self.employee
        return {
            "id": self.id,
            "employee_id": self.employee_id,
            "employee_name": e.full_name if e else None,
            "emp_code": e.emp_code if e else None,
            "model": self.model,
            "status": self.status,
            "reason": self.reason,
            "remarks": self.remarks,
            "decided_by": self.decider.username if self.decider else None,
            "decided_at": self.decided_at.isoformat() if self.decided_at else None,
            "last_used_at": self.last_used_at.isoformat() if self.last_used_at else None,
            "createdTs": created_ts_db(self.created_at),
        }


class HrStatutoryFiling(db.Model):
    """One statutory payment for one month: PF, ESI, PT or TDS."""
    __tablename__ = "hr_statutory_filings"

    id = db.Column(db.Integer, primary_key=True)
    year = db.Column(db.Integer, nullable=False)
    month = db.Column(db.Integer, nullable=False)
    kind = db.Column(db.String(10), nullable=False)
    amount = db.Column(db.Numeric(14, 2), default=0)
    due_date = db.Column(db.Date)
    paid_on = db.Column(db.Date)
    challan_ref = db.Column(db.String(80))
    remarks = db.Column(db.Text)
    status = db.Column(db.String(20), default="Pending")      # Pending / Paid
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    created_at = db.Column(db.DateTime, server_default=db.func.now())

    __table_args__ = (db.UniqueConstraint("year", "month", "kind", name="uq_hr_statutory_month_kind"),)
