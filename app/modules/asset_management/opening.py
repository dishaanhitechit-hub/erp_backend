"""Opening Registration — assets a project already owns (bought before the ERP,
found during a stock count, …). Approved on the project's
am_opening_registration approval path; final approval registers one batch per
line (source OPENING). An Asset Code can be created inline (admins only, same
transaction as the registration).
"""
import uuid
from datetime import date, datetime

from app.extensions import db
from app.utils.pagination import paginate_query
from app.models.asset import Asset
from app.models.assetMgmt import AssetBatch, AssetOpeningLine, AssetOpeningRegistration
from app.models.project import Project
from app.models.user import User
from app.response import res
from app.modules.work_flow import (
    create_history, get_approval_steps, get_first_approver, get_gap_level, get_history,
    get_my_approval_status, get_next_approver, is_current_approver,
)
from app.utils.batch_reads import read_ahead

from .common import (
    AssetError, LOCK_OPENING_NO, f, iso, next_no, parse_date, parse_money, parse_qty, ts, whole,
)
from .registration import is_individual, register_receipt, source_blockers, undo_source

MODULE = "am_opening_registration"
EDITABLE = ("Draft", "Reback")


def _username(user_id):
    if not user_id:
        return None
    u = User.query.get(user_id)
    return u.username if u else None


def _is_admin():
    from flask import g
    role = ((getattr(g, "current_user", None) or {}).get("role") or "").lower()
    return role in ("admin", "super_admin")


def _get(reg_id, lock=False):
    q = AssetOpeningRegistration.query.filter_by(id=reg_id)
    if lock:
        q = q.populate_existing().with_for_update()
    reg = q.first()
    if not reg:
        raise AssetError("Opening registration not found", 404)
    return reg


def _new_asset(spec, user_id):
    """Inline Asset Code from an opening line (admins only)."""
    if not _is_admin():
        raise AssetError("Only an admin can create a new Asset Code — pick an existing one or ask an admin")
    from app.modules.master.service import generate_asset_code
    name = (spec.get("assetName") or "").strip()
    if not name or not spec.get("itemCategoryId") or not spec.get("ccCodeId"):
        raise AssetError("New Asset Code needs a name, category and CC code")
    mode = (spec.get("trackingMode") or "BATCH").upper()
    if mode not in ("BATCH", "INDIVIDUAL"):
        raise AssetError("trackingMode must be BATCH or INDIVIDUAL")
    db.session.execute(db.text("SELECT pg_advisory_xact_lock(74120003)"))
    a = Asset(asset_code=generate_asset_code(), asset_name=name,
              asset_description=spec.get("assetDescription"), category_code=spec.get("itemCategoryId"),
              cc_code_id=spec.get("ccCodeId"), unit_id=spec.get("unit"), hsn_sac=spec.get("hsnSac"),
              gst_percentage=spec.get("gstPercentage"), tracking_mode=mode,
              unit_prefix=(spec.get("unitPrefix") or "").strip().upper() or None,
              serial_required=bool(spec.get("serialRequired")), created_by=user_id)
    db.session.add(a)
    db.session.flush()
    return a


