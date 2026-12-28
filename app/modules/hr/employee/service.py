import json
import time
from datetime import date, timedelta
from app.extensions import db
from app.utils.pagination import paginate_query
from app.response import res
from app.models.employee import Employee
from app.modules.hr.access import OWN, PAY_FIELDS, has_payroll, in_hr, is_own
from app.cloudinary_uploader import upload_file_to_bunny


DIRECTORY = ("id", "emp_code", "full_name", "designation", "department", "date_of_joining", "employment_type",
             "employee_status", "work_location", "work_email", "reporting_manager", "reporting_manager_id")
PAY_DOCS = ("bank_proof",)


def _docs(raw):
    try:
        docs = json.loads(raw or "[]")
        return docs if isinstance(docs, list) else []
    except ValueError:
        return []


def _shown(d):
    """What this person may see of an employee: HR with the Payroll tick everything, HR without it no
    salary or bank details, everybody else the directory."""
    if not in_hr():
        return {k: d[k] for k in DIRECTORY if k in d}
    if has_payroll():
        return d
    d = {k: v for k, v in d.items() if k not in PAY_FIELDS and k != "exit"}
    if "letters" in d:                         # the print page of a letter shows the salary
        d["letters"] = [{k: v for k, v in x.items() if k != "print_uuid"} for x in d["letters"]]
    if "other_doc_urls" in d:
        d["other_doc_urls"] = json.dumps([x for x in _docs(d["other_doc_urls"]) if x.get("doc_type") not in PAY_DOCS])
    return d


def _changes_own_terms(emp, data):
    """HR may correct their own address, not their own salary, manager or status."""
    def same(a, b):
        if a in (None, "") or b in (None, ""):
            return (a or None) == (b or None) or (not a and not b)
        try:
            return float(a) == float(b)
        except (TypeError, ValueError):
            return str(a) == str(b)
    return any(f in data and not same(data[f], getattr(emp, f))
               for f in PAY_FIELDS + ("reporting_manager_id", "employee_status", "date_of_joining"))


def get_all_employees(data):
    q = Employee.query
    search = data.get("search", "").strip()
    dept = data.get("department", "").strip()
    status = data.get("status", "").strip()

    if search:
        q = q.filter(
            db.or_(
                Employee.full_name.ilike(f"%{search}%"),
                Employee.emp_code.ilike(f"%{search}%"),
                Employee.designation.ilike(f"%{search}%"),
            )
        )
    if dept:
        q = q.filter(Employee.department == dept)
    if status:
        q = q.filter(Employee.employee_status == status)

    employees = paginate_query(q.order_by(Employee.full_name))[0]
    return res("ok", [_shown(e.to_dict()) for e in employees])


def get_employee(emp_id):
    from app.models.onboarding import OnboardingTask
    from app.models.employee_exit import EmployeeExit
    from app.models.hr_letter import HrLetter

    emp = Employee.query.get(emp_id)
    if not emp:
        return res("Employee not found", {}, 404)
    d = emp.to_detail_dict()
    tasks = OnboardingTask.query.filter_by(employee_id=emp.id).all()
    done = sum(1 for t in tasks if t.status in ("Done", "NA"))
    d["onboarding"] = {"total": len(tasks), "done": done,
                       "pct": round(done / len(tasks) * 100) if tasks else 0} if tasks else None
    d["letters"] = [{"id": l.id, "ref_no": l.ref_no, "letter_type": l.letter_type, "status": l.status,
                     "letter_date": str(l.letter_date) if l.letter_date else None, "print_uuid": l.print_uuid}
                    for l in HrLetter.query.filter_by(employee_id=emp.id).order_by(HrLetter.id.desc()).all()]
    from app.models.user import User
    from app.modules.hr.employee.user_link import user_brief
    d["login"] = user_brief(User.query.get(emp.user_id)) if emp.user_id else None
    x = EmployeeExit.query.filter_by(employee_id=emp.id).filter(EmployeeExit.status != "Cancelled") \
        .order_by(EmployeeExit.id.desc()).first()
    d["exit"] = x.to_dict() if x else None
    return res("ok", _shown(d))


