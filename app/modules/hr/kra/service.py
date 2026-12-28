"""Financial KRA: yearly money goals of an employee, with targets, weights and a score.

HR sets the goals (Draft) → the employee accepts them (With Employee) → the year runs
(Active) → the employee fills their own result → the reporting manager reviews → HR closes.

Score of a goal = achievement × weight, achievement capped at 120 %. For "lower is better"
goals achievement = target ÷ actual. Figures marked automatic come from metrics.py and are
frozen when the sheet is closed.
"""
import json
import re
from decimal import Decimal, InvalidOperation

from sqlalchemy import func, or_

from app.extensions import db
from app.models.employee import Employee
from app.models.hr_kra import UNITS, KraHistory, KraItem, KraSheet
from app.models.project import Project
from app.models.recruitment import today_ist
from app.models.user import User
from app.modules.hr.timeoff.common import employee_of_user, fy as fy_of, notify, perm, uid, user_of_employee
from app.response import res
from app.utils.date_utils import created_ts_db

from .metrics import METRICS, Figures, fy_bounds
from .templates import TEMPLATES

PAGE = "fy_kra"
LINK = "/hr-management/reports/fy-kra"
CAP = Decimal(120)
MAX_GOALS = 15
BANDS = [(110, "Outstanding"), (100, "Exceeds target"), (85, "Meets target"), (70, "Needs improvement"), (0, "Below target")]


# ─── who may do what ─────────────────────────────────────────────

class Who:
    """What the logged-in person is to a sheet."""

    def __init__(self):
        self.uid = uid()
        self.emp = employee_of_user(self.uid)
        self.edit = perm(PAGE, "EDIT")
        self.view = self.edit or perm(PAGE, "VIEW")   # both only from an HR login

    def owns(self, s):
        return bool(self.emp and self.emp.id == s.employee_id)

    def manages(self, s):
        return bool(self.uid and s.employee.reporting_manager_id == self.uid and not self.owns(s))

    def can_see(self, s):
        # a draft is HR's working copy
        return self.view or (s.status != "Draft" and (self.owns(s) or self.manages(s)))

    def actions(self, s):
        """Steps this person may take now. HR stands in when someone has no login or no manager;
        nobody reviews or closes their own sheet."""
        own, hr = self.owns(s), self.edit
        has_login = user_of_employee(s.employee) is not None
        has_manager = bool(s.employee.reporting_manager_id) and not _is_own_manager(s)
        out = []
        if s.status == "Draft" and hr:
            out.append("send")
        elif s.status == "With Employee" and (own or (hr and not has_login)):
            out += ["accept", "send_back"]
        elif s.status == "Active" and (own or (hr and not has_login)):
            out.append("submit_self")
        elif s.status == "Manager Review" and not own and (self.manages(s) or (hr and not has_manager)):
            out += ["submit_manager", "return_self"]
        elif s.status == "HR Review" and hr and not own:
            out += ["close", "return_manager"]
        if hr and not own and s.status != "Draft":
            out.append("reopen")
        return out


def _is_own_manager(s):
    e = employee_of_user(s.employee.reporting_manager_id)
    return bool(e and e.id == s.employee_id)


def _name():
    u = User.query.get(uid() or 0)
    return u.username if u else None


# ─── score ───────────────────────────────────────────────────────

def achievement(actual, target, lower):
    """Percent of the target reached, 0–120. None when there is no result yet."""
    if actual is None:
        return None
    if lower:
        pct = CAP if actual <= 0 else target / actual * 100
    else:
        pct = actual / target * 100
    return max(Decimal(0), min(CAP, pct)).quantize(Decimal("0.01"))


def rating(score):
    return next((name for floor, name in BANDS if score >= floor), BANDS[-1][1])


def _actual(i, s, figures):
    """(value, where it came from)"""
    if s.status == "Closed":
        return i.final_actual, "final"
    if i.source != "manual":
        auto = figures.get(i.source, s.fy, i.project_codes)
        if auto is not None:
            return auto, "auto"
    if i.manager_actual is not None:
        return i.manager_actual, "manager"
    return i.self_actual, "self" if i.self_actual is not None else None


def _scored(s, figures):
    """[(item, actual, origin, achievement, points)], total score. A goal without a result scores 0."""
    rows, total = [], Decimal(0)
    for i in s.items:
        actual, origin = _actual(i, s, figures)
        pct = achievement(actual, i.target, i.lower_is_better)
        points = ((pct or 0) * i.weight / 100).quantize(Decimal("0.01")) if pct is not None else Decimal(0)
        if s.status == "Closed" and i.final_score is not None:
            points = i.final_score
        rows.append((i, actual, origin, pct, points))
        total += points
    return rows, (s.final_score if s.status == "Closed" and s.final_score is not None else total)


