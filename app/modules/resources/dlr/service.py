from app.utils.date_utils import created_ts
from collections import defaultdict
from datetime import datetime

from flask import g
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import selectinload
from app.extensions import db
from app.utils.pagination import paginate_query
from app.response import res
from app.models.dlrMaster import DlrMaster, DlrItem
from app.models.manpower import ManpowerWorker
from app.models.supplier import SupplierLedgerMap
from app.models.project import Project
from app.models.ORDER_projectwork import ProjectWorkOrderMaster
from app.cloudinary_uploader import upload_file_to_bunny
from app.models.user import User
from app.modules.communication import whatsapp_events as wa
from app.modules.work_flow import (
    is_creator,
    is_current_approver,
    get_first_approver,
    get_next_approver,
    get_gap_level,
    create_history,
    get_history,
    get_approval_steps,
    get_my_approval_status,
)
from app.utils.row_lock import locked

MODULE_CODE = "dlr"


# ── Helpers ───────────────────────────────────────────────────────

def _current_user():
    cu = g.current_user if hasattr(g, "current_user") else {}
    return cu.get("id"), cu.get("projectId")


def _project_code(project_id):
    if not project_id:
        return None
    p = Project.query.get(project_id)
    return p.project_code if p else None


def _check_creator():
    user_id, project_id = _current_user()
    code = _project_code(project_id)
    return is_creator(code, MODULE_CODE, user_id), user_id, code


def _parse_date(val):
    if not val:
        return None
    try:
        return datetime.strptime(val, "%Y-%m-%d").date()
    except (ValueError, TypeError):
        return None


def _calc_working_hour(start_time, finish_time, lunch_hour):
    try:
        fmt = "%H:%M"
        s = datetime.strptime(start_time.strip(), fmt)
        f = datetime.strptime(finish_time.strip(), fmt)
        delta_hrs = (f - s).total_seconds() / 3600
        wh = delta_hrs - float(lunch_hour or 0)
        return round(max(wh, 0), 2)
    except Exception:
        return 0.0


def _generate_dlr_no():
    last = DlrMaster.query.order_by(DlrMaster.id.desc()).first()
    next_num = (last.id + 1) if last else 1
    return f"DLR{next_num:04d}"


def _worker_ids(d):
    """{man_id: worker id} of the workers named in a DLR."""
    codes = {i.man_id for i in d.items if i.man_id}
    if not codes:
        return {}
    return dict(db.session.query(ManpowerWorker.man_id, ManpowerWorker.id)
                .filter(ManpowerWorker.man_id.in_(codes)).all())


def _serialize_item(item, worker_ids):
    return {
        "id": item.id,
        "slNo": item.sl_no,
        "manId": worker_ids.get(item.man_id),
        "manCode": item.man_id,
        "fullName": item.full_name,
        "category": item.category,
        "startTime": item.start_time,
        "finishTime": item.finish_time,
        "lunchHour": float(item.lunch_hour or 0),
        "workingHour": float(item.working_hour or 0),
        "bonusHour": float(item.bonus_hour or 0),
        "totalWorkingHr": float(item.total_working_hr or 0),
        "mes": float(item.mes or 0),
        "supl": float(item.supl or 0),
    }


def _serialize(d: DlrMaster):
    worker_ids = _worker_ids(d)
    return {
        **_header(d),
        "items": [_serialize_item(i, worker_ids) for i in d.items],
    }


def _header(d: DlrMaster):
    """A DLR without its worker lines: what the list shows."""
    return {
        "id": d.id,
        "dlrNo": d.dlr_no,
        "dlrDate": d.dlr_date.isoformat() if d.dlr_date else None,
        "projectCode": d.project_code,
        "supplierId": d.supplier_id,
        "supplierName": d.supplier.supplier_name if d.supplier else None,
        "supplierCode": d.supplier.supplier_code if d.supplier else None,
        "vendorId": d.vendor_id,
        "vendorName": d.vendor.ledger_name if d.vendor else None,
        "orderId": d.order_id,
        "reportBy": d.report_by,
        "verifiedBy": d.verified_by,
        "scanCopy": d.scan_copy,
        "workflowStatus": d.workflow_status,
        "currentLevel": d.current_level,
        "locked": d.locked,
        "createdBy": d.created_by,
        "createdAt": d.created_at.isoformat() if d.created_at else None,
        "createdTs": created_ts(d.created_at),
        "updatedAt": d.updated_at.isoformat() if d.updated_at else None,
        "submittedAt": d.submitted_at.isoformat() if d.submitted_at else None,
        "finalApprovedAt": d.final_approved_at.isoformat() if d.final_approved_at else None,
        "rejectedAt": d.rejected_at.isoformat() if d.rejected_at else None,
    }


