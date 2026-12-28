"""Attendance phones: one phone per employee, one employee per phone, and the optional selfie.

The Edox Flow app sends the phone's own id (Android ID: it stays the same when the app is deleted and
installed again). The first check-in ties the phone to the employee; another phone needs HR's yes.
Only a hash of the id is kept.
"""
import base64
import binascii
import hashlib
import logging
import os
import re
import uuid
from datetime import datetime

from flask_jwt_extended import get_jwt
from sqlalchemy.exc import IntegrityError

from app.cloudinary_uploader import https_url, thumb_name
from app.extensions import db
from app.models.employee import Employee
from app.models.hr_time import SELFIE_RULES, HrAttendanceDevice
from app.modules.hr.access import OWN, is_own
from app.modules.project_mgmt.site_report import photos
from app.response import res

from .common import employee_of_user, get_settings, is_hr, notify, page_editors, save_settings, uid, user_of_employee

log = logging.getLogger(__name__)

PAGE = "hr_attendance"
LINK = "/hr-management/admin/attendance?tab=phones"
MAX_SELFIE = 4 * 1024 * 1024
_DEVICE_ID = re.compile(r"^[A-Za-z0-9:_-]{8,100}$")

USE_APP = "Attendance is marked only from the Edox Flow app on your phone. Install or update it from Google Play."
OTHER = "This phone is registered to another employee, so you cannot mark attendance from it. Use your own phone."


def _deny():
    return res("Only HR (Attendance edit permission) can do this", [], 403)


def _refuse(message, problem, code=403):
    """device_problem tells the app what to offer: app / other / changed."""
    return res(message, {"device_problem": problem}, code)


def _phone(data):
    """(hash, model) sent by the app, or (None, None)."""
    raw = str(data.get("device_id") or "").strip()
    if not _DEVICE_ID.match(raw):
        return None, None
    return hashlib.sha256(raw.encode()).hexdigest(), (str(data.get("device_model") or "").strip()[:120] or None)


def active_phone(emp_id):
    return HrAttendanceDevice.query.filter_by(employee_id=emp_id, status="Active").first()


def _holder(phone_hash):
    """The Active row of this phone. A phone of somebody who has left is free again."""
    row = HrAttendanceDevice.query.filter_by(device_hash=phone_hash, status="Active").first()
    if row and row.employee.employee_status == "Inactive":
        row.status, row.remarks = "Removed", "Employee is inactive"
        db.session.flush()
        return None
    return row


def inside_other_account():
    """A Master ID inside somebody's account must not tie its own phone to that person."""
    return bool((get_jwt() or {}).get("msid"))


def check_phone(emp, data):
    """(row, None) when this phone may mark for emp, else (None, refusal). A first phone gives a new
    unsaved row: the caller adds it only when the attendance itself is accepted."""
    if inside_other_account():
        return None, res("Attendance cannot be marked inside someone else's account", [], 403)
    phone, model = _phone(data)
    if not phone:
        return None, _refuse(USE_APP, "app")
    holder = _holder(phone)
    if holder and holder.employee_id != emp.id:
        return None, _refuse(OTHER, "other")
    if holder:
        holder.model = model or holder.model
        return holder, None
    mine = active_phone(emp.id)
    if mine:
        waiting = HrAttendanceDevice.query.filter_by(employee_id=emp.id, status="Pending").first()
        return None, _refuse(
            f"Your attendance is locked to another phone ({mine.model or 'registered earlier'}). "
            + ("Your request to change it is waiting for HR." if waiting and waiting.device_hash == phone
               else "Ask HR to change it to this one."),
            "waiting" if waiting and waiting.device_hash == phone else "changed")
    return HrAttendanceDevice(employee_id=emp.id, device_hash=phone, model=model, status="Active"), None


