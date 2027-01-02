"""Employee exit and Full & Final settlement.

Draft      exit recorded, notice running, clearance being collected, settlement worked out
Submitted  clearance complete and settlement ready — waits for the approver
Approved   settlement approved; the employee is marked Inactive (relieved)
Paid       payment made (reference recorded)
Cancelled  resignation withdrawn (Draft / Submitted only); employee goes back to Active

The approver can send a Submitted / Approved settlement back to Draft with remarks.
"""

import calendar
import json
from datetime import date, timedelta

from flask_jwt_extended import get_jwt_identity
from sqlalchemy import func

from app.utils.row_lock import locked
from app.extensions import db
from app.utils.pagination import paginate_query
from app.response import res
from app.models.employee import Employee
from app.modules.hr.access import holds, own_refused
from app.models.employee_exit import EmployeeExit, EXIT_TYPES, DEFAULT_CLEARANCE

OPEN = ("Draft", "Submitted", "Approved")
CLEARANCE_STATUSES = ("Pending", "Cleared", "NA")


def _user_name():
    from app.models.user import User
    try:
        uid = get_jwt_identity()
        u = User.query.get(int(uid)) if uid else None
        return u.username if u else None
    except Exception:
        return None


def _is_approver():
    return holds("employee_fnf", "APPROVER")


def _d(v):
    if not v:
        return None
    return v if isinstance(v, date) else date.fromisoformat(str(v)[:10])


def _money(v):
    try:
        return round(float(v or 0), 2)
    except (TypeError, ValueError):
        return 0.0


def _fy(d):
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y}-{str(y + 1)[-2:]}"


def _next_no(d):
    prefix = f"FNF/{_fy(d)}/"
    last = (db.session.query(EmployeeExit.exit_no).filter(EmployeeExit.exit_no.like(f"{prefix}%"))
            .order_by(EmployeeExit.exit_no.desc()).first())
    seq = int(last[0].rsplit("/", 1)[-1]) + 1 if last else 1
    return f"{prefix}{seq:04d}"


# ─── settlement working ──────────────────────────────────────────

def suggest_lines(emp, last_working_day, resignation_date=None, notice_days=None, leave_balance_days=None,
                  exit_type=None):
    """Standard F&F lines worked out from the employee's salary. HR can change every amount."""
    lwd = _d(last_working_day)
    if not lwd:
        return []
    basic = _money(emp.basic_monthly)
    gross = basic + _money(emp.hra_monthly) + _money(emp.special_allowance) + _money(emp.other_allowances)
    if not gross and emp.ctc_annual:
        gross = _money(emp.ctc_annual) / 12
    if not basic:
        basic = round(gross * 0.5, 2)
    month_days = calendar.monthrange(lwd.year, lwd.month)[1]
    worked = lwd.day
    lines = []

    salary = round(gross / month_days * worked, 2)
    lines.append({"kind": "Earning", "head": "Salary for the last month",
                  "basis": f"₹{gross:,.0f} gross ÷ {month_days} days × {worked} days worked ({lwd:%b %Y})",
                  "amount": salary})

    if leave_balance_days:
        lb = float(leave_balance_days)
        lines.append({"kind": "Earning", "head": "Leave encashment",
                      "basis": f"₹{basic:,.0f} basic ÷ 26 × {lb:g} days balance",
                      "amount": round(basic / 26 * lb, 2)})

    doj = emp.date_of_joining
    if doj and emp.gratuity_eligible is not False:
        service_days = (lwd - doj).days
        years_exact = service_days / 365.25
        # Payment of Gratuity Act: 5 years' service (relaxed on death); 6+ months counts as a full year
        if years_exact >= 4.8 or exit_type == "Death":
            yrs = int(years_exact) + (1 if years_exact - int(years_exact) >= 0.5 else 0)
            lines.append({"kind": "Earning", "head": "Gratuity",
                          "basis": f"15 ÷ 26 × ₹{basic:,.0f} basic × {yrs} years of service",
                          "amount": round(15 / 26 * basic * yrs, 2)})

    rd = _d(resignation_date)
    if rd and notice_days and exit_type == "Resignation":
        served = (lwd - rd).days + 1
        short = int(notice_days) - served
        if short > 0:
            lines.append({"kind": "Deduction", "head": "Notice period shortfall",
                          "basis": f"{short} of {notice_days} notice days not served × ₹{gross:,.0f} ÷ 30",
                          "amount": round(gross / 30 * short, 2)})
    return lines