def _build_items(rows):
    items = []
    for idx, row in enumerate(rows, start=1):
        worker_db_id = row.get("manId")
        full_name = str(row.get("fullName") or "").strip()
        category = str(row.get("category") or "").strip()

        man_id_str = None
        if worker_db_id:
            worker = None
            try:
                worker = ManpowerWorker.query.get(int(worker_db_id))
            except (ValueError, TypeError):
                worker = None
            if not worker:
                worker = ManpowerWorker.query.filter_by(man_id=str(worker_db_id)).first()
            if worker:
                man_id_str = worker.man_id
                full_name = full_name or worker.full_name
                category = category or worker.category

        start_time = str(row.get("startTime") or "").strip()
        finish_time = str(row.get("finishTime") or "").strip()
        lunch_hour = float(row.get("lunchHour") or 0)
        bonus_hour = float(row.get("bonusHour") or 0)
        working_hour = _calc_working_hour(start_time, finish_time, lunch_hour)
        total_working_hr = round(working_hour + bonus_hour, 2)

        mes = round(float(row.get("mes") or 0), 2)
        supl = round(max(total_working_hr - mes, 0), 2)

        items.append(DlrItem(
            sl_no=idx,
            man_id=man_id_str or None,
            full_name=full_name or None,
            category=category or None,
            start_time=start_time or None,
            finish_time=finish_time or None,
            lunch_hour=lunch_hour,
            working_hour=working_hour,
            bonus_hour=bonus_hour,
            total_working_hr=total_working_hr,
            mes=mes,
            supl=supl,
        ))
    return items


# ── CREATE ────────────────────────────────────────────────────────

def create_dlr(request):
    allowed, user_id, project_code = _check_creator()
    if not allowed:
        return res("Not authorised to create DLR", [], 403)

    data = request.form
    items_raw = request.get_json(silent=True) or {}
    items_list = items_raw.get("items", [])

    if not items_list:
        import json
        try:
            items_list = json.loads(data.get("items", "[]"))
        except Exception:
            items_list = []

    dlr_date = _parse_date(data.get("dlrDate"))
    if not dlr_date:
        return res("dlrDate is required (YYYY-MM-DD)", [], 400)

    dlr_no = _generate_dlr_no()

    scan_copy = None
    f = request.files.get("scanCopy")
    if f and f.filename:
        scan_copy = upload_file_to_bunny(
            file=f,
            mainFolder="dlr",
            subFolder=dlr_no,
            fileName="scan_copy",
        )

    dlr = DlrMaster(
        dlr_no=dlr_no,
        dlr_date=dlr_date,
        project_code=project_code,
        supplier_id=data.get("vendorId") or None,
        order_id=data.get("orderId") or None,
        report_by=data.get("reportBy"),
        verified_by=data.get("verifiedBy"),
        scan_copy=scan_copy,
        created_by=user_id,
    )

    db.session.add(dlr)
    db.session.flush()

    for item in _build_items(items_list):
        item.dlr_id = dlr.id
        db.session.add(item)

    db.session.commit()
    return res("DLR created", [_serialize(dlr)], 201)


# ── LIST ──────────────────────────────────────────────────────────

def get_dlr_list():
    _, project_id = _current_user()
    code = _project_code(project_id)
    query = DlrMaster.query
    if code:
        query = query.filter_by(project_code=code)
    rows = (paginate_query(query.options(selectinload(DlrMaster.supplier), selectinload(DlrMaster.vendor))
            .order_by(DlrMaster.id.desc()))[0])
    return res("DLR list fetched", [_header(d) for d in rows], 200)


# ── DETAILS ───────────────────────────────────────────────────────

