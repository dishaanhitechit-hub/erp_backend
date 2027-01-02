"""Circulars and notices.

Publishing shows it on the dashboard and as a popup to the people it is for, sends an
in-app / phone notification, and — when HR ticks them — a WhatsApp message to each
employee's number and a post on the website's News page.
"""
import logging
import os
import re
from calendar import isleap
from datetime import date, datetime, timedelta

from sqlalchemy import and_, extract, func, or_

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.employee import Employee
from app.models.hr_notice import KINDS, HrNotice, HrNoticeRead, HrNoticeRecipient
from app.models.recruitment import today_ist, website_base_url
from app.models.user import User
from app.models.whatsapp_log import WhatsappLog
from app.modules.communication.whatsapp_service import _do_send, normalize_phone
from app.modules.hr.access import in_hr
from app.modules.hr.recruitment.rich_text import MAX_HTML, save_picture, to_html, to_text
from app.modules.hr.timeoff.common import employee_of_user, next_no, perm, uid
from app.response import res
from app.utils import runtime_store
from app.utils.background import run_in_background
from app.utils.date_utils import created_ts_db

log = logging.getLogger(__name__)

PAGE = {"Circular": "circular", "Notice": "notice"}
PREFIX = {"Circular": "CIR", "Notice": "NOT"}
WA_MODULE = "hr_notice"
BIRTHDAY_MODULE = "hr_birthday"
BIRTHDAY_TEMPLATE = "birthday_wish"
IMAGE_FOLDER = "notices"


def _user_name():
    u = User.query.get(uid() or 0)
    return u.username if u else None


def _can(kind, action):
    return perm(PAGE[kind], "EDIT") or (action == "VIEW" and perm(PAGE[kind], "VIEW"))


def _load(notice_id, action, lock=False):
    """(notice, None) or (None, refusal)."""
    q = HrNotice.query.filter_by(id=notice_id)
    n = (q.with_for_update() if lock else q).first()
    if not n:
        return None, res("Not found", {}, 404)
    if not _can(n.kind, action):
        return None, res("Access denied", {}, 403)
    if not in_hr() and n.raised_by != uid():     # outside an HR login: the drafts they wrote themselves
        return None, res("Access denied", {}, 403)
    return n, None


def _excerpt(n, limit):
    text = " ".join((to_text(n.body) or "").split())
    return text if len(text) <= limit else text[:limit - 1].rstrip() + "…"


def website_slug(n):
    words = re.sub(r"[^a-z0-9]+", "-", n.title.lower()).strip("-")[:80].strip("-")
    return "-".join(x for x in (n.kind.lower(), words, str(n.id)) if x)


def website_url(n):
    return f"{website_base_url()}/news/{website_slug(n)}" if n.on_website and n.status == "Published" else None


# ─── people ──────────────────────────────────────────────────────

def _active_employees():
    return Employee.query.filter(or_(Employee.employee_status.is_(None), Employee.employee_status != "Inactive"))


def _phones(emps):
    """{employee id: WhatsApp number}: the employee's own mobile, else the number of their login."""
    users = {u.id: u for u in User.query.filter(User.id.in_([e.user_id for e in emps if e.user_id])).all()}
    out = {}
    for e in emps:
        u = users.get(e.user_id)
        for raw in (e.personal_mobile, u and u.wp_mobile, u and u.mobile):
            phone = normalize_phone(raw or "")
            if phone and re.fullmatch(r"\+\d{11,15}", phone):
                out[e.id] = phone
                break
    return out


def employees():
    emps = _active_employees().order_by(Employee.full_name).all()
    phones = _phones(emps)
    return res("ok", [{
        "id": e.id, "emp_code": e.emp_code, "full_name": e.full_name, "designation": e.designation,
        "department": e.department, "work_location": e.work_location, "has_phone": e.id in phones,
    } for e in emps])


# ─── read ────────────────────────────────────────────────────────

def _brief(n):
    return {
        "id": n.id, "kind": n.kind, "ref_no": n.ref_no, "title": n.title, "body": to_html(n.body),
        "status": n.status, "published_at": created_ts_db(n.published_at), "published_by": n.published_by,
    }