def _apply_lines(reg, lines, user_id):
    if not isinstance(lines, list) or not lines:
        raise AssetError("Add at least one line")
    reg.lines.clear()
    db.session.flush()
    all_serials = set()
    for i, ln in enumerate(lines, 1):
        ln = ln or {}
        where = f"Line {i}"
        if ln.get("newAsset"):
            asset = _new_asset(ln["newAsset"], user_id)
        else:
            code = (ln.get("assetCode") or "").strip()
            asset = Asset.query.filter_by(asset_code=code).first() if code else None
            if not asset:
                raise AssetError(f"{where}: pick an Asset Code")
        if (asset.status or "Active") != "Active":
            raise AssetError(f"{where}: Asset Code {asset.asset_code} is not active")
        qty = parse_qty(ln.get("qty"), f"{where} quantity")
        serials = [str(s).strip() for s in (ln.get("serials") or []) if str(s or "").strip()]
        if is_individual(asset):
            n = whole(qty, where)
            if len(serials) > n:
                raise AssetError(f"{where}: {len(serials)} serials for {n} unit(s)")
            if asset.serial_required and serials and len(serials) != n:
                raise AssetError(f"{where}: serial numbers are required for all {n} units (or tag them later)")
            for s in serials:
                k = (asset.asset_code, s.lower())
                if k in all_serials:
                    raise AssetError(f"{where}: serial {s} is entered twice")
                all_serials.add(k)
        elif serials:
            raise AssetError(f"{where}: {asset.asset_code} is tracked by quantity — serials are not used")
        reg.lines.append(AssetOpeningLine(
            asset_code=asset.asset_code, qty=qty,
            unit_cost=parse_money(ln.get("unitCost"), f"{where} unit cost"),
            purchase_date=parse_date(ln.get("purchaseDate"), f"{where} purchase date"),
            vendor_id=ln.get("vendorId") or None, invoice_ref=(ln.get("invoiceRef") or "").strip() or None,
            location=(ln.get("location") or "").strip() or None, serials=serials or None,
            remarks=(ln.get("remarks") or "").strip() or None,
        ))


def create(data, user_id):
    project_code = (data.get("projectCode") or "").strip()
    if not project_code or not Project.query.filter_by(project_code=project_code).first():
        raise AssetError("projectCode required")
    reg = AssetOpeningRegistration(
        reg_no=next_no(AssetOpeningRegistration, "reg_no", "AOR-", LOCK_OPENING_NO),
        reg_uuid=str(uuid.uuid4()), project_code=project_code,
        reg_date=parse_date(data.get("regDate"), "Registration date") or date.today(),
        remarks=(data.get("remarks") or "").strip() or None,
        workflow_status="Draft", status="Active", current_level=0, locked=False,
        created_by=user_id, updated_by=user_id,
    )
    db.session.add(reg)
    db.session.flush()
    _apply_lines(reg, data.get("lines"), user_id)
    db.session.commit()
    return res("Opening registration saved", _out(reg), 201)


def edit(reg_id, data, user_id):
    reg = _get(reg_id, lock=True)
    if reg.workflow_status not in EDITABLE:
        raise AssetError(f"Only a Draft or sent-back registration can be changed (this one is {reg.workflow_status})")
    if data.get("regDate"):
        reg.reg_date = parse_date(data.get("regDate"), "Registration date")
    if "remarks" in data:
        reg.remarks = (data.get("remarks") or "").strip() or None
    _apply_lines(reg, data.get("lines"), user_id)
    reg.updated_by = user_id
    db.session.commit()
    return res("Opening registration updated", _out(reg), 200)


def delete(reg_id, user_id):
    reg = _get(reg_id, lock=True)
    if reg.workflow_status != "Draft":
        raise AssetError("Only a Draft registration can be deleted")
    db.session.delete(reg)
    db.session.commit()
    return res("Deleted", {"id": reg_id}, 200)


# ── workflow ─────────────────────────────────────────────────────────────────

def _register(reg, user_id):
    for ln in reg.lines:
        asset = Asset.query.filter_by(asset_code=ln.asset_code).first()
        register_receipt(
            asset=asset, project_code=reg.project_code, qty=ln.qty,
            source_type="OPENING", source_id=reg.id, source_line_id=ln.id, ref_no=reg.reg_no,
            receipt_date=ln.purchase_date or reg.reg_date, txn_type="OPENING", user_id=user_id,
            unit_cost=ln.unit_cost, vendor_id=ln.vendor_id, location=ln.location,
            serials=ln.serials or None,
            remarks=" · ".join(x for x in (ln.invoice_ref and f"Invoice {ln.invoice_ref}", ln.remarks) if x) or None,
        )