def _clean_lines(raw):
    out = []
    for l in raw or []:
        head = (l.get("head") or "").strip()
        amount = _money(l.get("amount"))
        if not head and not amount:
            continue
        if not head:
            raise ValueError("Every settlement line needs a head")
        if amount < 0:
            raise ValueError(f"'{head}': enter the amount as a positive number and pick Earning or Deduction")
        kind = l.get("kind") if l.get("kind") in ("Earning", "Deduction") else "Earning"
        out.append({"kind": kind, "head": head, "basis": (l.get("basis") or "").strip() or None, "amount": amount})
    return out


def _net(lines):
    return round(sum(l["amount"] if l["kind"] == "Earning" else -l["amount"] for l in lines), 2)


# ─── read ────────────────────────────────────────────────────────

def list_exits(args):
    q = EmployeeExit.query.join(Employee)
    if args.get("status"):
        q = q.filter(EmployeeExit.status == args["status"])
    search = (args.get("search") or "").strip()
    if search:
        q = q.filter(db.or_(Employee.full_name.ilike(f"%{search}%"), Employee.emp_code.ilike(f"%{search}%"),
                            EmployeeExit.exit_no.ilike(f"%{search}%")))
    rows = paginate_query(q.order_by(EmployeeExit.id.desc()))[0]
    today = date.today()
    out = []
    for x in rows:
        d = x.to_dict()
        d["serving_notice"] = bool(x.status == "Draft" and x.last_working_day and x.last_working_day >= today)
        out.append(d)
    return res("ok", out)


def _out(x):
    d = x.to_dict(full=True)
    d["can_approve"] = _is_approver()
    return d


def get_exit(exit_id):
    x = EmployeeExit.query.get(exit_id)
    if not x:
        return res("Exit record not found", {}, 404)
    return res("ok", _out(x))


def exit_candidates():
    """Employees an exit can be started for (no open exit)."""
    busy = db.session.query(EmployeeExit.employee_id).filter(EmployeeExit.status.in_(OPEN))
    emps = (Employee.query.filter(~Employee.id.in_(busy))
            .filter(db.or_(Employee.employee_status.is_(None), Employee.employee_status != "Inactive"))
            .order_by(Employee.full_name).all())
    return res("ok", [{"id": e.id, "full_name": e.full_name, "emp_code": e.emp_code, "designation": e.designation,
                       "department": e.department,
                       "date_of_joining": str(e.date_of_joining) if e.date_of_joining else None} for e in emps])


def compute(args):
    emp = Employee.query.get(args.get("employee_id")) if args.get("employee_id") else None
    if not emp:
        return res("Select the employee", [], 400)
    try:
        lines = suggest_lines(emp, args.get("last_working_day"), args.get("resignation_date"),
                              int(args["notice_days"]) if args.get("notice_days") else None,
                              args.get("leave_balance_days"), args.get("exit_type"))
    except ValueError as e:
        return res(str(e), [], 400)
    return res("ok", lines)


# ─── write ───────────────────────────────────────────────────────

def _apply_fields(x, data):
    if "exit_type" in data:
        if data["exit_type"] not in EXIT_TYPES:
            raise ValueError("Select the exit type")
        x.exit_type = data["exit_type"]
    for f in ("resignation_date", "last_working_day"):
        if f in data:
            setattr(x, f, _d(data[f]))
    if "notice_days" in data:
        x.notice_days = int(data["notice_days"]) if str(data["notice_days"] or "").strip() else None
    if "leave_balance_days" in data:
        v = str(data["leave_balance_days"] or "").strip()
        x.leave_balance_days = float(v) if v else None
    for f in ("reason", "remarks"):
        if f in data:
            setattr(x, f, (data[f] or "").strip() or None)
    if "clearance" in data:
        items = []
        for c in data["clearance"] or []:
            item = (c.get("item") or "").strip()
            if not item:
                continue
            status = c.get("status") if c.get("status") in CLEARANCE_STATUSES else "Pending"
            items.append({"dept": (c.get("dept") or "HR").strip(), "item": item, "status": status,
                          "remarks": (c.get("remarks") or "").strip() or None,
                          "by": c.get("by"), "on": c.get("on")})
        old = {(c["dept"], c["item"]): c for c in x.clearance_list}
        for c in items:  # stamp who cleared it, keep the old stamp if unchanged
            prev = old.get((c["dept"], c["item"]))
            if c["status"] != "Pending" and (not prev or prev.get("status") != c["status"]):
                c["by"], c["on"] = _user_name(), date.today().isoformat()
            elif c["status"] == "Pending":
                c["by"] = c["on"] = None
            if c["status"] == "NA" and not c["remarks"]:
                raise ValueError(f"'{c['item']}': write why it is not applicable")
        x.clearance = json.dumps(items)
    if "lines" in data:
        lines = _clean_lines(data["lines"])
        x.lines = json.dumps(lines)
        x.net_payable = _net(lines)
    if x.resignation_date and x.last_working_day and x.last_working_day < x.resignation_date:
        raise ValueError("Last working day can't be before the resignation date")


