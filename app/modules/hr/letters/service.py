"""HR letters: offer, appointment, relieving and experience letters.

Offer letter      candidate at Selected/Offer → Draft → Issued (candidate moves to Offer)
                  → Accepted, or Declined (candidate moves to Offer Declined, reason required).
Appointment letter  candidate whose offer was accepted (or an employee) → Draft → Issued → Accepted.
Relieving / experience letter  employee (usually after F&F) → Draft → Issued.

Every letter gets a reference number on save (OL/2026-27/0001) and a print page by uuid.
"""

import json
from datetime import date

from flask_jwt_extended import get_jwt_identity
from sqlalchemy import func

from app.extensions import db
from app.utils.pagination import paginate_query
from app.response import res
from app.models.hr_letter import HrLetter, LETTER_TYPES
from app.models.recruitment import Candidate, REASONS
from app.models.employee import Employee
from app.modules.hr.access import holds, own_refused

PAGE_CODE = {"offer": "offer_letter", "appointment": "appointment_letter",
             "relieving": "employee_fnf", "experience": "employee_fnf"}
RESPONDS = {"offer", "appointment"}  # letter types the person accepts / declines

DETAIL_FIELDS = [
    "name", "address", "email", "mobile", "emp_code", "position", "department", "location",
    "employment_type", "date_of_joining", "reporting_to", "ctc_annual", "basic_monthly",
    "hra_monthly", "special_allowance", "other_allowances", "probation_months", "notice_period",
    "working_hours", "leave_per_year", "valid_till", "last_working_day", "conduct",
    "signatory_name", "signatory_designation", "terms",
]
NUMBER_FIELDS = {"ctc_annual", "basic_monthly", "hra_monthly", "special_allowance", "other_allowances",
                 "probation_months", "leave_per_year"}
REQUIRED = {
    "offer": ["name", "position", "date_of_joining", "ctc_annual", "valid_till", "signatory_name"],
    "appointment": ["name", "position", "date_of_joining", "ctc_annual", "basic_monthly", "signatory_name"],
    "relieving": ["name", "emp_code", "position", "date_of_joining", "last_working_day", "signatory_name"],
    "experience": ["name", "emp_code", "position", "date_of_joining", "last_working_day", "signatory_name"],
}
LABEL = {"name": "Name", "position": "Position", "date_of_joining": "Date of joining", "ctc_annual": "Annual CTC",
         "valid_till": "Offer valid till", "basic_monthly": "Basic (monthly)", "signatory_name": "Signatory name",
         "emp_code": "Employee code", "last_working_day": "Last working day"}


# ─── helpers ─────────────────────────────────────────────────────

def _user_name():
    from app.models.user import User
    try:
        uid = get_jwt_identity()
        u = User.query.get(int(uid)) if uid else None
        return u.username if u else None
    except Exception:
        return None


def can(letter_type, action):
    return holds(PAGE_CODE.get(letter_type, "offer_letter"), action)


def _deny(letter_type, action):
    if not can(letter_type, action):
        return res("Access denied", [], 403)
    return None


def _clean_details(raw):
    out = {}
    for k in DETAIL_FIELDS:
        if k not in (raw or {}):
            continue
        v = raw[k]
        if isinstance(v, str):
            v = v.strip()
        if v in ("", None):
            continue
        if k in NUMBER_FIELDS:
            try:
                v = float(v)
                v = int(v) if v.is_integer() else v
            except (TypeError, ValueError):
                raise ValueError(f"{LABEL.get(k, k.replace('_', ' ').title())} must be a number")
        out[k] = v
    return out


def _fy(d):
    y = d.year if d.month >= 4 else d.year - 1
    return f"{y}-{str(y + 1)[-2:]}"


def _next_ref(letter_type, letter_date):
    prefix = f"{LETTER_TYPES[letter_type][0]}/{_fy(letter_date)}/"
    last = (db.session.query(HrLetter.ref_no).filter(HrLetter.ref_no.like(f"{prefix}%"))
            .order_by(HrLetter.ref_no.desc()).first())
    seq = int(last[0].rsplit("/", 1)[-1]) + 1 if last else 1
    return f"{prefix}{seq:04d}"


def _last_signatory():
    last = HrLetter.query.filter(HrLetter.status != "Draft").order_by(HrLetter.id.desc()).first()
    d = last.details_dict if last else {}
    return {k: d[k] for k in ("signatory_name", "signatory_designation") if d.get(k)}