def _final(reg, user_id):
    reg.workflow_status, reg.locked = "Approved", True
    reg.approved_by, reg.final_approved_at = user_id, datetime.utcnow()
    db.session.flush()
    _register(reg, user_id)


def submit(reg_id, user_id):
    reg = _get(reg_id, lock=True)
    if reg.workflow_status not in EDITABLE:
        raise AssetError("Already submitted")
    if not reg.lines:
        raise AssetError("Add at least one line")
    if reg.workflow_status == "Reback":
        reg.current_level = 0
    first = get_first_approver(reg.project_code, MODULE)
    now = datetime.utcnow()
    reg.submitted_at, reg.submitted_by, reg.updated_by, reg.locked = now, user_id, user_id, True
    if first:
        reg.workflow_status, reg.current_level = f"Pending_L{first.level_no}", first.level_no
    create_history(project_code=reg.project_code, module_code=MODULE, record_id=reg.id,
                   level_no=reg.current_level, action="SUBMIT", action_by=user_id)
    if not first:
        _final(reg, user_id)
    db.session.commit()
    return res("Submitted" if first else "Approved and registered (no approver set for this project)",
               {"id": reg.id, "workflowStatus": reg.workflow_status}, 200)


def _pending_approver(reg, user_id):
    if not (reg.workflow_status or "").startswith("Pending"):
        raise AssetError("Not pending approval")
    if not is_current_approver(reg.project_code, MODULE, reg.current_level, user_id):
        raise AssetError("You are not the current approver", 403)


def approve(reg_id, user_id, comments=None):
    reg = _get(reg_id, lock=True)
    _pending_approver(reg, user_id)
    gap = get_gap_level(reg.project_code, MODULE, reg.current_level)
    if gap:
        raise AssetError(f"L{gap} is not assigned. Please assign it before approving.")
    nxt = get_next_approver(reg.project_code, MODULE, reg.current_level)
    create_history(project_code=reg.project_code, module_code=MODULE, record_id=reg.id,
                   level_no=reg.current_level, action="APPROVE" if nxt else "FINAL_APPROVE",
                   action_by=user_id, comments=comments)
    if nxt:
        reg.current_level, reg.workflow_status = nxt.level_no, f"Pending_L{nxt.level_no}"
    else:
        _final(reg, user_id)
    reg.updated_by = user_id
    db.session.commit()
    return res("Approved", {"id": reg.id, "workflowStatus": reg.workflow_status,
                            "currentLevel": reg.current_level}, 200)


def reback(reg_id, user_id, comments=None):
    reg = _get(reg_id, lock=True)
    _pending_approver(reg, user_id)
    if not comments:
        raise AssetError("Comments required to send back")
    reg.workflow_status, reg.locked = "Reback", False
    reg.correction_sent_at, reg.updated_by = datetime.utcnow(), user_id
    create_history(project_code=reg.project_code, module_code=MODULE, record_id=reg.id,
                   level_no=reg.current_level, action="REBACK", action_by=user_id, comments=comments)
    db.session.commit()
    return res("Sent back for correction", {"id": reg.id, "workflowStatus": reg.workflow_status}, 200)


def reject(reg_id, user_id, comments=None):
    reg = _get(reg_id, lock=True)
    _pending_approver(reg, user_id)
    if not comments:
        raise AssetError("Comments required to reject")
    reg.workflow_status, reg.locked, reg.status = "Rejected", True, "Inactive"
    reg.rejected_at, reg.rejected_by, reg.updated_by = datetime.utcnow(), user_id, user_id
    create_history(project_code=reg.project_code, module_code=MODULE, record_id=reg.id,
                   level_no=reg.current_level, action="REJECT", action_by=user_id, comments=comments)
    db.session.commit()
    return res("Rejected", {"id": reg.id, "workflowStatus": reg.workflow_status}, 200)


