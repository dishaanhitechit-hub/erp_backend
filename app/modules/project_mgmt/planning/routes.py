"""Planning API — mounted at /project-mgmt/planning (see PLANNING_PLAN.md).

Writes are checked by app/middleware/project_guard.py (page EDIT in the project);
approve / reject / reback by the project's approval path.
"""
from flask import Blueprint, request
from flask_jwt_extended import jwt_required, get_jwt_identity

from . import l1, monthly, progress, promise

planning_bp = Blueprint("planning", __name__)


def _body():
    return request.get_json(silent=True) or {}


def _comments():
    return _body().get("comments")


def _u():
    return get_jwt_identity()


# ── L1 Schedule ──────────────────────────────────────────────────────────────
@planning_bp.get("/l1/sale-orders")
@jwt_required()
def l1_sale_orders():
    return l1.sale_orders(request.args)


@planning_bp.get("/l1/so-items/<int:so_id>")
@jwt_required()
def l1_so_items(so_id):
    return l1.sale_order_items(so_id)


@planning_bp.get("/l1/list")
@jwt_required()
def l1_list():
    return l1.list_l1(request.args)


@planning_bp.get("/l1/current")
@jwt_required()
def l1_current():
    return l1.current_l1(request.args)


@planning_bp.post("/l1/create")
@jwt_required()
def l1_create():
    return l1.create_l1(_body(), _u())


@planning_bp.get("/l1/<int:l1_id>")
@jwt_required()
def l1_get(l1_id):
    return l1.get_l1(l1_id)


@planning_bp.get("/l1/uuid/<l1_uuid>")
@jwt_required()
def l1_get_uuid(l1_uuid):
    return l1.get_l1_by_uuid(l1_uuid)


@planning_bp.put("/l1/edit/<int:l1_id>")
@jwt_required()
def l1_edit(l1_id):
    return l1.edit_l1(l1_id, _body(), _u())


@planning_bp.delete("/l1/delete/<int:l1_id>")
@jwt_required()
def l1_delete(l1_id):
    return l1.delete_l1(l1_id, _u())


@planning_bp.post("/l1/revise/<int:l1_id>")
@jwt_required()
def l1_revise(l1_id):
    return l1.revise_l1(l1_id, _u())


@planning_bp.post("/l1/submit/<int:l1_id>")
@jwt_required()
def l1_submit(l1_id):
    return l1.submit_l1(l1_id, _u())


@planning_bp.post("/l1/approve/<int:l1_id>")
@jwt_required()
def l1_approve(l1_id):
    return l1.approve_l1(l1_id, _u(), _comments())


@planning_bp.post("/l1/reback/<int:l1_id>")
@jwt_required()
def l1_reback(l1_id):
    return l1.reback_l1(l1_id, _u(), _comments())


@planning_bp.post("/l1/reject/<int:l1_id>")
@jwt_required()
def l1_reject(l1_id):
    return l1.reject_l1(l1_id, _u(), _comments())


@planning_bp.get("/l1/history/<int:l1_id>")
@jwt_required()
def l1_history(l1_id):
    return l1.history_l1(l1_id)


@planning_bp.get("/l1/my-approval-status/<int:l1_id>")
@jwt_required()
def l1_my_status(l1_id):
    return l1.my_status_l1(l1_id, _u())


# ── Monthly plan ─────────────────────────────────────────────────────────────
@planning_bp.get("/monthly/prefill")
@jwt_required()
def monthly_prefill():
    return monthly.prefill(request.args)


@planning_bp.get("/monthly/list")
@jwt_required()
def monthly_list():
    return monthly.list_monthly(request.args)


@planning_bp.post("/monthly/create")
@jwt_required()
def monthly_create():
    return monthly.create_monthly(_body(), _u())


@planning_bp.get("/monthly/<int:mid>")
@jwt_required()
def monthly_get(mid):
    return monthly.get_monthly(mid)