# ─── read ────────────────────────────────────────────────────────

def _f(v):
    return None if v is None else float(v)


def _year_gone(fy):
    start, end = fy_bounds(fy)
    t = today_ist()
    return max(0, min(100, round(((t - start).days + 1) / ((end - start).days + 1) * 100)))


def _valid_fy(fy):
    fy = fy or fy_of(today_ist())
    ok = re.fullmatch(r"20\d\d-\d\d", fy) and int(fy[5:]) == (int(fy[:4]) + 1) % 100
    return fy if ok else None


def _brief(s, who, figures):
    rows, total = _scored(s, figures)
    e, missing = s.employee, sum(1 for r in rows if r[1] is None)
    return {
        "id": s.id, "fy": s.fy, "status": s.status, "employee_id": e.id, "emp_code": e.emp_code, "full_name": e.full_name,
        "designation": e.designation, "department": e.department,
        "manager": e.reporting_manager.username if e.reporting_manager else None,
        "goals": len(rows), "missing": missing, "score": _f(total),
        # mid-year the score is still growing, so a rating would mislead
        "rating": rating(total) if s.status == "Closed" else None,
        "actions": who.actions(s), "createdTs": created_ts_db(s.created_at),
    }


def _detail(s, who):
    figures = Figures()
    rows, _ = _scored(s, figures)
    return {
        **_brief(s, who, figures), "year_gone": _year_gone(s.fy), "can_edit": who.edit and s.status == "Draft",
        "items": [{
            "id": i.id, "area": i.area, "measure": i.measure, "unit": i.unit, "lower_is_better": i.lower_is_better,
            "target": _f(i.target), "weight": _f(i.weight), "source": i.source,
            "source_label": METRICS[i.source][0] if i.source in METRICS else None, "projects": i.project_codes,
            "self_actual": _f(i.self_actual), "self_remark": i.self_remark,
            "manager_actual": _f(i.manager_actual), "manager_remark": i.manager_remark,
            "actual": _f(actual), "origin": origin, "achievement": _f(pct), "points": _f(points),
        } for i, actual, origin, pct, points in rows],
        "history": [{"id": h.id, "action": h.action, "comment": h.comment, "by": h.done_by, "at": created_ts_db(h.done_at)}
                    for h in s.history],
    }


def meta(fy):
    who = Who()
    now = today_ist()
    y = now.year if now.month >= 4 else now.year - 1
    out = {
        "fy": fy_of(now), "years": [f"{n}-{(n + 1) % 100:02d}" for n in range(y + 1, y - 4, -1)],
        "can_view_all": who.view, "can_edit": who.edit,
        "has_team": bool(who.uid and Employee.query.filter_by(reporting_manager_id=who.uid).first()),
        "bands": [{"from": f, "name": n} for f, n in BANDS], "cap": int(CAP),
    }
    if who.edit:
        fy = _valid_fy(fy) or out["fy"]
        taken = db.session.query(KraSheet.employee_id).filter_by(fy=fy)
        emps = (Employee.query.filter(or_(Employee.employee_status.is_(None), Employee.employee_status != "Inactive"))
                .filter(~Employee.id.in_(taken)).order_by(Employee.full_name).all())
        out.update({
            "units": UNITS, "templates": TEMPLATES,
            "metrics": [{"key": k, "label": m[0], "unit": m[1], "lower_is_better": m[2], "help": m[3]} for k, m in METRICS.items()],
            "projects": [{"code": p.project_code, "name": p.project_name}
                         for p in Project.query.filter(Project.project_code.isnot(None)).order_by(Project.project_code).all()],
            "employees": [{"id": e.id, "label": " · ".join(x for x in (e.full_name, e.emp_code, e.designation) if x)} for e in emps],
        })
    return res("ok", out)


def list_sheets(fy, scope):
    who, fy = Who(), _valid_fy(fy)
    if not fy:
        return res("Choose a financial year", [], 400)
    q = KraSheet.query.join(Employee, Employee.id == KraSheet.employee_id).filter(KraSheet.fy == fy)
    if scope == "all":
        if not who.view:
            return res("Access denied", [], 403)
    elif scope == "team":
        q = q.filter(Employee.reporting_manager_id == (who.uid or 0))
    else:
        q = q.filter(KraSheet.employee_id == (who.emp.id if who.emp else 0))
    figures = Figures()
    return res("ok", [_brief(s, who, figures) for s in q.order_by(Employee.full_name).all() if who.can_see(s)])