def _active_letters(candidate_id=None, employee_id=None, letter_type=None):
    q = HrLetter.query.filter(HrLetter.status.in_(["Draft", "Issued", "Accepted"]))
    if candidate_id:
        q = q.filter(HrLetter.candidate_id == candidate_id)
    if employee_id:
        q = q.filter(HrLetter.employee_id == employee_id)
    if letter_type:
        q = q.filter(HrLetter.letter_type == letter_type)
    return q.order_by(HrLetter.id.desc()).all()


def accepted_offer(candidate):
    return next((l for l in candidate.letters if l.letter_type == "offer" and l.status == "Accepted"), None)


def offer_ok(candidate):
    """Offer accepted. Candidates from before letters were stored only have the old 'generated' flag."""
    if accepted_offer(candidate):
        return True
    has_letters = any(l.letter_type == "offer" and l.status != "Cancelled" for l in candidate.letters)
    return not has_letters and bool(candidate.offer_letter_generated)


# ─── read ────────────────────────────────────────────────────────

def list_letters(args):
    letter_type = args.get("type") or "offer"
    if letter_type not in LETTER_TYPES:
        return res("Unknown letter type", [], 400)
    denied = _deny(letter_type, "VIEW")
    if denied:
        return denied
    q = HrLetter.query.filter(HrLetter.letter_type == letter_type)
    if args.get("status"):
        q = q.filter(HrLetter.status == args["status"])
    if args.get("candidate_id"):
        q = q.filter(HrLetter.candidate_id == args["candidate_id"])
    if args.get("employee_id"):
        q = q.filter(HrLetter.employee_id == args["employee_id"])
    return res("ok", [l.to_dict() for l in paginate_query(q.order_by(HrLetter.id.desc()))[0]])


def get_letter(letter_id):
    l = HrLetter.query.get(letter_id)
    if not l:
        return res("Letter not found", {}, 404)
    denied = _deny(l.letter_type, "VIEW")
    if denied:
        return denied
    d = l.to_dict()
    d["company"] = company_block()
    d["decline_reasons"] = REASONS.get("Offer Declined", []) if l.letter_type == "offer" else []
    d["history"] = [
        {"ref_no": o.ref_no, "id": o.id, "status": o.status, "letter_date": str(o.letter_date) if o.letter_date else None}
        for o in HrLetter.query.filter(
            HrLetter.letter_type == l.letter_type, HrLetter.id != l.id,
            db.or_(
                db.and_(HrLetter.candidate_id.isnot(None), HrLetter.candidate_id == l.candidate_id),
                db.and_(HrLetter.employee_id.isnot(None), HrLetter.employee_id == l.employee_id),
            ),
        ).order_by(HrLetter.id.desc()).all()
    ]
    return res("ok", d)


def letter_sources(args):
    """Who a new letter of this type can be made for."""
    letter_type = args.get("type") or "offer"
    denied = _deny(letter_type, "VIEW")
    if denied:
        return denied
    out = []
    if letter_type == "offer":
        for c in Candidate.query.filter(Candidate.stage.in_(["Selected", "Offer"])).order_by(Candidate.name).all():
            open_ = [l for l in c.letters if l.letter_type == "offer" and l.status in ("Draft", "Issued", "Accepted")]
            out.append({"kind": "candidate", "id": c.id, "name": c.name, "stage": c.stage,
                        "sub": " · ".join(x for x in [c.job_opening.title if c.job_opening else None, c.stage] if x),
                        "blocked": f"{open_[0].ref_no} is {open_[0].status.lower()}" if open_ else None})
    elif letter_type == "appointment":
        for c in Candidate.query.filter(Candidate.stage.in_(["Offer", "Joined"])).order_by(Candidate.name).all():
            off = accepted_offer(c)
            open_ = [l for l in c.letters if l.letter_type == "appointment" and l.status in ("Draft", "Issued", "Accepted")]
            blocked = None
            if open_:
                blocked = f"{open_[0].ref_no} is {open_[0].status.lower()}"
            elif not offer_ok(c):
                blocked = "offer not accepted yet"
            out.append({"kind": "candidate", "id": c.id, "name": c.name, "stage": c.stage,
                        "sub": " · ".join(x for x in [c.job_opening.title if c.job_opening else None,
                                                      f"offer {off.ref_no} accepted" if off else c.stage] if x),
                        "blocked": blocked})
        for e in Employee.query.filter(db.or_(Employee.employee_status.is_(None), Employee.employee_status != "Inactive")).order_by(Employee.full_name).all():
            open_ = _active_letters(employee_id=e.id, letter_type="appointment")
            out.append({"kind": "employee", "id": e.id, "name": e.full_name, "stage": e.employee_status,
                        "sub": " · ".join(x for x in [e.emp_code, e.designation] if x),
                        "blocked": f"{open_[0].ref_no} is {open_[0].status.lower()}" if open_ else None})
    else:
        for e in Employee.query.order_by(Employee.full_name).all():
            out.append({"kind": "employee", "id": e.id, "name": e.full_name, "stage": e.employee_status,
                        "sub": " · ".join(x for x in [e.emp_code, e.designation] if x), "blocked": None})
    return res("ok", out)