def create_exit(data):
    emp = Employee.query.get(data.get("employee_id")) if data.get("employee_id") else None
    if not emp:
        return res("Select the employee", {}, 400)
    if own_refused(emp.id):
        return own_refused(emp.id)
    open_ = EmployeeExit.query.filter(EmployeeExit.employee_id == emp.id, EmployeeExit.status.in_(OPEN)).first()
    if open_:
        return res(f"{emp.full_name} already has exit {open_.exit_no} ({open_.status.lower()})", {"id": open_.id}, 409)
    if not data.get("exit_type"):
        return res("Select the exit type", {}, 400)
    if not data.get("last_working_day"):
        return res("Enter the last working day", {}, 400)

    x = EmployeeExit(employee_id=emp.id, status="Draft", created_by=_user_name())
    try:
        _apply_fields(x, data)
    except ValueError as e:
        return res(str(e), {}, 400)
    if not data.get("clearance"):
        x.clearance = json.dumps([{"dept": d, "item": i, "status": "Pending", "remarks": None, "by": None, "on": None}
                                  for d, i in DEFAULT_CLEARANCE])
    if not data.get("lines"):
        lines = suggest_lines(emp, x.last_working_day, x.resignation_date, x.notice_days,
                              x.leave_balance_days, x.exit_type)
        x.lines = json.dumps(lines)
        x.net_payable = _net(lines)
    x.exit_no = _next_no(x.resignation_date or date.today())
    if x.last_working_day and x.last_working_day >= date.today():
        emp.employee_status = "On Notice"
    db.session.add(x)
    db.session.commit()
    return res(f"Exit {x.exit_no} started for {emp.full_name}", _out(x), 201)


def update_exit(exit_id, data):
    x = EmployeeExit.query.get(exit_id)
    if not x:
        return res("Exit record not found", {}, 404)
    if own_refused(x.employee_id):
        return own_refused(x.employee_id)
    if x.status not in ("Draft", "Submitted"):
        return res(f"{x.exit_no} is {x.status.lower()} — it can't be edited. Ask the approver to send it back.", {}, 400)
    if x.status == "Submitted":
        # only clearance remarks can change once submitted
        data = {k: v for k, v in data.items() if k == "clearance"}
    try:
        _apply_fields(x, data)
    except ValueError as e:
        return res(str(e), {}, 400)
    db.session.commit()
    return res("Saved", _out(x))


def submit_exit(exit_id):
    x = locked(EmployeeExit, exit_id)
    if not x:
        return res("Exit record not found", {}, 404)
    if own_refused(x.employee_id):
        return own_refused(x.employee_id)
    if x.status != "Draft":
        return res(f"{x.exit_no} is already {x.status.lower()}", {}, 400)
    if not x.last_working_day:
        return res("Enter the last working day", {}, 400)
    pending = [c for c in x.clearance_list if c.get("status") == "Pending"]
    if pending:
        return res(f"{len(pending)} clearance item(s) are still pending — e.g. {pending[0]['dept']}: {pending[0]['item']}", {}, 400)
    if not x.lines_list:
        return res("Add the settlement lines", {}, 400)
    x.status = "Submitted"
    x.submitted_by = _user_name()
    x.submitted_at = func.now()
    db.session.commit()
    return res(f"{x.exit_no} sent for approval", _out(x))