def _read_counts(ids):
    """{notice id: how many of the employees it was sent to have read it}"""
    return dict(db.session.query(HrNoticeRecipient.notice_id, func.count())
                .join(Employee, Employee.id == HrNoticeRecipient.employee_id)
                .join(HrNoticeRead, (HrNoticeRead.notice_id == HrNoticeRecipient.notice_id)
                      & (HrNoticeRead.user_id == Employee.user_id))
                .filter(HrNoticeRecipient.notice_id.in_(ids)).group_by(HrNoticeRecipient.notice_id).all())


def _full(n, counts=None):
    return {
        **_brief(n),
        "audience": n.audience, "show_until": str(n.show_until) if n.show_until else None,
        "on_website": n.on_website, "website_url": website_url(n), "send_whatsapp": n.send_whatsapp,
        "recipient_count": len(n.recipients), "read_count": (_read_counts([n.id]) if counts is None else counts).get(n.id, 0),
        "created_by": n.created_by, "createdTs": created_ts_db(n.created_at),
        "withdrawn_at": created_ts_db(n.withdrawn_at),
    }


def list_notices(kind):
    if kind not in KINDS:
        return res("Choose circular or notice", {}, 400)
    if not _can(kind, "VIEW"):
        return res("Access denied", [], 403)
    q = HrNotice.query.filter_by(kind=kind)
    if not in_hr():
        q = q.filter(HrNotice.raised_by == uid())
    rows = q.order_by(HrNotice.id.desc()).all()
    counts = _read_counts([n.id for n in rows])
    return res("ok", [_full(n, counts) for n in rows])


def _wa_status(n):
    """{phone: latest status}"""
    rows = (WhatsappLog.query.filter_by(module_code=WA_MODULE, record_id=n.id).order_by(WhatsappLog.id).all())
    return {r.phone: r.status for r in rows}


def detail(notice_id):
    n, denied = _load(notice_id, "VIEW")
    if denied:
        return denied
    wa = _wa_status(n)
    read_users = {r.user_id for r in n.reads}
    people = sorted(n.recipients, key=lambda r: r.employee.full_name.lower())
    return res("ok", {**_full(n), "recipients": [{
        "employee_id": r.employee_id, "emp_code": r.employee.emp_code, "full_name": r.employee.full_name,
        "department": r.employee.department, "read": r.employee.user_id in read_users,
        "has_login": bool(r.employee.user_id),
        "whatsapp": None if not n.send_whatsapp or n.status == "Draft"
        else "no number" if not r.phone else wa.get(r.phone, "waiting"),
    } for r in people]})


def _visible_to(user_id):
    """Published ones this login may see; None for a guest, who sees nothing of the company."""
    user = User.query.get(user_id or 0)
    if not user or (user.global_role and user.global_role.name == "guest"):
        return None
    emp = employee_of_user(user_id)
    mine_ = db.session.query(HrNoticeRecipient.notice_id).filter(
        HrNoticeRecipient.employee_id == (emp.id if emp else 0))
    return HrNotice.query.filter(HrNotice.status == "Published",
                                 or_(HrNotice.audience == "all", HrNotice.id.in_(mine_)))


def mine(kind=None, unread_only=False):
    user_id = uid()
    q = _visible_to(user_id)
    if q is None:
        return res("ok", [])
    if kind in KINDS:
        q = q.filter(HrNotice.kind == kind)
    read = {r for (r,) in db.session.query(HrNoticeRead.notice_id).filter_by(user_id=user_id)}
    if unread_only:
        q = q.filter(or_(HrNotice.show_until.is_(None), HrNotice.show_until >= today_ist()))
        if read:
            q = q.filter(HrNotice.id.notin_(read))
    q = q.order_by(HrNotice.published_at.desc(), HrNotice.id.desc())
    rows = q.limit(20).all() if unread_only else paginate_query(q)[0]
    return res("ok", [{**_brief(n), "read": n.id in read} for n in rows])


def mark_read(notice_id):
    user_id = uid()
    q = _visible_to(user_id)
    if q is None or not q.filter(HrNotice.id == notice_id).first():
        return res("Not found", {}, 404)
    _mark(notice_id, user_id)
    db.session.commit()
    return res("ok", {})