def _load(sheet_id, lock=False):
    q = KraSheet.query.filter_by(id=sheet_id)
    s = (q.with_for_update() if lock else q).first()
    who = Who()
    # the same answer for "not there" and "not yours"
    return (s, who, None) if s and who.can_see(s) else (None, who, res("KRA sheet not found", {}, 404))


def detail(sheet_id):
    s, who, denied = _load(sheet_id)
    return denied or res("ok", _detail(s, who))


# ─── goals ───────────────────────────────────────────────────────

def _num(v):
    try:
        d = Decimal(str(v).replace(",", "").strip())
    except (InvalidOperation, AttributeError):
        return None
    return d.quantize(Decimal("0.01")) if d.is_finite() and abs(d) < Decimal("1e15") else None


def _set_goals(s, goals):
    """Replace the goals of a draft. Returns an error message or None. Weights are checked when it is sent."""
    if not isinstance(goals, list) or not goals:
        return "Add at least one goal."
    if len(goals) > MAX_GOALS:
        return f"{MAX_GOALS} goals at most. Fewer goals work better."
    codes = {c for (c,) in db.session.query(Project.project_code)}
    old = {i.id: i for i in s.items}
    keep = []
    for n, g in enumerate(goals, 1):
        if not isinstance(g, dict):
            return f"Goal {n} is not complete."
        area, measure = (" ".join(str(g.get(k) or "").split()) for k in ("area", "measure"))
        target, weight = _num(g.get("target")), _num(g.get("weight"))
        source = g.get("source") or "manual"
        if not area or not measure:
            return f"Goal {n}: write the area and how it is measured."
        if len(area) > 150 or len(measure) > 300:
            return f"Goal {n}: the text is too long."
        if target is None or target <= 0:
            return f"Goal {n}: the target must be more than 0."
        if weight is None or not 0 < weight <= 100:
            return f"Goal {n}: the weight must be from 1 to 100."
        if source != "manual" and source not in METRICS:
            return f"Goal {n}: choose where the actual comes from."
        unit, lower = g.get("unit"), g.get("lower_is_better") is True
        projects = []
        if source != "manual":
            unit, lower = METRICS[source][1], METRICS[source][2]
            projects = sorted({str(p) for p in g.get("projects") or []})
            if set(projects) - codes:
                return f"Goal {n}: a project was not found."
        if unit not in UNITS:
            return f"Goal {n}: choose the unit."
        i = old.get(g.get("id")) or KraItem()
        i.sl_no, i.area, i.measure, i.unit, i.lower_is_better = n, area, measure, unit, lower
        i.target, i.weight, i.source, i.projects = target, weight, source, json.dumps(projects) if projects else None
        keep.append(i)
    s.items = keep
    return None


def _log(s, action, comment=None):
    s.history.append(KraHistory(action=action, comment=comment or None, done_by=_name()))


def create(data):
    who = Who()
    if not who.edit:
        return res("Access denied", {}, 403)
    fy = _valid_fy(data.get("fy"))
    emp = Employee.query.get(data.get("employee_id")) if isinstance(data.get("employee_id"), int) else None
    if not fy or not emp:
        return res("Choose the employee and the year.", {}, 400)
    if KraSheet.query.filter_by(employee_id=emp.id, fy=fy).first():
        return res(f"{emp.full_name} already has a KRA sheet for {fy}.", {}, 409)
    s = KraSheet(employee_id=emp.id, employee=emp, fy=fy, status="Draft", created_by=_name())
    problem = _set_goals(s, data.get("items"))
    if problem:
        db.session.rollback()
        return res(problem, {}, 400)
    db.session.add(s)
    _log(s, "Prepared")
    db.session.commit()
    return res("Draft saved", _detail(s, who), 201)


def update(sheet_id, data):
    s, who, denied = _load(sheet_id, lock=True)
    if denied:
        return denied
    if not who.edit:
        return res("Access denied", {}, 403)
    if s.status != "Draft":
        return res("Goals are locked. Reopen the sheet to change them.", {}, 400)
    problem = _set_goals(s, data.get("items"))
    if problem:
        db.session.rollback()
        return res(problem, {}, 400)
    db.session.commit()
    return res("Draft saved", _detail(s, who))


def delete_draft(sheet_id):
    s, who, denied = _load(sheet_id, lock=True)
    if denied:
        return denied
    if not who.edit:
        return res("Access denied", {}, 403)
    if s.status != "Draft" or len(s.history) > 1:
        return res("Only a new draft can be deleted.", {}, 400)
    db.session.delete(s)
    db.session.commit()
    return res("Draft deleted", {})


