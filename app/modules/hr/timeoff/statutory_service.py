"""Statutory compliance: PF / ESI / PT / TDS deducted in payroll, what is due when, and
the challan that paid it."""
from datetime import date

from app.extensions import db
from app.models.employee import Employee
from app.models.hr_time import HrStatutoryFiling
from app.models.payrollModel import PayrollEntry, PayrollRun
from app.response import res

from .common import is_hr, perm, to_date, uid

PAGE = "statutory_compliance"
KINDS = {
    "PF": ("Provident Fund", "pf", 15),
    "ESI": ("Employees' State Insurance", "esi", 15),
    "PT": ("Professional Tax", "pt", 21),
    "TDS": ("Tax deducted at source (salary)", "tds", 7),
}


def _due(year, month, day):
    y, m = (year + 1, 1) if month == 12 else (year, month + 1)
    return date(y, m, day)


def _totals(year):
    rows = (db.session.query(PayrollRun.month, db.func.sum(PayrollEntry.pf), db.func.sum(PayrollEntry.esi),
                             db.func.sum(PayrollEntry.pt), db.func.sum(PayrollEntry.tds), db.func.count(PayrollEntry.id))
            .join(PayrollEntry, PayrollEntry.payroll_run_id == PayrollRun.id)
            .filter(PayrollRun.year == year).group_by(PayrollRun.month).all())
    return {m: {"pf": float(pf or 0), "esi": float(esi or 0), "pt": float(pt or 0), "tds": float(tds or 0), "employees": n}
            for m, pf, esi, pt, tds, n in rows}


def _can_view():
    return is_hr(PAGE) or perm(PAGE, "VIEW") or perm(PAGE, "APPROVER")


def year_view(args):
    if not _can_view():
        return res("Access denied", [], 403)
    year = int(args.get("year") or date.today().year)
    totals = _totals(year)
    filings = {(f.month, f.kind): f for f in HrStatutoryFiling.query.filter_by(year=year).all()}
    today = date.today()
    rows = []
    for m in range(1, 13):
        t = totals.get(m)
        if not t:
            continue
        for kind, (label, col, day) in KINDS.items():
            amt = round(t[col], 2)
            f = filings.get((m, kind))
            if not amt and not f:
                continue
            due = f.due_date if f and f.due_date else _due(year, m, day)
            paid = bool(f and f.status == "Paid")
            rows.append({
                "key": f"{m}-{kind}", "year": year, "month": m, "kind": kind, "label": label,
                "amount": amt, "employees": t["employees"], "due_date": str(due),
                "status": "Paid" if paid else ("Overdue" if due < today else "Pending"),
                "paid_on": str(f.paid_on) if f and f.paid_on else None,
                "challan_ref": f.challan_ref if f else None, "remarks": f.remarks if f else None,
                "paid_late": bool(paid and f.paid_on and f.paid_on > due),
            })
    summary = {
        "due": round(sum(r["amount"] for r in rows if r["status"] != "Paid"), 2),
        "overdue": sum(1 for r in rows if r["status"] == "Overdue"),
        "paid": round(sum(r["amount"] for r in rows if r["status"] == "Paid"), 2),
        "late": sum(1 for r in rows if r["paid_late"]),
    }
    return res("ok", {"year": year, "rows": rows, "summary": summary, "can_manage": is_hr(PAGE)})


def month_view(args):
    if not _can_view():
        return res("Access denied", [], 403)
    year, month = int(args.get("year") or 0), int(args.get("month") or 0)
    run = PayrollRun.query.filter_by(year=year, month=month).first()
    if not run:
        return res("ok", {"rows": [], "run": None})
    rows = []
    for e in PayrollEntry.query.filter_by(payroll_run_id=run.id).all():
        emp = e.employee or Employee.query.get(e.employee_id)
        rows.append({"id": e.id, "emp_code": emp.emp_code if emp else None, "name": emp.full_name if emp else None,
                     "uan": emp.pf_uan if emp else None, "pan": emp.pan_number if emp else None,
                     "basic": float(e.basic or 0), "gross": float(e.gross or 0),
                     "pf": float(e.pf or 0), "esi": float(e.esi or 0), "pt": float(e.pt or 0), "tds": float(e.tds or 0)})
    return res("ok", {"rows": rows, "run": {"id": run.id, "status": run.status}})


def save_filing(data):
    if not is_hr(PAGE):
        return res("Only HR (Statutory edit permission) can do this", [], 403)
    year, month, kind = int(data.get("year") or 0), int(data.get("month") or 0), data.get("kind")
    if kind not in KINDS or not (1 <= month <= 12) or year < 2000:
        return res("Year, month and kind (PF / ESI / PT / TDS) are required", [], 400)
    f = HrStatutoryFiling.query.filter_by(year=year, month=month, kind=kind).first() or \
        HrStatutoryFiling(year=year, month=month, kind=kind)
    if data.get("due_date"):
        f.due_date = to_date(data["due_date"])
    paid_on = to_date(data.get("paid_on")) if data.get("paid_on") else None
    ref = (data.get("challan_ref") or "").strip()
    if data.get("mark") == "paid":
        if not paid_on or not ref:
            return res("Paid date and challan / reference number are required", [], 400)
        if paid_on > date.today():
            return res("Paid date cannot be in the future", [], 400)
        f.status, f.paid_on, f.challan_ref = "Paid", paid_on, ref
    elif data.get("mark") == "unpaid":
        f.status, f.paid_on, f.challan_ref = "Pending", None, None
    f.amount = (_totals(year).get(month) or {}).get(KINDS[kind][1], 0)
    f.remarks = (data.get("remarks") or "").strip() or f.remarks
    f.updated_by = uid()
    db.session.add(f)
    db.session.commit()
    return res("Saved", {"id": f.id})