def history(reg_id):
    reg = _get(reg_id)
    rows = get_history(MODULE, reg.id)
    return res("History fetched", {
        "workflowStatus": reg.workflow_status,
        "currentLevel": reg.current_level,
        "approvalSteps": get_approval_steps(reg.project_code, MODULE, reg, rows),
        "history": [{
            "id": r.id, "action": r.action, "level": r.level_no, "comments": r.comments,
            "actionBy": r.user.username if r.user else None,
            "createdAt": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else None,
        } for r in rows],
    }, 200)


def my_status(reg_id, user_id):
    reg = _get(reg_id)
    return res("Approval status", get_my_approval_status(reg.project_code, MODULE, reg, user_id), 200)


# hooks for workflow/unapprove.py (reback after approval)
def undo_opening(record, user_id=None, remarks=None):
    undo_source("OPENING", record.id, user_id, remarks or f"{record.reg_no} undone")


def opening_blocker_strings(record):
    return [f"{b['label']} {b['doc_no']}" for b in source_blockers("OPENING", record.id)]


# ── read ─────────────────────────────────────────────────────────────────────

def _out(reg, full=True):
    proj = reg.project
    out = {
        "id": reg.id, "uuid": reg.reg_uuid, "regNo": reg.reg_no, "projectCode": reg.project_code,
        "projectName": proj.project_name if proj else None, "regDate": iso(reg.reg_date),
        "remarks": reg.remarks, "workflowStatus": reg.workflow_status, "status": reg.status,
        "currentLevel": reg.current_level, "locked": bool(reg.locked),
        "createdBy": _username(reg.created_by), "createdTs": reg.created_at.isoformat() + "Z" if reg.created_at else None,
        "submittedAt": ts(reg.submitted_at), "approvedBy": _username(reg.approved_by),
        "finalApprovedAt": ts(reg.final_approved_at),
        "lineCount": len(reg.lines), "totalQty": f(sum((ln.qty for ln in reg.lines), 0)),
    }
    if full:
        batches = {b.source_line_id: b for b in AssetBatch.query.filter_by(
            source_type="OPENING", source_id=reg.id, is_reversed=False).all()}
        out["lines"] = [{
            "id": ln.id, "assetCode": ln.asset_code,
            "assetName": ln.asset.asset_name if ln.asset else None,
            "trackingMode": ln.asset.tracking_mode if ln.asset else None,
            "qty": f(ln.qty), "unitCost": f(ln.unit_cost), "purchaseDate": iso(ln.purchase_date),
            "vendorId": ln.vendor_id, "vendorName": ln.vendor.ledger_name if ln.vendor else None,
            "invoiceRef": ln.invoice_ref, "location": ln.location, "serials": ln.serials or [],
            "remarks": ln.remarks,
            "batchId": batches[ln.id].id if ln.id in batches else None,
            "batchNo": batches[ln.id].batch_no if ln.id in batches else None,
        } for ln in reg.lines]
    return out


def get(reg_id):
    return res("Opening registration", _out(_get(reg_id)), 200)


def get_by_uuid(reg_uuid):
    reg = AssetOpeningRegistration.query.filter_by(reg_uuid=reg_uuid).first()
    if not reg:
        raise AssetError("Opening registration not found", 404)
    return res("Opening registration", _out(reg), 200)


def list_(args):
    q = AssetOpeningRegistration.query
    if args.get("projectCode"):
        q = q.filter(AssetOpeningRegistration.project_code == args["projectCode"])
    if args.get("status"):
        q = q.filter(AssetOpeningRegistration.workflow_status.in_(args["status"].split(",")))
    rows = paginate_query(q.order_by(AssetOpeningRegistration.id.desc()))[0]
    read_ahead(User, [i for r in rows for i in (r.created_by, r.approved_by)])
    return res("Opening registrations", [_out(r, full=False) for r in rows], 200)