# ─── steps ───────────────────────────────────────────────────────

# action: (next status, history text, comment needed)
STEPS = {
    "send": ("With Employee", "Sent to the employee", False),
    "accept": ("Active", "Goals accepted", False),
    "send_back": ("Draft", "Employee asked for a change", True),
    "submit_self": ("Manager Review", "Self review submitted", False),
    "return_self": ("Active", "Sent back to the employee", True),
    "submit_manager": ("HR Review", "Manager review submitted", False),
    "return_manager": ("Manager Review", "Sent back to the manager", True),
    "close": ("Closed", "Closed", False),
    "reopen": ("Draft", "Reopened to change goals", True),
}


def _save_results(s, data, side, figures):
    """Actuals and remarks typed by the employee ('self') or the manager. Returns an error message or None."""
    given = {g.get("id"): g for g in data.get("items") or [] if isinstance(g, dict)}
    for i in s.items:
        g = given.get(i.id) or {}
        remark = str(g.get("remark") or "").strip()
        if len(remark) > 2000:
            return f"“{i.area}”: the remark is too long."
        auto = figures.get(i.source, s.fy, i.project_codes) if i.source != "manual" else None
        value = None
        if auto is None:            # typed only when the ERP has no figure
            value = _num(g.get("actual")) if g.get("actual") not in (None, "") else None
            if value is None:
                return f"“{i.area}”: enter the actual result."
        setattr(i, f"{side}_actual", value)
        setattr(i, f"{side}_remark", remark or None)
    return None


def act(sheet_id, data):
    s, who, denied = _load(sheet_id, lock=True)     # locked: two people can't move it at once
    if denied:
        return denied
    action, comment = data.get("action"), str(data.get("comment") or "").strip()[:2000]
    if action not in STEPS:
        return res("Unknown step", {}, 400)
    if action not in who.actions(s):
        db.session.rollback()
        return res(f"This step is not open to you now (the sheet is at {s.status}).", {}, 403)
    to, text, needs_comment = STEPS[action]
    if needs_comment and not comment:
        return res("Write the reason.", {}, 400)

    figures, problem = Figures(), None
    if action == "send":
        total = sum((i.weight for i in s.items), Decimal(0))
        if total != 100:
            problem = f"The weights add up to {total.normalize():f}. They must add up to 100."
    elif action in ("submit_self", "submit_manager"):
        problem = _save_results(s, data, "self" if action == "submit_self" else "manager", figures)
    elif action == "close":
        if today_ist() < fy_bounds(s.fy)[1]:
            problem = f"The year {s.fy} is not over yet. It can be closed from 31 March."
        else:
            rows, total = _scored(s, figures)
            for i, actual, _, _, points in rows:
                i.final_actual, i.final_score = actual, points
            s.final_score, s.closed_at = total, func.now()
    if action == "reopen":
        s.final_score = s.closed_at = None
        for i in s.items:
            i.final_actual = i.final_score = None
    if problem:
        db.session.rollback()
        return res(problem, {}, 400)

    s.status = to
    if (action == "accept" or action == "submit_self") and not who.owns(s):
        text += " (by HR, no login)"
    _log(s, text, comment)
    db.session.commit()
    _tell(s, action, comment, who.uid)
    return res(text, _detail(s, who))


def _tell(s, action, comment, me):
    """Tell whoever has to act next, or whose sheet it is."""
    e = s.employee
    owner = user_of_employee(e)
    owner_id, manager_id = owner.id if owner else None, e.reporting_manager_id
    label = f"Financial KRA {s.fy}"
    to, body = {
        "send": (owner_id, "Please check and accept your goals."),
        "accept": (None, None),
        "send_back": (None, None),
        "submit_self": (manager_id, f"{e.full_name} has submitted the self review. Please review it."),
        "return_self": (owner_id, "Your manager sent the self review back."),
        "submit_manager": (None, None),
        "return_manager": (manager_id, f"HR sent the review of {e.full_name} back."),
        "close": (owner_id, "Your KRA is closed. You can see your final score."),
        "reopen": (owner_id, "HR reopened your sheet to change the goals."),
    }[action]
    if to and to != me:
        notify([to], title=label, body=body + (f" Reason: {_plain(comment)}" if comment else ""), link_path=LINK, kind="hr_kra")


def _plain(text):
    # goes into an HTML email
    return re.sub(r"[<>&]", " ", text)[:300]