def approve_exit(exit_id):
    if not _is_approver():
        return res("Only the F&F approver can approve a settlement", {}, 403)
    x = locked(EmployeeExit, exit_id)
    if not x:
        return res("Exit record not found", {}, 404)
    if own_refused(x.employee_id):
        return own_refused(x.employee_id)
    if x.status != "Submitted":
        return res(f"{x.exit_no} is {x.status.lower()} — only a submitted settlement can be approved", {}, 400)
    x.status = "Approved"
    x.approved_by = _user_name()
    x.approved_at = func.now()
    if x.employee:
        x.employee.employee_status = "Inactive"
    db.session.commit()
    return res(f"{x.exit_no} approved — {x.employee.full_name if x.employee else 'employee'} is relieved", _out(x))


def send_back_exit(exit_id, data):
    if not _is_approver():
        return res("Only the F&F approver can send a settlement back", {}, 403)
    x = locked(EmployeeExit, exit_id)
    if not x:
        return res("Exit record not found", {}, 404)
    if own_refused(x.employee_id):
        return own_refused(x.employee_id)
    if x.status not in ("Submitted", "Approved"):
        return res(f"{x.exit_no} is {x.status.lower()}", {}, 400)
    remarks = (data.get("remarks") or "").strip()
    if not remarks:
        return res("Write what needs to be corrected", {}, 400)
    if x.status == "Approved" and x.employee:
        x.employee.employee_status = "On Notice" if x.last_working_day and x.last_working_day >= date.today() else "Inactive"
    x.status = "Draft"
    x.approved_by = x.approved_at = None
    x.remarks = f"{x.remarks}\n" if x.remarks else ""
    x.remarks += f"Sent back by {_user_name() or 'approver'} on {date.today():%d-%m-%Y}: {remarks}"
    db.session.commit()
    return res(f"{x.exit_no} sent back to draft", _out(x))


def mark_paid(exit_id, data):
    if not _is_approver():
        return res("Only the F&F approver can mark a settlement paid", {}, 403)
    x = EmployeeExit.query.get(exit_id)
    if not x:
        return res("Exit record not found", {}, 404)
    if own_refused(x.employee_id):
        return own_refused(x.employee_id)
    if x.status != "Approved":
        return res(f"{x.exit_no} is {x.status.lower()} — approve it before marking paid", {}, 400)
    ref = (data.get("payment_ref") or "").strip()
    if not ref:
        return res("Enter the payment reference (UTR / cheque no)", {}, 400)
    x.payment_ref = ref
    x.paid_at = func.now()
    x.status = "Paid"
    db.session.commit()
    return res(f"{x.exit_no} marked paid", _out(x))


def cancel_exit(exit_id, data):
    x = EmployeeExit.query.get(exit_id)
    if not x:
        return res("Exit record not found", {}, 404)
    if own_refused(x.employee_id):
        return own_refused(x.employee_id)
    if x.status not in ("Draft", "Submitted"):
        return res(f"{x.exit_no} is {x.status.lower()} — it can't be cancelled", {}, 400)
    remarks = (data.get("remarks") or "").strip()
    if not remarks:
        return res("Write why the exit is cancelled (e.g. resignation withdrawn)", {}, 400)
    x.status = "Cancelled"
    x.remarks = (f"{x.remarks}\n" if x.remarks else "") + f"Cancelled: {remarks}"
    if x.employee and x.employee.employee_status in ("On Notice", "Inactive"):
        x.employee.employee_status = "Active"
    db.session.commit()
    return res(f"{x.exit_no} cancelled", _out(x))


def print_exit(print_uuid):
    from app.models.companies import Company

    x = EmployeeExit.query.filter_by(print_uuid=print_uuid).first()
    if not x or x.status == "Cancelled":
        return res("Settlement not found", {}, 404)
    company = Company.query.order_by(Company.id).first()
    d = x.to_dict(full=True)
    emp = d.pop("employee", None) or {}
    d["employee"] = {k: emp.get(k) for k in ("emp_code", "full_name", "designation", "department", "date_of_joining",
                                             "work_location", "pf_uan", "bank_name", "bank_account_masked", "ifsc_code")}
    d["company"] = {
        "name": company.company_name if company else None,
        "address": (company.registered_address or company.corporate_address) if company else None,
    }
    return res("ok", d)