def prefill(args):
    """Default details for a new letter, from the candidate / employee and earlier letters."""
    letter_type = args.get("type") or "offer"
    denied = _deny(letter_type, "VIEW")
    if denied:
        return denied
    d = {"employment_type": "Full-time", "notice_period": "30 days", "probation_months": 6,
         "working_hours": "9:30 AM to 6:30 PM, Monday to Saturday", "leave_per_year": 18}
    d.update(_last_signatory())
    if letter_type == "relieving":
        d["conduct"] = "During the tenure the conduct was found to be good."

    cand = Candidate.query.get(args["candidate_id"]) if args.get("candidate_id") else None
    emp = Employee.query.get(args["employee_id"]) if args.get("employee_id") else None
    if cand:
        job = cand.job_opening
        d.update({k: v for k, v in {
            "name": cand.name, "email": cand.email, "mobile": cand.mobile, "address": cand.current_location,
            "position": job.title if job else None, "department": job.department if job else None,
            "location": job.location if job else None, "employment_type": job.job_type if job and job.job_type else None,
        }.items() if v})
        off = accepted_offer(cand) or next((l for l in cand.letters if l.letter_type == "offer" and l.status == "Issued"), None)
        if off and letter_type == "appointment":
            od = off.details_dict
            for k in ("name", "address", "email", "mobile", "position", "department", "location", "employment_type",
                      "date_of_joining", "ctc_annual", "probation_months", "notice_period", "reporting_to"):
                if od.get(k):
                    d[k] = od[k]
    if emp:
        d.update({k: v for k, v in {
            "name": emp.full_name, "emp_code": emp.emp_code, "email": emp.personal_email or emp.work_email,
            "mobile": emp.personal_mobile, "address": emp.current_address, "position": emp.designation,
            "department": emp.department, "location": emp.work_location, "employment_type": emp.employment_type,
            "date_of_joining": str(emp.date_of_joining) if emp.date_of_joining else None,
            "reporting_to": emp.reporting_manager.username if emp.reporting_manager else None,
            "ctc_annual": float(emp.ctc_annual) if emp.ctc_annual else None,
            "basic_monthly": float(emp.basic_monthly) if emp.basic_monthly else None,
            "hra_monthly": float(emp.hra_monthly) if emp.hra_monthly else None,
            "special_allowance": float(emp.special_allowance) if emp.special_allowance else None,
            "other_allowances": float(emp.other_allowances) if emp.other_allowances else None,
        }.items() if v})
        if letter_type in ("relieving", "experience"):
            ex = next((x for x in sorted(emp.exits, key=lambda x: x.id, reverse=True) if x.status != "Cancelled"), None)
            if ex and ex.last_working_day:
                d["last_working_day"] = str(ex.last_working_day)
    d["_company"] = company_block()
    return res("ok", d)


# ─── write ───────────────────────────────────────────────────────

def _validate_for_issue(letter):
    d = letter.details_dict
    missing = [LABEL.get(k, k) for k in REQUIRED.get(letter.letter_type, []) if d.get(k) in (None, "")]
    if missing:
        return "Fill these before issuing: " + ", ".join(missing)
    if letter.letter_type == "appointment":
        parts = sum(float(d.get(k) or 0) for k in ("basic_monthly", "hra_monthly", "special_allowance", "other_allowances"))
        if d.get("ctc_annual") and parts * 12 > float(d["ctc_annual"]) * 1.0001:
            return f"Monthly salary parts × 12 (₹{parts * 12:,.0f}) are more than the annual CTC (₹{float(d['ctc_annual']):,.0f})"
    return None