def get_dlr_details(dlr_id):
    d = DlrMaster.query.get(dlr_id)
    if not d:
        return res("DLR not found", [], 404)
    return res("DLR fetched", [_serialize(d)], 200)


# ── EDIT ──────────────────────────────────────────────────────────

def edit_dlr(dlr_id, request):
    d = locked(DlrMaster, dlr_id)
    if not d:
        return res("DLR not found", [], 404)
    if d.locked or d.workflow_status not in ("Draft", "Rebacked"):
        return res("DLR cannot be edited in current status", [], 400)

    allowed, user_id, _ = _check_creator()
    if not allowed:
        return res("Not authorised to edit DLR", [], 403)

    data = request.form
    items_raw = request.get_json(silent=True) or {}
    items_list = items_raw.get("items", [])
    if not items_list:
        import json
        try:
            items_list = json.loads(data.get("items", "[]"))
        except Exception:
            items_list = []

    if data.get("dlrDate"):
        d.dlr_date = _parse_date(data.get("dlrDate"))
    if "vendorId" in data:
        d.supplier_id = data.get("vendorId") or None
    if "orderId" in data:
        d.order_id = data.get("orderId") or None
    if "reportBy" in data:
        d.report_by = data.get("reportBy")
    if "verifiedBy" in data:
        d.verified_by = data.get("verifiedBy")

    f = request.files.get("scanCopy")
    if f and f.filename:
        d.scan_copy = upload_file_to_bunny(
            file=f,
            mainFolder="dlr",
            subFolder=d.dlr_no,
            fileName="scan_copy",
        )

    d.updated_by = user_id
    d.updated_at = datetime.utcnow()

    if items_list:
        for old in list(d.items):
            db.session.delete(old)
        db.session.flush()
        for item in _build_items(items_list):
            item.dlr_id = d.id
            db.session.add(item)

    db.session.commit()
    return res("DLR updated", [_serialize(d)], 200)


# ── SUBMIT ────────────────────────────────────────────────────────

def submit_dlr(dlr_id, user_id, project_code):
    d = locked(DlrMaster, dlr_id)
    if not d:
        return res("DLR not found", [], 404)
    if d.workflow_status not in ("Draft", "Rebacked"):
        return res("DLR is not in a submittable state", [], 400)
    if not is_creator(project_code, MODULE_CODE, user_id):
        return res("Not authorised to submit DLR", [], 403)

    first = get_first_approver(project_code, MODULE_CODE)
    if not first:
        return res("No approver configured for DLR", [], 400)

    d.workflow_status = f"Pending_L{first.level_no}"
    d.current_level = first.level_no
    d.submitted_by = user_id
    d.submitted_at = datetime.utcnow()
    d.locked = True

    create_history(project_code, MODULE_CODE, d.id, 0, "SUBMIT", user_id)
    db.session.commit()

    try:
        submitter = User.query.get(user_id)
        submitter_name = submitter.username if submitter else str(user_id)
        if first:
            wa.on_submit(
                module_code="dlr",
                doc_no=d.dlr_no,
                uuid=str(d.id),
                project_code=project_code,
                submitter_name=submitter_name,
                approver_user=first.user,
                current_level=first.level_no,
                record_id=d.id,
            )
    except Exception:
        pass

    return res("DLR submitted", [_serialize(d)], 200)


# ── APPROVE ───────────────────────────────────────────────────────