def _mark(notice_id, user_id):
    from sqlalchemy.dialects.postgresql import insert
    db.session.execute(insert(HrNoticeRead).values(notice_id=notice_id, user_id=user_id)
                       .on_conflict_do_nothing(constraint="uq_hr_notice_read"))


# ─── write ───────────────────────────────────────────────────────

def _apply(n, data):
    """Copy the form into the draft. Returns an error message or None."""
    title = " ".join(str(data.get("title") or "").split())
    if not title:
        return "Write the title."
    if len(title) > 200:
        return "The title is too long (200 characters at most)."
    if len(str(data.get("body") or "")) > MAX_HTML:
        return "The text is too long."
    body = to_html(data.get("body"))
    if not body:
        return f"Write the {n.kind.lower()}."
    until = data.get("show_until") or None
    if until:
        try:
            until = date.fromisoformat(str(until)[:10])
        except ValueError:
            return "Enter a valid date for the popup."
    audience = "selected" if data.get("audience") == "selected" else "all"
    ids = set()
    if audience == "selected":
        try:
            wanted = {int(i) for i in data.get("employee_ids") or []}
        except (TypeError, ValueError):
            return "Choose the employees again."
        ids = {i for (i,) in _active_employees().filter(Employee.id.in_(wanted)).with_entities(Employee.id)}
    n.title, n.body, n.show_until, n.audience = title, body, until, audience
    n.on_website = data.get("on_website") is True
    n.send_whatsapp = data.get("send_whatsapp") is True
    have = {r.employee_id: r for r in n.recipients}
    for i in have.keys() - ids:
        n.recipients.remove(have[i])
    for i in ids - have.keys():
        n.recipients.append(HrNoticeRecipient(employee_id=i))
    return None


def create(data):
    kind = data.get("kind")
    if kind not in KINDS:
        return res("Choose circular or notice", {}, 400)
    if not _can(kind, "EDIT"):
        return res("Access denied", {}, 403)
    n = HrNotice(kind=kind, status="Draft", created_by=_user_name(), raised_by=uid())
    problem = _apply(n, data)
    if problem:
        db.session.rollback()
        return res(problem, {}, 400)
    # one number at a time
    db.session.execute(db.text("SELECT pg_advisory_xact_lock(727302)"))
    n.ref_no = next_no(HrNotice, HrNotice.ref_no, PREFIX[kind])
    db.session.add(n)
    db.session.commit()
    return res("Draft saved", _full(n), 201)


def update(notice_id, data):
    n, denied = _load(notice_id, "EDIT", lock=True)
    if denied:
        return denied
    if n.status != "Draft":
        return res(f"{n.ref_no} is {n.status.lower()} and can't be changed. Withdraw it and make a new one.", {}, 400)
    problem = _apply(n, data)
    if problem:
        db.session.rollback()
        return res(problem, {}, 400)
    db.session.commit()
    return res("Draft saved", _full(n))


def delete_draft(notice_id):
    n, denied = _load(notice_id, "EDIT", lock=True)
    if denied:
        return denied
    if n.status != "Draft":
        return res("Only a draft can be deleted. Withdraw it instead.", {}, 400)
    db.session.delete(n)
    db.session.commit()
    return res("Draft deleted", {})


def publish(notice_id):
    n, denied = _load(notice_id, "EDIT", lock=True)   # locked: a double click can't send twice
    if denied:
        return denied
    if n.status != "Draft":
        return res(f"{n.ref_no} is already {n.status.lower()}", {}, 400)
    if n.show_until and n.show_until < today_ist():
        return res("The popup date is over. Choose a later date.", {}, 400)
    if n.audience == "all":
        have = {r.employee_id for r in n.recipients}
        for e in _active_employees().all():
            if e.id not in have:
                n.recipients.append(HrNoticeRecipient(employee_id=e.id))
        db.session.flush()
    elif not n.recipients:
        return res("Choose at least one employee.", {}, 400)

    emps = Employee.query.filter(Employee.id.in_([r.employee_id for r in n.recipients])).all()
    phones = _phones(emps)
    for r in n.recipients:
        r.phone = phones.get(r.employee_id)
    n.status = "Published"
    n.published_by = _user_name()
    n.published_at = func.now()
    me = uid()
    if me:
        _mark(n.id, me)     # no popup for the person who wrote it
    db.session.commit()

    run_in_background(tell_in_app, n.id, me)
    if n.send_whatsapp:
        run_in_background(send_whatsapp, n.id)
    return res(f"{n.ref_no} published", _full(n))