def create_letter(data):
    letter_type = data.get("letter_type")
    if letter_type not in LETTER_TYPES:
        return res("Unknown letter type", {}, 400)
    denied = _deny(letter_type, "EDIT")
    if denied:
        return denied
    cand = Candidate.query.get(data["candidate_id"]) if data.get("candidate_id") else None
    emp = Employee.query.get(data["employee_id"]) if data.get("employee_id") else None
    if not cand and not emp:
        return res("Select the candidate or employee", {}, 400)
    if emp and own_refused(emp.id):
        return own_refused(emp.id)

    if letter_type == "offer":
        if not cand:
            return res("An offer letter is made for a candidate", {}, 400)
        if cand.stage not in ("Selected", "Offer"):
            return res(f"{cand.name} is at {cand.stage} — mark them Selected in Recruitment first.", {}, 400)
    if letter_type == "appointment" and cand and not emp:
        if not offer_ok(cand):
            return res(f"{cand.name}'s offer is not accepted yet — record the acceptance on the offer letter first.", {}, 400)
    if letter_type in ("relieving", "experience") and not emp:
        return res("Relieving / experience letters are made for an employee", {}, 400)

    open_ = _active_letters(candidate_id=cand.id if cand else None, employee_id=emp.id if emp and not cand else None,
                            letter_type=letter_type)
    if open_ and letter_type in ("offer", "appointment"):
        o = open_[0]
        return res(f"{o.ref_no} is already {o.status.lower()} for this person — open it, or cancel it to make a new one.",
                   {"id": o.id}, 409)

    try:
        details = _clean_details(data.get("details") or {})
    except ValueError as e:
        return res(str(e), {}, 400)
    letter_date = data.get("letter_date") or date.today().isoformat()
    ld = date.fromisoformat(str(letter_date)[:10])
    letter = HrLetter(
        letter_type=letter_type, candidate_id=cand.id if cand else None, employee_id=emp.id if emp else None,
        letter_date=ld, status="Draft", details=json.dumps(details), created_by=_user_name(),
        ref_no=_next_ref(letter_type, ld),
    )
    db.session.add(letter)
    db.session.commit()
    return res(f"{letter.ref_no} saved as draft", letter.to_dict(), 201)


def update_letter(letter_id, data):
    letter = HrLetter.query.get(letter_id)
    if not letter:
        return res("Letter not found", {}, 404)
    denied = _deny(letter.letter_type, "EDIT")
    if denied:
        return denied
    if own_refused(letter.employee_id):
        return own_refused(letter.employee_id)
    if letter.status != "Draft":
        return res(f"{letter.ref_no} is {letter.status.lower()} — only a draft can be edited. Cancel it and make a new one.", {}, 400)
    try:
        if "details" in data:
            letter.details = json.dumps(_clean_details(data["details"] or {}))
    except ValueError as e:
        return res(str(e), {}, 400)
    if data.get("letter_date"):
        letter.letter_date = date.fromisoformat(str(data["letter_date"])[:10])
    db.session.commit()
    return res("Draft saved", letter.to_dict())


def issue_letter(letter_id):
    from app.modules.hr.recruitment.service import _apply_move

    letter = HrLetter.query.get(letter_id)
    if not letter:
        return res("Letter not found", {}, 404)
    denied = _deny(letter.letter_type, "EDIT")
    if denied:
        return denied
    if own_refused(letter.employee_id):
        return own_refused(letter.employee_id)
    if letter.status != "Draft":
        return res(f"{letter.ref_no} is already {letter.status.lower()}", {}, 400)
    err = _validate_for_issue(letter)
    if err:
        return res(err, {}, 400)

    cand = letter.candidate
    user = _user_name()
    if letter.letter_type == "offer" and cand:
        if cand.stage not in ("Selected", "Offer"):
            return res(f"{cand.name} is at {cand.stage} — the offer can't be issued.", {}, 400)
        cand.offer_letter_generated = True
        if cand.stage == "Selected":
            _apply_move(cand, "Offer", remarks=f"Offer letter {letter.ref_no} issued", user=user)
    if letter.letter_type == "appointment" and cand:
        cand.appointment_letter_generated = True

    letter.status = "Issued"
    letter.issued_at = func.now()
    letter.issued_by = user
    db.session.commit()
    return res(f"{letter.ref_no} issued", letter.to_dict())