def approve_dlr(dlr_id, user_id, project_code, comments=None):
    try:
        d = locked(DlrMaster, dlr_id)
        if not d:
            return res("DLR not found", [], 404)
        if not d.workflow_status.startswith("Pending"):
            return res("DLR is not pending approval", [], 400)
        if not is_current_approver(project_code, MODULE_CODE, d.current_level, user_id):
            return res("Not authorised to approve at this level", [], 403)

        gap = get_gap_level(project_code, MODULE_CODE, d.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        nxt = get_next_approver(project_code, MODULE_CODE, d.current_level)
        if nxt:
            create_history(project_code, MODULE_CODE, d.id, d.current_level, "APPROVE", user_id, comments)
            d.workflow_status = f"Pending_L{nxt.level_no}"
            d.current_level = nxt.level_no
        else:
            create_history(project_code, MODULE_CODE, d.id, d.current_level, "FINAL_APPROVE", user_id, comments)
            d.workflow_status = "Approved"
            d.approved_by = user_id
            d.final_approved_at = datetime.utcnow()

        d.updated_by = user_id
        d.updated_at = datetime.utcnow()
        db.session.commit()

        try:
            approver_user = User.query.get(user_id)
            approver_name = approver_user.username if approver_user else str(user_id)
            if nxt:
                wa.on_approve(
                    module_code="dlr",
                    doc_no=d.dlr_no,
                    uuid=str(d.id),
                    project_code=project_code,
                    approver_name=approver_name,
                    prev_level=d.current_level,
                    next_approver_user=nxt.user,
                    next_level=nxt.level_no,
                    record_id=d.id,
                )
            else:
                creator_user = User.query.get(d.created_by)
                wa.on_final_approve(
                    module_code="dlr",
                    doc_no=d.dlr_no,
                    uuid=str(d.id),
                    project_code=project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=d.id,
                )
        except Exception:
            pass

        return res("DLR approved", {"dlrId": d.id, "workflowStatus": d.workflow_status, "currentLevel": d.current_level}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ── REBACK ────────────────────────────────────────────────────────

def reback_dlr(dlr_id, user_id, project_code, comments=None):
    try:
        d = locked(DlrMaster, dlr_id)
        if not d:
            return res("DLR not found", [], 404)
        if not d.workflow_status.startswith("Pending"):
            return res("DLR is not pending", [], 400)
        if not is_current_approver(project_code, MODULE_CODE, d.current_level, user_id):
            return res("Not authorised to reback at this level", [], 403)

        create_history(project_code, MODULE_CODE, d.id, d.current_level, "REBACK", user_id, comments)
        d.workflow_status = "Rebacked"
        d.current_level = 0
        d.locked = False
        d.updated_by = user_id
        d.updated_at = datetime.utcnow()
        d.correction_sent_at = datetime.utcnow()

        db.session.commit()

        try:
            reback_user = User.query.get(user_id)
            reback_name = reback_user.username if reback_user else str(user_id)
            creator_user = User.query.get(d.created_by)
            wa.on_reback(
                module_code="dlr",
                doc_no=d.dlr_no,
                uuid=str(d.id),
                project_code=project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=d.id,
            )
        except Exception:
            pass

        return res("DLR rebacked", {"dlrId": d.id, "workflowStatus": d.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ── REJECT ────────────────────────────────────────────────────────

def reject_dlr(dlr_id, user_id, project_code, comments=None):
    try:
        d = locked(DlrMaster, dlr_id)
        if not d:
            return res("DLR not found", [], 404)
        if not d.workflow_status.startswith("Pending"):
            return res("DLR is not pending", [], 400)
        if not is_current_approver(project_code, MODULE_CODE, d.current_level, user_id):
            return res("Not authorised to reject at this level", [], 403)

        create_history(project_code, MODULE_CODE, d.id, d.current_level, "REJECT", user_id, comments)
        d.workflow_status = "Rejected"
        d.rejected_by = user_id
        d.rejected_at = datetime.utcnow()
        d.locked = True
        d.updated_by = user_id
        d.updated_at = datetime.utcnow()

        db.session.commit()

        try:
            rejected_user = User.query.get(user_id)
            rejected_name = rejected_user.username if rejected_user else str(user_id)
            creator_user = User.query.get(d.created_by)
            wa.on_reject(
                module_code="dlr",
                doc_no=d.dlr_no,
                uuid=str(d.id),
                project_code=project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=d.id,
            )
        except Exception:
            pass

        return res("DLR rejected", {"dlrId": d.id, "workflowStatus": d.workflow_status}, 200)

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)

    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ── HISTORY ───────────────────────────────────────────────────────

def get_dlr_history(dlr_id, project_code):
    try:
        d = DlrMaster.query.get(dlr_id)
        if not d:
            return res("DLR not found", [], 404)

        rows = get_history(MODULE_CODE, dlr_id)
        steps = get_approval_steps(project_code, MODULE_CODE, d, rows)

        history = [
            {
                "id": h.id,
                "level": h.level_no,
                "action": h.action,
                "actionBy": h.user.username if h.user else None,
                "comments": h.comments,
                "createdAt": h.created_at.strftime("%Y-%m-%d %H:%M:%S") if h.created_at else None,
            }
            for h in rows
        ]

        return res("DLR history fetched", {
            "workflowStatus": d.workflow_status,
            "currentLevel": d.current_level,
            "approvalSteps": steps,
            "history": history,
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ── MY APPROVAL STATUS ────────────────────────────────────────────

def get_dlr_my_approval_status(dlr_id, user_id, project_code):
    d = DlrMaster.query.get(dlr_id)
    if not d:
        return res("DLR not found", [], 404)
    status = get_my_approval_status(project_code, MODULE_CODE, d, user_id)
    return res("My approval status", status, 200)


# ── LABOUR LIST BY SUPPLIER ──────────────────────────────────────

def _supplier_workers(supplier_id):
    maps = SupplierLedgerMap.query.filter_by(supplier_id=supplier_id).all()
    if not maps:
        return None
    vendor_ids = [m.ledger_id for m in maps]
    workers = (
        ManpowerWorker.query
        .filter(ManpowerWorker.vendor_id.in_(vendor_ids))
        .order_by(ManpowerWorker.id.asc())
        .all()
    )
    return [
        {
            "id": w.id,
            "manId": w.id,
            "manCode": w.man_id,
            "fullName": w.full_name,
            "category": w.category,
        }
        for w in workers
    ]


def get_labour_by_supplier(supplier_id):
    data = _supplier_workers(supplier_id)
    if data is None:
        return res("No vendors linked to this supplier", [], 200)
    return res("Labour list fetched", data, 200)


# ── MATCH WORKERS FROM AN UPLOADED LABOUR SHEET ──────────────────

def match_labour_sheet(supplier_id, file, use_ai=False):
    """Read worker names from a labour sheet (PDF / photo) and match them to
    the supplier's workers. Nothing is saved."""
    from app.modules.resources.dlr.sheet_reader import SheetError, match_names, read_sheet_names

    if not file or not file.filename:
        return res("Upload the labour sheet", None, 400)

    workers = _supplier_workers(supplier_id) or []
    if not workers:
        return res("No workers found for this supplier", None, 400)

    try:
        read = read_sheet_names(file.read(), file.filename,
                                designations={w.get("category") for w in workers}, use_ai=use_ai)
    except SheetError as exc:
        return res(str(exc), None, 400)

    result = match_names(read["names"], workers, read["text"])
    data = {
        **result,
        "totalNames": len(result["matched"]) + len(result["unmatched"]),
        "matchedCount": len(result["matched"]),
        "unmatchedCount": len(result["unmatched"]),
        "method": read["method"],
        "warning": read["warning"],
    }
    return res("Labour sheet read", data, 200)


# ── PW ORDERS BY SUPPLIER FOR CURRENT PROJECT ────────────────────

def get_pw_orders_by_supplier(supplier_id, project_code_param=None):
    if project_code_param:
        project_code = project_code_param
    else:
        _, project_id = _current_user()
        project_code = _project_code(project_id)
    if not project_code:
        return res("Project not resolved for current user", [], 400)

    maps = SupplierLedgerMap.query.filter_by(supplier_id=supplier_id).all()
    if not maps:
        return res("No vendors linked to this supplier", [], 200)

    vendor_ids = [m.ledger_id for m in maps]

    orders = (
        ProjectWorkOrderMaster.query
        .filter(
            ProjectWorkOrderMaster.vendor_id.in_(vendor_ids),
            ProjectWorkOrderMaster.project_code == project_code,
            ProjectWorkOrderMaster.workflow_status == "Approved",
        )
        .order_by(ProjectWorkOrderMaster.id.desc())
        .all()
    )

    data = [
        {
            "id": o.id,
            "orderNo": o.order_no,
            "orderDate": o.order_date.isoformat() if o.order_date else None,
            "vendorId": o.vendor_id,
            "vendorName": o.vendor.ledger_name if o.vendor else None,
            "bookedAmount": float(o.booked_amount) if o.booked_amount else 0.0,
            "workflowStatus": o.workflow_status,
        }
        for o in orders
    ]
    return res("PW orders fetched", data, 200)


# ── SUMMARY ───────────────────────────────────────────────────────

def get_dlr_summary(dlr_id):
    d = DlrMaster.query.get(dlr_id)
    if not d:
        return res("DLR not found", [], 404)

    # Mandays summary grouped by category
    cat_map = defaultdict(float)
    for item in d.items:
        if item.category:
            cat_map[item.category] += float(item.total_working_hr or 0)

    mandays_summary = []
    for idx, (cat, total_hrs) in enumerate(cat_map.items(), start=1):
        worker = ManpowerWorker.query.filter_by(category=cat).first()
        rate = float(worker.rate_per_manday) if (worker and worker.rate_per_manday) else 0.0
        manday = round(total_hrs / 8, 3)
        # rate is per hour — amount = total hours × rate
        amount = round(total_hrs * rate, 2)
        mandays_summary.append({
            "slNo": idx,
            "category": cat,
            "totalWorkingHr": round(total_hrs, 2),
            "manday": manday,
            "rate": rate,
            "amount": amount,
        })

    total_mandays_hrs = round(sum(e["totalWorkingHr"] for e in mandays_summary), 2)
    total_mandays_amt = round(sum(e["amount"] for e in mandays_summary), 2)

    return res("DLR summary fetched", [{
        "mandaysSummary": mandays_summary,
        "mandaysTotal": {"totalWorkingHr": total_mandays_hrs, "amount": total_mandays_amt},
    }], 200)


# ── REPORT ───────────────────────────────────────────────────────

def get_dlr_report(request):
    data = request.args
    supplier_id = data.get("supplier_id", type=int)
    project_code = data.get("project_code")
    from_date = _parse_date(data.get("from_date"))
    to_date = _parse_date(data.get("to_date"))

    query = (
        db.session.query(DlrMaster, DlrItem)
        .join(DlrItem, DlrItem.dlr_id == DlrMaster.id)
        .filter(DlrMaster.workflow_status == "Approved")
    )

    if supplier_id:
        query = query.filter(DlrMaster.supplier_id == supplier_id)
    if project_code:
        if "," in project_code:
            codes = [c.strip() for c in project_code.split(",") if c.strip()]
            query = query.filter(DlrMaster.project_code.in_(codes))
        else:
            query = query.filter(DlrMaster.project_code == project_code)
    if from_date:
        query = query.filter(DlrMaster.dlr_date >= from_date)
    if to_date:
        query = query.filter(DlrMaster.dlr_date <= to_date)

    query = query.order_by(DlrMaster.dlr_date.asc(), DlrMaster.id.asc(), DlrItem.sl_no.asc())
    rows = query.all()

    man_ids = {item.man_id for _, item in rows if item.man_id}
    rates = dict(db.session.query(ManpowerWorker.man_id, ManpowerWorker.rate_per_manday)
                 .filter(ManpowerWorker.man_id.in_(man_ids)).all()) if man_ids else {}
    result = []
    for master, item in rows:
        rate = float(rates.get(item.man_id) or 0)

        result.append({
            "dlrNo": master.dlr_no,
            "dlrDate": master.dlr_date.isoformat() if master.dlr_date else None,
            "projectCode": master.project_code,
            "supplierId": master.supplier_id,
            "supplierName": master.supplier.supplier_name if master.supplier else None,
            "supplierCode": master.supplier.supplier_code if master.supplier else None,
            "manId": item.man_id,
            "fullName": item.full_name,
            "category": item.category,
            "startTime": item.start_time,
            "finishTime": item.finish_time,
            "workingHour": float(item.working_hour or 0),
            "bonusHour": float(item.bonus_hour or 0),
            "totalWorkingHr": float(item.total_working_hr or 0),
            "mes": float(item.mes or 0),
            "supl": float(item.supl or 0),
            "ratePerHr": rate,
        })

    return res("DLR report fetched", result, 200)


def delete_dlr(dlr_id):
    try:
        dlr = locked(DlrMaster, dlr_id)
        if not dlr:
            return res("DLR not found", [], 404)
        if dlr.locked:
            return res("Only draft DLR can be deleted", [], 400)
        DlrItem.query.filter_by(dlr_id=dlr.id).delete()
        db.session.delete(dlr)
        db.session.commit()
        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("DLR", dlr_id)
        return res("DLR deleted successfully", [], 200)
    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)