def get_summary():
    """Head-count figures for the Employee Master list."""
    from sqlalchemy import func
    rows = db.session.query(Employee.employee_status, func.count()).group_by(Employee.employee_status).all()
    by_status = {(k or "Active"): v for k, v in rows}
    month_start = date.today().replace(day=1)
    joined = Employee.query.filter(Employee.date_of_joining >= month_start).count()
    probation = Employee.query.filter(Employee.probation_end_date.isnot(None),
                                      Employee.probation_end_date >= date.today(),
                                      Employee.probation_end_date <= date.today() + timedelta(days=30),
                                      Employee.confirmation_date.is_(None)).count()
    return res("ok", {"total": sum(by_status.values()), "by_status": by_status,
                      "joined_this_month": joined, "probation_due_30d": probation})


def get_next_code():
    from app.modules.hr.recruitment.service import next_emp_code
    return res("ok", {"emp_code": next_emp_code()})


def create_employee(data):
    data = {k: (None if isinstance(v, str) and not v.strip() else v) for k, v in data.items()}
    if not has_payroll():
        data = {k: v for k, v in data.items() if k not in PAY_FIELDS}
    if not data.get("full_name"):
        return res("Full name is required", {}, 400)
    if not data.get("emp_code"):
        from app.modules.hr.recruitment.service import next_emp_code
        data["emp_code"] = next_emp_code()
    if Employee.query.filter_by(emp_code=data["emp_code"]).first():
        return res(f"Employee code {data['emp_code']} already exists", {}, 400)

    emp = Employee(
        emp_code=data["emp_code"],
        full_name=data["full_name"],
        date_of_birth=data.get("date_of_birth"),
        gender=data.get("gender"),
        blood_group=data.get("blood_group"),
        nationality=data.get("nationality"),
        mother_tongue=data.get("mother_tongue"),
        marital_status=data.get("marital_status"),
        personal_mobile=data.get("personal_mobile"),
        personal_email=data.get("personal_email"),
        current_address=data.get("current_address"),
        permanent_address=data.get("permanent_address"),
        aadhaar_masked=data.get("aadhaar_masked"),
        pan_number=data.get("pan_number"),
        passport_number=data.get("passport_number"),
        passport_expiry=data.get("passport_expiry"),
        emergency_contact_name=data.get("emergency_contact_name"),
        emergency_contact_relation=data.get("emergency_contact_relation"),
        emergency_contact_mobile=data.get("emergency_contact_mobile"),
        designation=data.get("designation"),
        department=data.get("department"),
        date_of_joining=data.get("date_of_joining"),
        employment_type=data.get("employment_type"),
        employee_status=data.get("employee_status") or "Active",
        grade_band=data.get("grade_band"),
        reporting_manager_id=data.get("reporting_manager_id"),
        work_location=data.get("work_location"),
        cost_centre=data.get("cost_centre"),
        probation_end_date=data.get("probation_end_date"),
        confirmation_date=data.get("confirmation_date"),
        work_email=data.get("work_email"),
        desk_seat_number=data.get("desk_seat_number"),
        ctc_annual=data.get("ctc_annual") or 0,
        basic_monthly=data.get("basic_monthly") or 0,
        hra_monthly=data.get("hra_monthly") or 0,
        special_allowance=data.get("special_allowance") or 0,
        other_allowances=data.get("other_allowances") or 0,
        pf_applicable=data.get("pf_applicable", True),
        pf_uan=data.get("pf_uan"),
        esi_applicable=data.get("esi_applicable", False),
        gratuity_eligible=data.get("gratuity_eligible", True),
        bank_name=data.get("bank_name"),
        bank_account_masked=data.get("bank_account_masked"),
        ifsc_code=data.get("ifsc_code"),
        payment_mode=data.get("payment_mode"),
        degree=data.get("degree"),
        specialization=data.get("specialization"),
        university=data.get("university"),
        year_of_passing=data.get("year_of_passing"),
        percentage_cgpa=data.get("percentage_cgpa"),
        total_experience=data.get("total_experience"),
        relevant_experience=data.get("relevant_experience"),
        primary_skills=data.get("primary_skills"),
        secondary_skills=data.get("secondary_skills"),
        cv_url=data.get("cv_url"),
        other_doc_urls=data.get("other_doc_urls"),
    )
    db.session.add(emp)
    db.session.flush()
    if data.get("user_id"):
        from app.models.user import User
        from app.modules.hr.employee import user_link
        u = User.query.get(int(data["user_id"]))
        if not u:
            db.session.rollback()
            return res("Login not found", {}, 404)
        try:
            user_link.link(u, emp)
        except user_link.LinkError as err:
            db.session.rollback()
            return res(str(err), {}, 409)
    db.session.commit()
    return res("Employee created", _shown(emp.to_detail_dict()), 201)