def withdraw(notice_id):
    n, denied = _load(notice_id, "EDIT", lock=True)
    if denied:
        return denied
    if n.status != "Published":
        return res("Only a published one can be withdrawn.", {}, 400)
    n.status = "Withdrawn"
    n.withdrawn_at = func.now()
    db.session.commit()
    return res(f"{n.ref_no} withdrawn", _full(n))


def set_website(notice_id, on):
    n, denied = _load(notice_id, "EDIT", lock=True)
    if denied:
        return denied
    if n.status != "Published":
        return res("Publish it first.", {}, 400)
    n.on_website = on
    db.session.commit()
    return res("Posted on the website" if on else "Removed from the website", _full(n))


def upload_picture(file):
    url, problem = save_picture(file, IMAGE_FOLDER)
    return res(problem, {}, 400) if problem else res("Picture added", {"url": url}, 201)


# ─── sending ─────────────────────────────────────────────────────

def tell_in_app(notice_id, author_id=None):
    from app.modules.communication.chatting.notification_service import push_notification
    n = HrNotice.query.get(notice_id)
    if not n:
        return
    if n.audience == "all":
        users = [u.id for u in User.query.filter(User.is_active.isnot(False)).all()
                 if not (u.global_role and u.global_role.name == "guest")]
    else:
        users = [r.employee.user_id for r in n.recipients if r.employee.user_id]
    title, body, link = f"{n.kind}: {n.title}", _excerpt(n, 180), f"/hr-management/{PAGE[n.kind]}"
    for u in users:
        if u == author_id:
            continue
        try:
            push_notification(u, "hr_notice", title, body, {"link": link, "id": notice_id})
        except Exception:
            db.session.rollback()
            log.warning("HR notice %s: user %s was not notified", notice_id, u, exc_info=True)


def send_whatsapp(notice_id):
    """One after another in a single background task, so a long list doesn't hold up approvals and OTPs.
    Numbers that already got it are skipped, so running it again only sends what is missing."""
    n = HrNotice.query.get(notice_id)
    if not n or n.status != "Published":
        return
    done = _wa_status(n)
    phones = sorted({r.phone for r in n.recipients if r.phone and done.get(r.phone) in (None, "failed")})
    base = (os.getenv("FRONTEND_BASE_URL") or "https://132.154.156.82").rstrip("/")
    params = {
        "sender_name": "HR Department",
        "ping_type": f"Company {n.kind}",
        "details": f"{n.ref_no} {n.title}: {_excerpt(n, 600)}",
        "erp_link": website_url(n) or f"{base}/hr-management/{PAGE[n.kind]}",
    }
    db.session.rollback()   # don't hold a database connection between messages
    for phone in phones:
        _do_send(phone, os.getenv("HR_NOTICE_WA_TEMPLATE") or "erp_ping_alert", params, None, "", False,
                 WA_MODULE, notice_id, None, "NOTICE")


def send_whatsapp_again(notice_id):
    n, denied = _load(notice_id, "EDIT", lock=True)
    if denied:
        return denied
    if n.status != "Published":
        return res("Publish it first.", {}, 400)
    done = _wa_status(n)
    left = {r.phone for r in n.recipients if r.phone and done.get(r.phone) in (None, "failed")}
    if not left:
        return res("Everyone with a number has got it.", {}, 400)
    n.send_whatsapp = True
    db.session.commit()
    run_in_background(send_whatsapp, notice_id)
    return res(f"Sending to {len(left)} number(s)", _full(n))


# ─── birthday wishes ─────────────────────────────────────────────

# The text is in the Meta template BIRTHDAY_TEMPLATE (language English, one named value {{employee_name}}).
# HR_BIRTHDAY_WHATSAPP=false in .env switches the automatic wish off (HR's button and the script still work).
#
# "Already wished" is read from whatsapp_log, so the morning job, HR's button and the script all see
# the same mark. Trial sends (scripts/send_birthday_wishes.py --date) have their own event and never
# count as the real wish.