@planning_bp.put("/monthly/edit/<int:mid>")
@jwt_required()
def monthly_edit(mid):
    return monthly.edit_monthly(mid, _body(), _u())


@planning_bp.delete("/monthly/delete/<int:mid>")
@jwt_required()
def monthly_delete(mid):
    return monthly.delete_monthly(mid, _u())


@planning_bp.post("/monthly/revise/<int:mid>")
@jwt_required()
def monthly_revise(mid):
    return monthly.revise_monthly(mid, _u())


@planning_bp.post("/monthly/submit/<int:mid>")
@jwt_required()
def monthly_submit(mid):
    return monthly.submit_monthly(mid, _u())


@planning_bp.post("/monthly/approve/<int:mid>")
@jwt_required()
def monthly_approve(mid):
    return monthly.approve_monthly(mid, _u(), _comments())


@planning_bp.post("/monthly/reback/<int:mid>")
@jwt_required()
def monthly_reback(mid):
    return monthly.reback_monthly(mid, _u(), _comments())


@planning_bp.post("/monthly/reject/<int:mid>")
@jwt_required()
def monthly_reject(mid):
    return monthly.reject_monthly(mid, _u(), _comments())


@planning_bp.get("/monthly/history/<int:mid>")
@jwt_required()
def monthly_history(mid):
    return monthly.history_monthly(mid)


@planning_bp.get("/monthly/my-approval-status/<int:mid>")
@jwt_required()
def monthly_my_status(mid):
    return monthly.my_status_monthly(mid, _u())


# ── Micro plan (weeks of an approved monthly plan) ───────────────────────────
@planning_bp.get("/micro/by-month")
@jwt_required()
def micro_by_month():
    return progress.get_micro_for_month(request.args)


@planning_bp.get("/micro/<int:mid>")
@jwt_required()
def micro_get(mid):
    return progress.get_micro(mid)


@planning_bp.put("/micro/<int:mid>")
@jwt_required()
def micro_save(mid):
    return progress.save_micro(mid, _body(), _u())


# ── Job Achievement (daily qty) ──────────────────────────────────────────────
@planning_bp.get("/achievement/day-sheet")
@jwt_required()
def ach_day_sheet():
    return progress.day_sheet(request.args)


@planning_bp.get("/achievement/summary")
@jwt_required()
def ach_summary():
    return progress.summary(request.args)


@planning_bp.get("/achievement/entries")
@jwt_required()
def ach_entries():
    return progress.list_entries(request.args)


@planning_bp.post("/achievement/entries")
@jwt_required()
def ach_add():
    return progress.add_entries(_body(), _u())


@planning_bp.put("/achievement/entries/<int:eid>")
@jwt_required()
def ach_edit(eid):
    return progress.edit_entry(eid, _body(), _u())


@planning_bp.delete("/achievement/entries/<int:eid>")
@jwt_required()
def ach_delete(eid):
    return progress.delete_entry(eid, _u())


# ── Promise Schedule ─────────────────────────────────────────────────────────
@planning_bp.get("/promise/list")
@jwt_required()
def promise_list():
    return promise.list_promises(request.args)


@planning_bp.post("/promise/create")
@jwt_required()
def promise_create():
    return promise.create_promise(_body(), _u())


@planning_bp.get("/promise/<int:mid>")
@jwt_required()
def promise_get(mid):
    return promise.get_promise(mid)


@planning_bp.put("/promise/edit/<int:mid>")
@jwt_required()
def promise_edit(mid):
    return promise.edit_promise(mid, _body(), _u())


@planning_bp.post("/promise/revise-date/<int:mid>")
@jwt_required()
def promise_revise(mid):
    return promise.revise_date(mid, _body(), _u())


@planning_bp.post("/promise/achieve/<int:mid>")
@jwt_required()
def promise_achieve(mid):
    return promise.achieve(mid, _body(), _u())


@planning_bp.delete("/promise/delete/<int:mid>")
@jwt_required()
def promise_delete(mid):
    return promise.delete_promise(mid, _u())