def login_options():
    """ERP logins that have no employee yet (to link one to an employee)."""
    from app.modules.hr.employee import user_link
    return res("ok", user_link.free_users())


def set_employee_login(emp_id, data):
    """Link a login to this employee ({"user_id": n}) or remove the link ({"user_id": null}).
    Removing keeps both records: the employee stays, the login keeps working without an employee."""
    from app.models.user import User
    from app.modules.hr.employee import user_link
    emp = Employee.query.get(emp_id)
    if not emp:
        return res("Employee not found", {}, 404)
    if is_own(emp.id):
        return res(OWN, {}, 403)
    uid = data.get("user_id")
    try:
        if uid:
            u = User.query.get(int(uid))
            if not u:
                return res("Login not found", {}, 404)
            if emp.user_id and emp.user_id != u.id:
                user_link.unlink_employee(emp)
            user_link.link(u, emp)
            msg = f"Linked to login {u.username}"
        else:
            old = user_link.unlink_employee(emp)
            msg = f"Login {old.username} unlinked; it keeps working without an employee record" if old \
                else "No login was linked"
    except user_link.LinkError as err:
        db.session.rollback()
        return res(str(err), {}, 409)
    db.session.commit()
    d = emp.to_detail_dict()
    d["login"] = user_link.user_brief(User.query.get(emp.user_id)) if emp.user_id else None
    return res(msg, _shown(d))


def update_employee(emp_id, data):
    emp = Employee.query.get(emp_id)
    if not emp:
        return res("Employee not found", {}, 404)

    # Employee code is locked once saved.
    new_code = data.get("emp_code")
    if new_code is not None and str(new_code).strip() and str(new_code).strip() != (emp.emp_code or ""):
        return res("Employee code cannot be changed once saved", {}, 400)
    if not has_payroll():                      # not shown to this person, so not saved from their form either
        data = {k: v for k, v in data.items() if k not in PAY_FIELDS and k != "other_doc_urls"}
    if is_own(emp.id) and _changes_own_terms(emp, data):
        return res("You cannot change your own salary, manager, status or joining date. "
                   "Another HR person must do it.", {}, 403)

    fields = [
        "full_name", "date_of_birth", "gender", "blood_group", "nationality",
        "mother_tongue", "marital_status", "personal_mobile", "personal_email",
        "current_address", "permanent_address", "aadhaar_masked", "pan_number",
        "passport_number", "passport_expiry", "emergency_contact_name",
        "emergency_contact_relation", "emergency_contact_mobile", "designation",
        "department", "date_of_joining", "employment_type", "employee_status",
        "grade_band", "reporting_manager_id", "work_location", "cost_centre",
        "probation_end_date", "confirmation_date", "work_email", "desk_seat_number",
        "ctc_annual", "basic_monthly", "hra_monthly", "special_allowance",
        "other_allowances", "pf_applicable", "pf_uan", "esi_applicable",
        "gratuity_eligible", "bank_name", "bank_account_masked", "ifsc_code",
        "payment_mode", "degree", "specialization", "university", "year_of_passing",
        "percentage_cgpa", "total_experience", "relevant_experience",
        "primary_skills", "secondary_skills", "cv_url", "other_doc_urls",
    ]
    for f in fields:
        if f in data:
            v = data[f]
            setattr(emp, f, None if isinstance(v, str) and not v.strip() else v)
    if not (emp.full_name or "").strip():
        return res("Full name is required", {}, 400)

    db.session.commit()
    return res("Employee updated", _shown(emp.to_detail_dict()))