def respond_letter(letter_id, data):
    from app.modules.hr.recruitment.service import _apply_move, _check_move

    letter = HrLetter.query.get(letter_id)
    if not letter:
        return res("Letter not found", {}, 404)
    denied = _deny(letter.letter_type, "EDIT")
    if denied:
        return denied
    if letter.letter_type not in RESPONDS:
        return res("This letter is not accepted or declined", {}, 400)
    if letter.status != "Issued":
        return res(f"{letter.ref_no} is {letter.status.lower()} — only an issued letter can be accepted or declined.", {}, 400)
    response = data.get("response")
    if response not in ("Accepted", "Declined"):
        return res("Response must be Accepted or Declined", {}, 400)
    remarks = (data.get("remarks") or "").strip() or None

    cand = letter.candidate
    if response == "Declined" and letter.letter_type == "offer" and cand and cand.stage == "Offer":
        reason = data.get("reason")
        err = _check_move(cand, "Offer Declined", reason, remarks)
        if err:
            return res(err, {}, 400)
        _apply_move(cand, "Offer Declined", reason, f"{letter.ref_no} declined" + (f" — {remarks}" if remarks else ""),
                    user=_user_name())
        cand.offer_letter_generated = False
    elif response == "Declined" and letter.letter_type == "appointment" and cand:
        cand.appointment_letter_generated = False

    if response == "Accepted" and letter.letter_type == "offer" and cand:
        d = letter.details_dict
        if d.get("date_of_joining"):
            note = f"Joining on {d['date_of_joining']}"
            remarks = f"{remarks} · {note}" if remarks else note

    letter.status = response
    letter.responded_at = func.now()
    letter.response_remarks = remarks
    db.session.commit()
    return res(f"{letter.ref_no} marked {response.lower()}", letter.to_dict())


def cancel_letter(letter_id, data):
    letter = HrLetter.query.get(letter_id)
    if not letter:
        return res("Letter not found", {}, 404)
    denied = _deny(letter.letter_type, "EDIT")
    if denied:
        return denied
    if letter.status not in ("Draft", "Issued", "Accepted"):
        return res(f"{letter.ref_no} is already {letter.status.lower()}", {}, 400)
    remarks = (data.get("remarks") or "").strip()
    if letter.status != "Draft" and not remarks:
        return res("Write why this letter is cancelled", {}, 400)
    cand = letter.candidate
    if cand and cand.stage == "Joined" and letter.status == "Accepted":
        return res(f"{cand.name} has joined — this letter can't be cancelled.", {}, 400)

    was = letter.status
    letter.status = "Cancelled"
    letter.response_remarks = remarks or "Draft discarded"
    letter.responded_at = func.now()
    if cand and was in ("Issued", "Accepted"):
        others = [l for l in cand.letters if l.id != letter.id and l.letter_type == letter.letter_type
                  and l.status in ("Issued", "Accepted")]
        if not others:
            if letter.letter_type == "offer":
                cand.offer_letter_generated = False
            elif letter.letter_type == "appointment":
                cand.appointment_letter_generated = False
    db.session.commit()
    return res(f"{letter.ref_no} cancelled", letter.to_dict())


def company_block():
    from app.models.companies import Company
    company = Company.query.order_by(Company.id).first()
    return {
        "name": company.company_name if company else None,
        "address": (company.registered_address or company.corporate_address) if company else None,
        "email": company.email if company else None,
        "phone": company.contact_number if company else None,
    }


def print_letter(print_uuid):
    letter = HrLetter.query.filter_by(print_uuid=print_uuid).first()
    if not letter or letter.status == "Cancelled":
        return res("Letter not found", {}, 404)
    d = letter.to_dict()
    d["company"] = company_block()
    return res("ok", d)


# ─── used by recruitment when a candidate joins ──────────────────

def joining_details(candidate):
    """Salary / role details from the candidate's appointment (or offer) letter, for the new employee record."""
    letters = sorted(candidate.letters, key=lambda l: l.id, reverse=True)
    appt = next((l for l in letters if l.letter_type == "appointment" and l.status in ("Issued", "Accepted")), None)
    off = next((l for l in letters if l.letter_type == "offer" and l.status == "Accepted"), None)
    d = {}
    for l in (off, appt):  # appointment wins
        if l:
            d.update(l.details_dict)
    return d
