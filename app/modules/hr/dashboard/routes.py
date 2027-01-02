from flask import Blueprint, request
from flask_jwt_extended import jwt_required

from . import calendar
from .service import dashboard, my_payslip

hr_dashboard_bp = Blueprint("hr_dashboard", __name__)


@hr_dashboard_bp.route("", methods=["GET"])
@jwt_required()
def api_dashboard():
    # every logged-in user: HR view with HR permission, otherwise own details only
    return dashboard(request.args)


@hr_dashboard_bp.route("/calendar", methods=["GET"])
@jwt_required()
def api_calendar():
    return calendar.month(request.args)


@hr_dashboard_bp.route("/calendar/day", methods=["GET"])
@jwt_required()
def api_calendar_day():
    return calendar.day(request.args)


@hr_dashboard_bp.route("/my-payslip/<int:entry_id>", methods=["GET"])
@jwt_required()
def api_my_payslip(entry_id):
    return my_payslip(entry_id)


@hr_dashboard_bp.route("/birthdays/<int:emp_id>/wish", methods=["POST"])
@jwt_required()
def api_birthday_wish(emp_id):
    from app.modules.hr.notices.service import wish_birthday_now   # HR login only, checked there
    return wish_birthday_now(emp_id)
