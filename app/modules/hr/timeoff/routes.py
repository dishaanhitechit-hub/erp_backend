"""Blueprints: /hr/leave, /hr/attendance, /hr/statutory.

Self-service routes (my dashboard, apply, mark attendance) need a login only: every
employee uses them. Management routes check the page permission inside the service,
because approvers (e.g. a reporting manager) may not hold the HR page permission."""
from flask import Blueprint, request
from flask_jwt_extended import jwt_required

from . import attendance_service as att
from . import device_service as dev
from . import leave_service as lv
from . import statutory_service as st

leave_bp = Blueprint("hr_leave", __name__)
attendance_bp = Blueprint("hr_attendance", __name__)
statutory_bp = Blueprint("hr_statutory", __name__)


def _body():
    return request.get_json(silent=True) or {}


# ─── leave ───────────────────────────────────────────────────────

@leave_bp.route("/me", methods=["GET"])
@jwt_required()
def leave_me():
    return lv.my_leave(request.args)


@leave_bp.route("/preview", methods=["GET"])
@jwt_required()
def leave_preview():
    return lv.preview(request.args)


@leave_bp.route("/requests", methods=["GET"])
@jwt_required()
def leave_requests():
    return lv.list_requests(request.args)


@leave_bp.route("/requests", methods=["POST"])
@jwt_required()
def leave_apply():
    return lv.apply_leave(_body())


@leave_bp.route("/requests/<int:rid>/decide", methods=["POST"])
@jwt_required()
def leave_decide(rid):
    return lv.decide(rid, _body())


@leave_bp.route("/requests/<int:rid>/cancel", methods=["POST"])
@jwt_required()
def leave_cancel(rid):
    return lv.cancel(rid, _body())


@leave_bp.route("/balances", methods=["GET"])
@jwt_required()
def leave_balances():
    return lv.all_balances(request.args)


@leave_bp.route("/ledger", methods=["GET"])
@jwt_required()
def leave_ledger():
    return lv.ledger(request.args)


@leave_bp.route("/adjust", methods=["POST"])
@jwt_required()
def leave_adjust():
    return lv.adjust(_body())


@leave_bp.route("/types", methods=["GET"])
@jwt_required()
def leave_types():
    return lv.list_types()


@leave_bp.route("/types", methods=["POST"])
@jwt_required()
def leave_type_add():
    return lv.save_type(_body())


@leave_bp.route("/types/<int:tid>", methods=["PUT"])
@jwt_required()
def leave_type_edit(tid):
    return lv.save_type(_body(), tid)


@leave_bp.route("/holidays", methods=["GET"])
@jwt_required()
def holidays():
    return lv.list_holidays(request.args)


@leave_bp.route("/holidays", methods=["POST"])
@jwt_required()
def holiday_add():
    return lv.save_holiday(_body())


@leave_bp.route("/holidays/<int:hid>", methods=["PUT"])
@jwt_required()
def holiday_edit(hid):
    return lv.save_holiday(_body(), hid)


@leave_bp.route("/holidays/<int:hid>", methods=["DELETE"])
@jwt_required()
def holiday_delete(hid):
    return lv.delete_holiday(hid)


@leave_bp.route("/settings", methods=["GET"])
@jwt_required()
def settings_get():
    return lv.get_time_settings()


@leave_bp.route("/settings", methods=["PUT"])
@jwt_required()
def settings_put():
    return lv.put_time_settings(_body())


@leave_bp.route("/users", methods=["GET"])
@jwt_required()
def users():
    return lv.user_options()


# ─── attendance ──────────────────────────────────────────────────

@attendance_bp.route("/me", methods=["GET"])
@jwt_required()
def att_me():
    return att.my_attendance(request.args)


@attendance_bp.route("/mark", methods=["POST"])
@jwt_required()
def att_mark():
    return att.mark(_body())


@attendance_bp.route("/register", methods=["GET"])
@jwt_required()
def att_register():
    return att.register(request.args)


@attendance_bp.route("/day", methods=["GET"])
@jwt_required()
def att_day():
    return att.day_view(request.args)


@attendance_bp.route("/record", methods=["PUT"])
@jwt_required()
def att_record():
    return att.save_record(_body())


@attendance_bp.route("/comp-offs", methods=["GET"])
@jwt_required()
def att_comp_offs():
    return att.comp_offs(request.args)


@attendance_bp.route("/comp-offs/<int:aid>/decide", methods=["POST"])
@jwt_required()
def att_comp_off_decide(aid):
    return att.decide_comp_off(aid, _body())


@attendance_bp.route("/sites", methods=["GET"])
@jwt_required()
def att_sites():
    return att.list_sites()


@attendance_bp.route("/sites", methods=["POST"])
@jwt_required()
def att_site_add():
    return att.save_site(_body())


@attendance_bp.route("/sites/find", methods=["POST"])
@jwt_required()
def att_site_find():
    return att.find_site_places(_body())


@attendance_bp.route("/sites/<int:sid>", methods=["PUT"])
@jwt_required()
def att_site_edit(sid):
    return att.save_site(_body(), sid)


@attendance_bp.route("/sites/<int:sid>", methods=["DELETE"])
@jwt_required()
def att_site_delete(sid):
    return att.delete_site(sid)


@attendance_bp.route("/sites/projects", methods=["GET"])
@jwt_required()
def att_site_projects():
    return att.site_projects()


@attendance_bp.route("/warnings", methods=["GET"])
@jwt_required()
def att_warnings():
    return att.warnings(request.args)


@attendance_bp.route("/warnings/<int:aid>/decide", methods=["POST"])
@jwt_required()
def att_warning_settle(aid):
    return att.settle_warning(aid, _body())


@attendance_bp.route("/setup", methods=["GET"])
@jwt_required()
def att_setup():
    return att.setup(request.args)


@attendance_bp.route("/setup/<int:emp_id>", methods=["PUT"])
@jwt_required()
def att_setup_save(emp_id):
    return att.save_setup(emp_id, _body())


@attendance_bp.route("/phones", methods=["GET"])
@jwt_required()
def att_phones():
    return dev.list_phones()


@attendance_bp.route("/phones/request", methods=["POST"])
@jwt_required()
def att_phone_request():
    return dev.request_change(_body())


@attendance_bp.route("/phones/<int:rid>/decide", methods=["POST"])
@jwt_required()
def att_phone_decide(rid):
    return dev.decide(rid, _body())


@attendance_bp.route("/phones/<int:rid>/remove", methods=["POST"])
@jwt_required()
def att_phone_remove(rid):
    return dev.remove(rid, _body())


@attendance_bp.route("/rules", methods=["PUT"])
@jwt_required()
def att_rules():
    return dev.save_rules(_body())


# ─── statutory ───────────────────────────────────────────────────

@statutory_bp.route("", methods=["GET"])
@jwt_required()
def stat_year():
    return st.year_view(request.args)


@statutory_bp.route("/month", methods=["GET"])
@jwt_required()
def stat_month():
    return st.month_view(request.args)


@statutory_bp.route("/filing", methods=["PUT"])
@jwt_required()
def stat_filing():
    return st.save_filing(_body())
