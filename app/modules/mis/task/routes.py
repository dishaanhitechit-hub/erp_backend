from flask import Blueprint, request
from flask_jwt_extended import jwt_required, get_jwt_identity

from . import calendar_view, daily, people, recurring, schedule, service as svc

mis_task_bp = Blueprint("mis_task", __name__)


def _body():
    return request.get_json(silent=True) or {}


@mis_task_bp.route("", methods=["GET"])
@jwt_required()
def api_list():
    # ?scope=mine|my_all|solo|team_task|org|org_to_me|org_by_me|self|assigned_by_me|team|all &status=a,b &priority= &ownerUserId= &projectCode=<code>|company
    # &fromDate= &toDate= &overdue=1 &search= &page= &perPage=
    return svc.list_tasks(request.args, get_jwt_identity())


@mis_task_bp.route("", methods=["POST"])
@jwt_required()
def api_create():
    return svc.create_task(_body(), get_jwt_identity())


@mis_task_bp.route("/stats", methods=["GET"])
@jwt_required()
def api_stats():
    return svc.task_stats(request.args, get_jwt_identity())


@mis_task_bp.route("/access", methods=["GET"])
@jwt_required()
def api_access():
    return svc.my_access(get_jwt_identity())


@mis_task_bp.route("/assignable-users", methods=["GET"])
@jwt_required()
def api_assignable_users():
    return svc.assignable_users(request.args, get_jwt_identity())


@mis_task_bp.route("/owners", methods=["GET"])
@jwt_required()
def api_owners():
    return svc.viewable_owners(request.args, get_jwt_identity())


@mis_task_bp.route("/reopen-requests", methods=["GET"])
@jwt_required()
def api_reopen_requests():
    # ?scope=decide (waiting for me as higher level) | mine (I asked)
    return svc.list_reopen_requests(request.args, get_jwt_identity())


@mis_task_bp.route("/reopen-requests/<int:request_id>/decide", methods=["POST"])
@jwt_required()
def api_reopen_decide(request_id):
    return svc.decide_reopen(request_id, _body(), get_jwt_identity())     # { approve: bool, note? }


@mis_task_bp.route("/uuid/<string:task_uuid>", methods=["GET"])
@jwt_required()
def api_get_by_uuid(task_uuid):
    return svc.get_task_by_uuid(task_uuid, get_jwt_identity())


@mis_task_bp.route("/<int:task_id>", methods=["GET"])
@jwt_required()
def api_get(task_id):
    return svc.get_task(task_id, get_jwt_identity())