def my_phone(emp_id):
    """For the person's own attendance page."""
    now = active_phone(emp_id)
    last = (HrAttendanceDevice.query.filter(HrAttendanceDevice.employee_id == emp_id,
                                            HrAttendanceDevice.status.in_(("Pending", "Rejected")))
            .order_by(HrAttendanceDevice.id.desc()).first())
    if last and last.status == "Rejected" and now and now.id > last.id:
        last = None                          # an old "no", the phone was changed since
    pick = lambda r: {"model": r.model, "status": r.status, "remarks": r.remarks} if r else None
    return {"phone": pick(now), "phone_request": pick(last)}


# ─── asking for another phone ────────────────────────────────────

def request_change(data):
    me = employee_of_user(uid())
    if not me:
        return res("Your login is not linked to an employee record. Ask HR to link it.", [], 400)
    if inside_other_account():
        return res("A phone cannot be registered inside someone else's account", [], 403)
    phone, model = _phone(data)
    reason = (data.get("reason") or "").strip()
    if not phone:
        return _refuse(USE_APP, "app")
    if not reason:
        return res("Write why you need to change the phone", [], 400)
    holder = _holder(phone)
    if holder:
        if holder.employee_id == me.id:
            return res("This is already your registered phone", [], 409)
        return _refuse(OTHER, "other")
    if not active_phone(me.id):
        db.session.commit()
        return res("You have no registered phone. Check in, and this phone is registered.", [], 409)
    row = HrAttendanceDevice.query.filter_by(employee_id=me.id, status="Pending").first()
    if not row:
        row = HrAttendanceDevice(employee_id=me.id, status="Pending")
        db.session.add(row)
    row.device_hash, row.model, row.reason = phone, model, reason[:500]
    try:
        db.session.commit()
    except IntegrityError:                   # pressed twice
        db.session.rollback()
        return res("Your request is already with HR", [], 409)
    notify([u for u in page_editors(PAGE) if u != uid()], kind="hr_attendance_phone",
           title=f"Phone change: {me.full_name}",
           body=f"Asks to mark attendance from {row.model or 'a new phone'}. Reason: {row.reason}", link_path=LINK,
           email_rows=[("Employee", f"{me.full_name} ({me.emp_code})"), ("New phone", row.model), ("Reason", row.reason)])
    return res("Request sent to HR", row.to_dict(), 201)


# ─── HR ──────────────────────────────────────────────────────────

def list_phones():
    if not is_hr(PAGE):
        return _deny()
    q = HrAttendanceDevice.query.join(Employee)
    att = get_settings()["attendance"]
    pending = q.filter(HrAttendanceDevice.status == "Pending").order_by(HrAttendanceDevice.id).all()
    active = q.filter(HrAttendanceDevice.status == "Active").order_by(Employee.full_name).all()
    now = {r.employee_id: r.model for r in active}
    return res("ok", {
        "rules": {"device_lock": bool(att["device_lock"]), "selfie": att["selfie"]},
        "pending": [{**r.to_dict(), "current_model": now.get(r.employee_id)} for r in pending],
        "active": [r.to_dict() for r in active],
    })


def _tell(row, text):
    u = user_of_employee(row.employee)
    if u:
        notify([u.id], kind="hr_attendance_phone", title="Attendance phone", body=text,
               link_path="/hr-management/admin/attendance")