def birthday_people(day):
    """Employees (not Inactive) whose birthday falls on this day."""
    days = [(day.month, day.day)]
    if days == [(2, 28)] and not isleap(day.year):
        days.append((2, 29))                      # born on 29 Feb: wished on 28 Feb in other years
    dob = Employee.date_of_birth
    return (_active_employees().filter(or_(*[and_(extract("month", dob) == m, extract("day", dob) == d) for m, d in days]))
            .order_by(Employee.full_name).all())


def birthday_wished(emp_ids, event="BIRTHDAY"):
    """{employee id: "sent" / "delivered" / "read"} of those wished in the last two days."""
    if not emp_ids:
        return {}
    rows = (WhatsappLog.query.filter(
        WhatsappLog.module_code == BIRTHDAY_MODULE, WhatsappLog.record_id.in_(list(emp_ids)),
        WhatsappLog.event == event, WhatsappLog.status != "failed",
        WhatsappLog.sent_at >= datetime.utcnow() - timedelta(days=2)).order_by(WhatsappLog.id).all())
    return {r.record_id: r.status for r in rows}


def wish_employee(emp_id, event="BIRTHDAY", again=False):
    """Send one wish now. "sent" | "already" | "failed" | "no number"."""
    emp = Employee.query.get(emp_id)
    phone = _phones([emp]).get(emp_id)
    if not phone:
        log.warning("Birthday wish not sent, no mobile number: %s", emp.emp_code)
        return "no number"
    name = " ".join(emp.full_name.split())
    lock = f"birthday_wish:{emp_id}"
    if not runtime_store.claim(lock, 120):        # the job and HR's button at the same moment
        return "already"
    try:
        if not again and birthday_wished([emp_id], event):
            return "already"
        db.session.rollback()   # don't hold a database connection during the call
        _do_send(phone, BIRTHDAY_TEMPLATE, {"employee_name": name}, None, "", False, BIRTHDAY_MODULE, emp_id, None, event)
        last = (WhatsappLog.query.filter_by(module_code=BIRTHDAY_MODULE, record_id=emp_id, event=event)
                .order_by(WhatsappLog.id.desc()).first())
        return "sent" if last and last.status != "failed" else "failed"
    finally:
        runtime_store.release(lock)


def send_birthday_wishes(today=None):
    """The scheduler's job, a few times every morning: a later run only sends what failed or was missed.
    Returns how many were tried."""
    if (os.getenv("HR_BIRTHDAY_WHATSAPP") or "true").strip().lower() in ("0", "false", "no"):
        return 0
    ids = [e.id for e in birthday_people(today or today_ist())]
    return sum(wish_employee(i) in ("sent", "failed") for i in ids)


def wish_birthday_now(emp_id):
    """HR's button on the dashboard."""
    if not in_hr():
        return res("Only an HR login can do this", {}, 403)
    if emp_id not in {e.id for e in birthday_people(today_ist())}:
        return res("It is not this employee's birthday today.", {}, 400)
    result = wish_employee(emp_id)
    status = birthday_wished([emp_id]).get(emp_id)
    data = {"wished": 1 if status else 0, "wish_status": status}
    if result == "no number":
        return res("No mobile number for this employee.", data, 400)
    if result == "failed":
        return res("WhatsApp did not accept the message. Try again later.", data, 502)
    return res("Birthday wish was already sent" if result == "already" else "Birthday wish sent", data)


# ─── website News page (called by the careers API) ───────────────

def website_news():
    rows = (HrNotice.query.filter(HrNotice.status == "Published", HrNotice.on_website.is_(True))
            .order_by(HrNotice.published_at.desc(), HrNotice.id.desc()).limit(200).all())
    out = []
    for n in rows:
        html = to_html(n.body)
        picture = re.search(r'<img src="([^"]+)"', html or "")
        out.append({"id": n.id, "slug": website_slug(n), "title": n.title, "category": n.kind,
                    "excerpt": _excerpt(n, 200), "content": html, "image": picture.group(1) if picture else None,
                    "published_at": created_ts_db(n.published_at)})
    return res("ok", out)
