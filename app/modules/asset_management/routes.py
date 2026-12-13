"""Asset Management API — mounted at /asset-management (see ASSET_MANAGEMENT_PLAN.md §6).

Writes are checked by app/middleware/project_guard.py (page EDIT in the
project); approve / reject / reback by the project's approval path.
"""
from flask import Blueprint, g, request

from app.extensions import db
from app.middleware.auth_middleware import login_required
from app.models.assetMgmt import AssetBatch
from app.response import res

from . import opening, queries
from .common import AssetError, uid, wrap
from .registration import tag_units

asset_bp = Blueprint("asset_management", __name__)


def _body():
    return request.get_json(silent=True) or {}


def _u():
    return uid(g.current_user.get("id"))


def _comments():
    return _body().get("comments")


# ── register (read) ──────────────────────────────────────────────────────────
@asset_bp.get("/register")
@login_required
@wrap
def register():
    return queries.register(request.args)


@asset_bp.get("/batches")
@login_required
@wrap
def batch_list():
    return queries.batches(request.args)


@asset_bp.get("/batches/<int:batch_id>")
@login_required
@wrap
def batch_get(batch_id):
    return queries.batch_detail(batch_id)


@asset_bp.get("/units")
@login_required
@wrap
def unit_list():
    return queries.units(request.args)


@asset_bp.get("/units/<int:unit_id>")
@login_required
@wrap
def unit_get(unit_id):
    return queries.unit_detail(unit_id)


@asset_bp.get("/ledger")
@login_required
@wrap
def ledger():
    return queries.ledger(request.args)


# ── tag units (page am_tag_units) ─────────────────────────────────────────────
@asset_bp.post("/batches/<int:batch_id>/tag-units")
@login_required
@wrap
def batch_tag(batch_id):
    batch = AssetBatch.query.get(batch_id)
    if not batch:
        raise AssetError("Batch not found", 404)
    units = tag_units(batch, _body().get("units"), _u())
    db.session.commit()
    return res(f"{len(units)} unit(s) tagged",
               [{"id": u.id, "unitTag": u.unit_tag, "serialNo": u.serial_no} for u in units], 200)


# ── opening registration (page am_opening_registration) ───────────────────────
@asset_bp.get("/opening/list")
@login_required
@wrap
def opening_list():
    return opening.list_(request.args)


@asset_bp.post("/opening/create")
@login_required
@wrap
def opening_create():
    return opening.create(_body(), _u())


@asset_bp.get("/opening/<int:reg_id>")
@login_required
@wrap
def opening_get(reg_id):
    return opening.get(reg_id)


@asset_bp.get("/opening/uuid/<reg_uuid>")
@login_required
@wrap
def opening_get_uuid(reg_uuid):
    return opening.get_by_uuid(reg_uuid)


@asset_bp.put("/opening/edit/<int:reg_id>")
@login_required
@wrap
def opening_edit(reg_id):
    return opening.edit(reg_id, _body(), _u())


@asset_bp.delete("/opening/delete/<int:reg_id>")
@login_required
@wrap
def opening_delete(reg_id):
    return opening.delete(reg_id, _u())


@asset_bp.post("/opening/submit/<int:reg_id>")
@login_required
@wrap
def opening_submit(reg_id):
    return opening.submit(reg_id, _u())


@asset_bp.post("/opening/approve/<int:reg_id>")
@login_required
@wrap
def opening_approve(reg_id):
    return opening.approve(reg_id, _u(), _comments())


@asset_bp.post("/opening/reback/<int:reg_id>")
@login_required
@wrap
def opening_reback(reg_id):
    return opening.reback(reg_id, _u(), _comments())


@asset_bp.post("/opening/reject/<int:reg_id>")
@login_required
@wrap
def opening_reject(reg_id):
    return opening.reject(reg_id, _u(), _comments())


@asset_bp.get("/opening/history/<int:reg_id>")
@login_required
@wrap
def opening_history(reg_id):
    return opening.history(reg_id)


@asset_bp.get("/opening/my-approval-status/<int:reg_id>")
@login_required
@wrap
def opening_my_status(reg_id):
    return opening.my_status(reg_id, _u())