def decide(row_id, data):
    if not is_hr(PAGE):
        return _deny()
    row = HrAttendanceDevice.query.filter_by(id=row_id).with_for_update().first()
    if not row:
        return res("Request not found", [], 404)
    if is_own(row.employee_id):
        return res(OWN, [], 403)
    if row.status != "Pending":
        return res(f"Already {row.status.lower()}", [], 409)
    action, remarks = data.get("action"), (data.get("remarks") or "").strip() or None
    if action not in ("approve", "reject"):
        return res("Action must be approve or reject", [], 400)
    if action == "reject":
        if not remarks:
            return res("Give a reason for rejecting", [], 400)
        row.status = "Rejected"
    else:
        holder = _holder(row.device_hash)
        if holder and holder.employee_id != row.employee_id:
            return res(f"This phone is now registered to {holder.employee.full_name}. Remove it there first.", [], 409)
        old = active_phone(row.employee_id)
        if old:
            old.status, old.remarks = "Removed", "Phone changed"
            old.decided_by, old.decided_at = uid(), datetime.now()
            db.session.flush()               # the old one goes first: only one Active row is allowed
        row.status = "Active"
    row.remarks, row.decided_by, row.decided_at = remarks, uid(), datetime.now()
    try:
        db.session.commit()
    except IntegrityError:
        db.session.rollback()
        return res("This phone was registered to someone else just now. Refresh and check.", [], 409)
    _tell(row, f"{row.model or 'Your new phone'} is approved. Mark attendance from it now." if row.status == "Active"
          else f"Your phone change was not approved: {remarks}")
    return res("Phone changed" if row.status == "Active" else "Request rejected", row.to_dict())


def remove(row_id, data):
    """HR frees a phone (lost, sold, given back). The employee's next check-in registers the next one."""
    if not is_hr(PAGE):
        return _deny()
    row = HrAttendanceDevice.query.filter_by(id=row_id, status="Active").with_for_update().first()
    if not row:
        return res("Phone not found", [], 404)
    if is_own(row.employee_id):
        return res(OWN, [], 403)
    row.status, row.remarks = "Removed", (data.get("remarks") or "").strip() or None
    row.decided_by, row.decided_at = uid(), datetime.now()
    # a waiting request is not needed any more: the next check-in registers the phone
    for p in HrAttendanceDevice.query.filter_by(employee_id=row.employee_id, status="Pending"):
        p.status, p.decided_by, p.decided_at = "Removed", uid(), datetime.now()
    db.session.commit()
    return res("Phone removed. The next phone this employee checks in from will be registered.", row.to_dict())


def save_rules(data):
    if not is_hr(PAGE):
        return _deny()
    new = {}
    if "device_lock" in data:
        new["device_lock"] = data["device_lock"] is True
    if "selfie" in data:
        if data["selfie"] not in SELFIE_RULES:
            return res(f"Selfie must be one of {', '.join(SELFIE_RULES)}", [], 400)
        new["selfie"] = data["selfie"]
    att = save_settings({"attendance": new})["attendance"]
    db.session.commit()
    return res("Saved", {"device_lock": bool(att["device_lock"]), "selfie": att["selfie"]})


# ─── selfie ──────────────────────────────────────────────────────

def save_selfie(value, rule):
    """(url, problem) from the base64 photo in the request. When the selfie is optional a photo that
    cannot be read or stored never stops the attendance."""
    if rule == "off" or (rule == "optional" and not value):
        return None, None
    if not value:
        return None, "A selfie is required to mark attendance"
    try:
        if not isinstance(value, str) or len(value) > MAX_SELFIE * 4 // 3 + 4:
            raise photos.PhotoError("The selfie is too large")
        photo = photos.prepare(base64.b64decode(value, validate=True))
        base, url = os.getenv("MEDIA_BASE_PATH"), os.getenv("MEDIA_BASE_URL")
        if not base or not url:
            raise photos.PhotoError("MEDIA_BASE_PATH or MEDIA_BASE_URL not set on the server")
        # a random name: the address cannot be guessed from the person or the date
        rel = f"attendance_selfies/{datetime.now():%Y-%m}"
        name = f"{uuid.uuid4().hex}.jpg"
        os.makedirs(os.path.join(base, rel), exist_ok=True)
        path = os.path.join(base, rel, name)
        for to, data in ((path, photo["jpeg"]), (thumb_name(path), photo["thumb"])):
            with open(to, "wb") as f:
                f.write(data)
        return f"{https_url(url)}/{rel}/{name}", None
    except (photos.PhotoError, binascii.Error, ValueError, OSError):
        log.warning("Attendance selfie was not saved", exc_info=True)
        return None, None if rule == "optional" else "The selfie could not be saved. Take it again."