@mis_task_bp.route("/<int:task_id>", methods=["PUT"])
@jwt_required()
def api_update(task_id):
    return svc.update_task(task_id, _body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/status", methods=["PATCH"])
@jwt_required()
def api_status(task_id):
    return svc.change_status(task_id, _body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/comments", methods=["POST"])
@jwt_required()
def api_comment(task_id):
    return svc.add_comment(task_id, _body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>", methods=["DELETE"])
@jwt_required()
def api_delete(task_id):
    return svc.delete_task(task_id, get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/start", methods=["POST"])
@jwt_required()
def api_start(task_id):
    return svc.start_task(task_id, get_jwt_identity(), _body())            # { overtime? } after hours


@mis_task_bp.route("/<int:task_id>/overtime", methods=["POST"])
@jwt_required()
def api_overtime(task_id):
    return svc.continue_overtime(task_id, get_jwt_identity())


@mis_task_bp.route("/work-hours", methods=["GET"])
@jwt_required()
def api_work_hours():
    return svc.get_work_hours(get_jwt_identity())


@mis_task_bp.route("/work-hours", methods=["PUT"])
@jwt_required()
def api_work_hours_save():
    # mis_task_dashboard.EDIT or super admin
    return svc.save_work_hours(_body(), get_jwt_identity())


# ── Daily Task Report ──
@mis_task_bp.route("/daily-report", methods=["GET"])
@jwt_required()
def api_daily_report():
    # ?date=YYYY-MM-DD (today) &userId=<id>|all (me) &open=1 (also my other open tasks, today only)
    return daily.report(request.args, get_jwt_identity())


@mis_task_bp.route("/daily-report", methods=["POST"])
@jwt_required()
def api_daily_add():
    # a new task of my own + its first day record, in one go
    return daily.add_row(_body(), get_jwt_identity())


@mis_task_bp.route("/daily-report/meta", methods=["GET"])
@jwt_required()
def api_daily_meta():
    return daily.meta(get_jwt_identity())


@mis_task_bp.route("/task-types", methods=["PUT"])
@jwt_required()
def api_task_types_save():
    # { types: [{code, name}] } — mis_task_dashboard.EDIT or super admin
    return daily.save_task_types(_body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/day-log", methods=["PUT"])
@jwt_required()
def api_day_log(task_id):
    # { date, startTime?, endTime?, progress? } — own work only
    return daily.save_row(task_id, _body(), get_jwt_identity())


@mis_task_bp.route("/dashboard", methods=["GET"])
@jwt_required()
def api_dashboard():
    # ?month=YYYY-MM &projectCode=   (mis_task_dashboard.VIEW)
    return svc.dashboard(request.args, get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/reopen-request", methods=["POST"])
@jwt_required()
def api_reopen_request(task_id):
    return svc.request_reopen(task_id, _body(), get_jwt_identity())       # { reason }


@mis_task_bp.route("/<int:task_id>/reopen", methods=["POST"])
@jwt_required()
def api_reopen(task_id):
    return svc.reopen_direct(task_id, _body(), get_jwt_identity())        # { note? } higher level only


# ── dashboards ──
@mis_task_bp.route("/my-dashboard", methods=["GET"])
@jwt_required()
def api_person_dashboard():
    # ?userId=<me or someone below me> &projectCode=<code>|company
    return people.person_dashboard(request.args, get_jwt_identity())


@mis_task_bp.route("/my-days", methods=["GET"])
@jwt_required()
def api_person_days():
    # ?from= &to= (at most 62 days) &userId=<me or someone below me> &projectCode=<code>|company
    return people.person_days(request.args, get_jwt_identity())


@mis_task_bp.route("/people", methods=["GET"])
@jwt_required()
def api_people():
    # ?projectCode= &days=30 — superiors: pending / delayed / completed per person, project and team
    return people.people_overview(request.args, get_jwt_identity())


@mis_task_bp.route("/alerts", methods=["GET"])
@jwt_required()
def api_alerts():
    return people.alerts(get_jwt_identity())


@mis_task_bp.route("/alerts/read", methods=["POST"])
@jwt_required()
def api_alerts_read():
    return people.read_alerts(_body(), get_jwt_identity())                # { ids }


# ── calendar ──
@mis_task_bp.route("/calendar", methods=["GET"])
@jwt_required()
def api_calendar():
    # ?from= &to= (at most 62 days) &userId=<me or someone below me> &projectCode=<code>|company
    return calendar_view.show(request.args, get_jwt_identity())


@mis_task_bp.route("/calendar/entries", methods=["POST"])
@jwt_required()
def api_calendar_create():
    # { kind, title, details?, place?, startDate, endDate?, startTime?, endTime?, repeat?, audience, projectCode?, guests? }
    return calendar_view.create_entry(_body(), get_jwt_identity())


@mis_task_bp.route("/calendar/entries/<int:entry_id>", methods=["GET"])
@jwt_required()
def api_calendar_get(entry_id):
    return calendar_view.get_entry(entry_id, get_jwt_identity())


@mis_task_bp.route("/calendar/entries/<int:entry_id>", methods=["PUT"])
@jwt_required()
def api_calendar_update(entry_id):
    return calendar_view.update_entry(entry_id, _body(), get_jwt_identity())


@mis_task_bp.route("/calendar/entries/<int:entry_id>", methods=["DELETE"])
@jwt_required()
def api_calendar_cancel(entry_id):
    # ?date=YYYY-MM-DD — only that date of a repeating entry
    return calendar_view.cancel_entry(entry_id, request.args, get_jwt_identity())


# ── repeating solo tasks ──
@mis_task_bp.route("/series", methods=["GET"])
@jwt_required()
def api_series():
    return recurring.list_series(get_jwt_identity())


@mis_task_bp.route("/series", methods=["POST"])
@jwt_required()
def api_series_create():
    # task fields + { startDate, startTime?, dueTime?, dueAfterDays?, repeat: { type, every?, unit?, weekdays?, dates?,
    #   skipDaysOff?, endDate?, count? } }
    return recurring.create_series(_body(), get_jwt_identity())


@mis_task_bp.route("/series/preview", methods=["POST"])
@jwt_required()
def api_series_preview():
    return recurring.preview(_body(), get_jwt_identity())                 # { startDate, repeat }


@mis_task_bp.route("/series/<int:series_id>", methods=["PUT"])
@jwt_required()
def api_series_update(series_id):
    return recurring.update_series(series_id, _body(), get_jwt_identity())   # the whole form, or { isActive }


# ── organisation tasks: accept, conflicts, rescheduling ──
@mis_task_bp.route("/schedule-check", methods=["POST"])
@jwt_required()
def api_schedule_check_new():
    return schedule.api_check_new(_body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/schedule-check", methods=["GET"])
@jwt_required()
def api_schedule_check(task_id):
    return schedule.api_check_task(task_id, get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/accept", methods=["POST"])
@jwt_required()
def api_accept(task_id):
    return schedule.accept(task_id, get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/reschedule-request", methods=["POST"])
@jwt_required()
def api_reschedule_request(task_id):
    # { startDate, startTime, dueDate, dueTime, reason }
    return schedule.request_reschedule(task_id, _body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/auto-reschedule", methods=["POST"])
@jwt_required()
def api_auto_reschedule(task_id):
    return schedule.auto_reschedule(task_id, get_jwt_identity())


@mis_task_bp.route("/reschedule-requests", methods=["GET"])
@jwt_required()
def api_reschedule_requests():
    # ?scope=decide | mine
    return schedule.list_requests(request.args, get_jwt_identity())


@mis_task_bp.route("/reschedule-requests/<int:request_id>/decide", methods=["POST"])
@jwt_required()
def api_reschedule_decide(request_id):
    return schedule.decide(request_id, _body(), get_jwt_identity())       # { approve: bool, note? }


# ── team tasks: members and their parts ──
@mis_task_bp.route("/<int:task_id>/members", methods=["POST"])
@jwt_required()
def api_team_add(task_id):
    return svc.add_team_members(task_id, _body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/members/<int:member_id>", methods=["PUT"])
@jwt_required()
def api_team_edit_part(task_id, member_id):
    return svc.edit_team_part(task_id, member_id, _body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/members/<int:member_id>", methods=["DELETE"])
@jwt_required()
def api_team_remove(task_id, member_id):
    return svc.remove_team_member(task_id, member_id, get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/members/<int:member_id>/start", methods=["POST"])
@jwt_required()
def api_team_start(task_id, member_id):
    return svc.start_team_part(task_id, member_id, get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/members/<int:member_id>/done", methods=["POST"])
@jwt_required()
def api_team_done(task_id, member_id):
    return svc.finish_team_part(task_id, member_id, _body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/assign-next", methods=["POST"])
@jwt_required()
def api_assign_next(task_id):
    # { userId, part?, finish?, note? } — by the person who has the work now
    return svc.assign_next(task_id, _body(), get_jwt_identity())


@mis_task_bp.route("/<int:task_id>/members/<int:member_id>/send-back", methods=["POST"])
@jwt_required()
def api_team_send_back(task_id, member_id):
    return svc.send_back_team_part(task_id, member_id, _body(), get_jwt_identity())