def get_departments():
    rows = db.session.query(Employee.department).filter(
        Employee.department.isnot(None)
    ).distinct().all()
    depts = sorted([r[0] for r in rows if r[0]])
    return res("ok", depts)


def upload_employee_doc(emp_id, file, data):
    emp = Employee.query.get(emp_id)
    if not emp:
        return res("Employee not found", {}, 404)
    if not file:
        return res("No file provided", {}, 400)

    doc_type = data.get("doc_type", "other")
    doc_name = data.get("doc_name") or doc_type.replace("_", " ").title()

    url = upload_file_to_bunny(file, "hr", f"employee/{emp_id}", f"{doc_type}_{emp.emp_code}_{int(time.time())}")
    if not url:
        return res("Upload failed", {}, 500)

    if doc_type == "cv":
        emp.cv_url = url
    else:
        try:
            existing = json.loads(emp.other_doc_urls or "[]")
            if not isinstance(existing, list):
                existing = []
        except Exception:
            existing = []
        existing = [d for d in existing if d.get("doc_type") != doc_type]
        existing.append({"id": str(int(time.time())), "name": doc_name, "url": url, "doc_type": doc_type})
        emp.other_doc_urls = json.dumps(existing)

    db.session.commit()
    return res("Uploaded", _shown(emp.to_detail_dict()))


def get_my_profile(user_id):
    """
    The logged-in user's own profile (My Profile page). No HR permission needed,
    so ONLY non-sensitive fields: no salary, bank, Aadhaar / PAN / passport.
    The Employee record is matched to the login by emp_code.
    """
    from sqlalchemy import func
    from app.models.user import User
    from app.models.project_role import ProjectUserRole

    user = User.query.get(int(user_id))
    if not user:
        return res("User not found", {}, 404)
    from app.modules.hr.employee import personal
    from app.modules.hr.timeoff.common import employee_of_user
    emp = employee_of_user(user.id)

    projects = []
    for r in ProjectUserRole.query.filter_by(user_id=user.id).all():
        if r.project:
            projects.append({
                "projectCode": r.project.project_code,
                "projectName": r.project.project_name,
                "designation": r.designation.name if r.designation else None,
            })

    manager = User.query.get(emp.reporting_manager_id) if emp and emp.reporting_manager_id else None
    d = lambda v: v.isoformat() if v else None  # noqa: E731
    return res("ok", {
        "userId": user.id,
        "name": emp.full_name if emp else user.username,
        "loginUsername": user.login_username,
        "empCode": user.emp_code,
        "email": user.email,
        "mobile": user.mobile,
        "whatsapp": user.wp_mobile,
        "role": user.global_role.name if user.global_role else None,
        "profilePicture": user.profile_picture,
        **personal.as_json(emp or user),
        "projects": projects,
        "employee": None if not emp else {
            "id": emp.id,
            "designation": emp.designation,
            "department": emp.department,
            "employmentType": emp.employment_type,
            "status": emp.employee_status,
            "gradeBand": emp.grade_band,
            "dateOfJoining": d(emp.date_of_joining),
            "probationEndDate": d(emp.probation_end_date),
            "confirmationDate": d(emp.confirmation_date),
            "workLocation": emp.work_location,
            "workEmail": emp.work_email,
            "deskSeat": emp.desk_seat_number,
            "reportingManager": manager.username if manager else None,
            "bloodGroup": emp.blood_group,
            "emergencyContactName": emp.emergency_contact_name,
            "emergencyContactRelation": emp.emergency_contact_relation,
            "emergencyContactMobile": emp.emergency_contact_mobile,
            "primarySkills": emp.primary_skills,
        },
    })
