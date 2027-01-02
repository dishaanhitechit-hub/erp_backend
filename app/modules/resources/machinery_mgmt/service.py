from app.utils.date_utils import created_ts
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import joinedload
from app.extensions import db
from app.utils.pagination import paginate_query
from datetime import datetime

from app.models.machineryLogBook import MachineryLogBook, LogBookEntry
from app.models.ORDER_projectwork import ProjectWorkOrderMaster
from app.response import res
from app.utils.date_utils import parse_date, parse_time
from app.utils.audit_utils import audit_fields as _audit
from app.modules.resources.machinery_mgmt.log_chronology import (
    book_summaries,
    check_order,
    entry_window,
    fmt_at,
    lock_log_book,
    period_of,
    running_minutes,
)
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

_MODULE = "log_sheet"           # approval path (creators, approvers) of log books and log entries
_ENTRY_HISTORY = "log_entry"    # log entries keep their own approval history; log books use _MODULE


# ══════════════════════════════════════════════════════════════════
# HELPERS
# ══════════════════════════════════════════════════════════════════

def _fmt_date(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _fmt_time(t):
    if t is None:
        return None
    return t.strftime("%H:%M")


def generate_log_book_no():
    last = (
        db.session.query(MachineryLogBook.log_book_no)
        .order_by(MachineryLogBook.id.desc())
        .first()
    )
    if last:
        try:
            last_serial = int(last[0])
        except Exception:
            last_serial = 870000
    else:
        last_serial = 870000
    return str(last_serial + 1)


def generate_log_uid():
    last = (
        db.session.query(LogBookEntry.log_uid)
        .order_by(LogBookEntry.id.desc())
        .first()
    )
    if last:
        try:
            last_serial = int(last[0])
        except Exception:
            last_serial = 860000
    else:
        last_serial = 860000
    return str(last_serial + 1)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 1. CREATE
# ══════════════════════════════════════════════════════════════════

def create_log_book(data, user_id):
    try:

        allowed = is_creator(data.get("projectCode"), _MODULE, user_id)
        if not allowed:
            return res("You are not Log Book creator", [], 403)

        log_book = MachineryLogBook(
            log_book_no               = generate_log_book_no(),
            create_date               = parse_date(data.get("createDate"), "createDate"),
            project_code              = data.get("projectCode"),
            party_order_id            = data.get("partyOrderId") or None,
            machinery_name            = data.get("machineryName"),
            machinery_reg_no          = data.get("machineryRegNo"),
            fuel_consumption_unit     = data.get("fuelConsumptionUnit"),
            fuel_consumption_per_unit = data.get("fuelConsumptionPerUnit") or None,
            workflow_status           = "Draft",
            current_level             = 0,
            locked                    = False,
            created_by                = user_id,
        )

        db.session.add(log_book)
        db.session.commit()

        return res(
            "Log Book created",
            {"logBookId": log_book.id, "logBookNo": log_book.log_book_no},
            201
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 2. LIST
# ══════════════════════════════════════════════════════════════════

def get_log_book_list(data):
    try:

        if not data.get("projectCode"):
            return res("projectCode required", [], 400)

        query = MachineryLogBook.query.filter(
            MachineryLogBook.project_code == data.get("projectCode")
        )

        if data.get("workflowStatus"):
            query = query.filter(
                MachineryLogBook.workflow_status == data.get("workflowStatus")
            )

        if data.get("search"):
            query = query.filter(
                MachineryLogBook.log_book_no.ilike(f"%{data.get('search')}%")
            )

        rows = paginate_query(query.options(
            joinedload(MachineryLogBook.party_order).joinedload(ProjectWorkOrderMaster.vendor)
        ).order_by(MachineryLogBook.id.desc()))[0]

        summaries = book_summaries(data.get("projectCode"))

        result = []
        for row in rows:
            summary = summaries.get(row.id) or {}
            result.append({
                "id":               row.id,
                "createdTs":        created_ts(row.created_at),
                "entryCount":       summary.get("entryCount", 0),
                "lastEntryTill":    summary.get("lastEntryTill"),
                "logBookNo":        row.log_book_no,
                "createDate":       _fmt_date(row.create_date),
                "projectCode":      row.project_code,
                "partyOrderId":     row.party_order_id,
                "partyOrderNo":     row.party_order.order_no if row.party_order else None,
                "partyName":        row.party_order.vendor.ledger_name if row.party_order and row.party_order.vendor else None,
                "machineryName":    row.machinery_name,
                "machineryRegNo":   row.machinery_reg_no,
                "workflowStatus":   row.workflow_status,
            })

        return res("Log Book list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 3. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_log_book_details(log_book_id):
    try:

        lb = MachineryLogBook.query.get(log_book_id)
        if not lb:
            return res("Log Book not found", [], 404)

        data = {
            "id":                     lb.id,
            "logBookNo":              lb.log_book_no,
            "createDate":             _fmt_date(lb.create_date),
            "projectCode":            lb.project_code,
            "partyOrderId":           lb.party_order_id,
            "partyOrderNo":           lb.party_order.order_no              if lb.party_order else None,
            "partyName":              lb.party_order.vendor.ledger_name    if lb.party_order and lb.party_order.vendor else None,
            "partyAddress":           lb.party_order.vendor.registered_address if lb.party_order and lb.party_order.vendor else None,
            "machineryName":          lb.machinery_name,
            "machineryRegNo":         lb.machinery_reg_no,
            "fuelConsumptionUnit":    lb.fuel_consumption_unit,
            "fuelConsumptionPerUnit": float(lb.fuel_consumption_per_unit or 0),
            "workflowStatus":         lb.workflow_status,
            "currentLevel":           lb.current_level,
            "locked":                 lb.locked,
            **_audit(lb),
        }

        return res("Log Book details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 4. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_log_book(log_book_id, data, user_id):
    try:

        lb = locked(MachineryLogBook, log_book_id)
        if not lb:
            return res("Log Book not found", [], 404)

        if lb.locked:
            return res("Log Book cannot be edited", [], 400)

        if lb.workflow_status not in ["Draft", "Reback"]:
            return res("Only Draft or Reback Log Book can be edited", [], 400)

        allowed = is_creator(lb.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not Log Book creator", [], 403)

        if data.get("createDate"):
            lb.create_date = parse_date(data.get("createDate"), "createDate")
        if data.get("partyOrderId"):
            lb.party_order_id = data.get("partyOrderId")
        if data.get("machineryName"):
            lb.machinery_name = data.get("machineryName")
        if data.get("machineryRegNo"):
            lb.machinery_reg_no = data.get("machineryRegNo")
        if data.get("fuelConsumptionUnit"):
            lb.fuel_consumption_unit = data.get("fuelConsumptionUnit")
        if data.get("fuelConsumptionPerUnit") is not None:
            lb.fuel_consumption_per_unit = data.get("fuelConsumptionPerUnit")

        if lb.workflow_status == "Reback":
            lb.correction_sent_at = None

        lb.updated_by = user_id
        lb.updated_at = datetime.utcnow()

        db.session.commit()

        return res(
            "Log Book updated successfully",
            {"logBookId": lb.id, "logBookNo": lb.log_book_no},
            200
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 5. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_log_book(log_book_id, submitted_by=None):
    try:

        lb = locked(MachineryLogBook, log_book_id)
        if not lb:
            return res("Log Book not found", [], 404)

        if lb.workflow_status not in ["Draft", "Reback"]:
            return res("Log Book already submitted", [], 400)

        if lb.workflow_status == "Reback":
            lb.current_level = 0

        first_level = get_first_approver(lb.project_code, _MODULE)

        if not first_level:
            lb.workflow_status   = "Approved"
            lb.locked            = True
            lb.approved_by       = submitted_by
            lb.submitted_at      = datetime.utcnow()
            lb.final_approved_at = datetime.utcnow()
        else:
            lb.workflow_status = f"Pending_L{first_level.level_no}"
            lb.current_level   = first_level.level_no
            lb.locked          = True
            lb.submitted_at    = datetime.utcnow()

        create_history(
            project_code = lb.project_code,
            module_code  = _MODULE,
            record_id    = lb.id,
            level_no     = lb.current_level,
            action       = "SUBMIT",
            action_by    = submitted_by
        )

        lb.submitted_by = submitted_by
        lb.updated_by   = submitted_by
        lb.updated_at   = datetime.utcnow()

        db.session.commit()

        return res(
            "Log Book submitted successfully",
            {"logBookId": lb.id, "logBookNo": lb.log_book_no, "workflowStatus": lb.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 6. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_log_book(log_book_id, approved_by=None, comments=None):
    try:

        lb = locked(MachineryLogBook, log_book_id)
        if not lb:
            return res("Log Book not found", [], 404)

        if not lb.workflow_status.startswith("Pending"):
            return res("Log Book not pending", [], 400)

        allowed = is_current_approver(lb.project_code, _MODULE, lb.current_level, approved_by)
        if not allowed:
            return res("You are not current approver", [], 403)

        gap = get_gap_level(lb.project_code, _MODULE, lb.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(lb.project_code, _MODULE, lb.current_level)

        if next_level:
            create_history(
                project_code = lb.project_code,
                module_code  = _MODULE,
                record_id    = lb.id,
                level_no     = lb.current_level,
                action       = "APPROVE",
                action_by    = approved_by,
                comments     = comments
            )
            lb.current_level   = next_level.level_no
            lb.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code = lb.project_code,
                module_code  = _MODULE,
                record_id    = lb.id,
                level_no     = lb.current_level,
                action       = "FINAL_APPROVE",
                action_by    = approved_by,
                comments     = comments
            )
            lb.workflow_status   = "Approved"
            lb.locked            = True
            lb.approved_by       = approved_by
            lb.final_approved_at = datetime.utcnow()

        lb.updated_by = approved_by
        lb.updated_at = datetime.utcnow()

        db.session.commit()

        return res(
            "Log Book approved successfully",
            {"logBookId": lb.id, "workflowStatus": lb.workflow_status, "currentLevel": lb.current_level},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 7. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_log_book(log_book_id, reback_by=None, comments=None):
    try:

        lb = locked(MachineryLogBook, log_book_id)
        if not lb:
            return res("Log Book not found", [], 404)

        if not lb.workflow_status.startswith("Pending"):
            return res("Log Book not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(lb.project_code, _MODULE, lb.current_level, reback_by)
        if not allowed:
            return res("You are not current approver", [], 403)

        lb.workflow_status    = "Reback"
        lb.locked             = False
        lb.correction_sent_at = datetime.utcnow()
        lb.updated_by         = reback_by
        lb.updated_at         = datetime.utcnow()

        create_history(
            project_code = lb.project_code,
            module_code  = _MODULE,
            record_id    = lb.id,
            level_no     = lb.current_level,
            action       = "REBACK",
            action_by    = reback_by,
            comments     = comments
        )

        db.session.commit()

        return res(
            "Log Book sent for correction",
            {"logBookId": lb.id, "workflowStatus": lb.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 8. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_log_book(log_book_id, rejected_by=None, comments=None):
    try:

        lb = locked(MachineryLogBook, log_book_id)
        if not lb:
            return res("Log Book not found", [], 404)

        if not lb.workflow_status.startswith("Pending"):
            return res("Log Book not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(lb.project_code, _MODULE, lb.current_level, rejected_by)
        if not allowed:
            return res("You are not current approver", [], 403)

        lb.workflow_status = "Rejected"
        lb.locked          = True
        lb.status          = "Inactive"
        lb.rejected_at     = datetime.utcnow()
        lb.rejected_by     = rejected_by
        lb.updated_by      = rejected_by
        lb.updated_at      = datetime.utcnow()

        create_history(
            project_code = lb.project_code,
            module_code  = _MODULE,
            record_id    = lb.id,
            level_no     = lb.current_level,
            action       = "REJECT",
            action_by    = rejected_by,
            comments     = comments
        )

        db.session.commit()

        return res(
            "Log Book rejected",
            {"logBookId": lb.id, "workflowStatus": lb.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 9. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_log_book_history(log_book_id):
    try:

        lb = MachineryLogBook.query.get(log_book_id)
        if not lb:
            return res("Log Book not found", [], 404)

        rows = get_history(_MODULE, lb.id)

        data = []
        for row in rows:
            data.append({
                "id":        row.id,
                "action":    row.action,
                "level":     row.level_no,
                "comments":  row.comments,
                "actionBy":  row.user.username if row.user else None,
                "createdAt": row.created_at.strftime("%Y-%m-%d %H:%M:%S") if row.created_at else None,
            })

        steps = get_approval_steps(
            lb.project_code,
            _MODULE,
            lb,
            rows
        )

        return res("Log Book history fetched", {
            "workflowStatus": lb.workflow_status,
            "currentLevel":   lb.current_level,
            "approvalSteps":  steps,
            "history":        data,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 10. GET PW ORDERS (for party order dropdown)
# ══════════════════════════════════════════════════════════════════

def get_pw_orders_for_log_book(data):
    try:

        project_code = data.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)

        from app.models.ORDER_projectwork import ProjectWorkOrderMaster
        rows = ProjectWorkOrderMaster.query.filter(
            ProjectWorkOrderMaster.project_code    == project_code,
            ProjectWorkOrderMaster.workflow_status == "Approved"
        ).order_by(ProjectWorkOrderMaster.id.desc()).all()

        result = []
        for row in rows:
            result.append({
                "id":        row.id,
                "orderNo":   row.order_no,
                "orderDate": _fmt_date(row.order_date),
                "partyName": row.vendor.ledger_name if row.vendor else None,
            })

        return res("PW Orders fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# LOG BOOK — 11. LAST ENTRY (from when the next log entry may start)
# ══════════════════════════════════════════════════════════════════

def get_log_book_last_entry(log_book_id, project_code, entry_id=None):
    try:

        if not project_code:
            return res("projectCode required", [], 400)

        lb = MachineryLogBook.query.get(log_book_id)
        if not lb or lb.project_code != project_code:
            return res("Log Book not found in this project", [], 404)

        entry = LogBookEntry.query.filter_by(id=entry_id, log_book_id=lb.id).first() if entry_id else None

        return res("Last log entry fetched", {
            "logBookId": lb.id,
            "logBookNo": lb.log_book_no,
            **entry_window(lb.id, entry),
        }, 200)

    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# ENTRY — 1. CREATE
# ══════════════════════════════════════════════════════════════════

def create_log_entry(data, user_id):
    try:

        allowed = is_creator(data.get("projectCode"), _MODULE, user_id)
        if not allowed:
            return res("You are not Log Entry creator", [], 403)

        log_book_id = data.get("logBookId")
        if not log_book_id:
            return res("logBookId required", [], 400)

        lb = lock_log_book(log_book_id)
        if not lb or lb.project_code != data.get("projectCode"):
            db.session.rollback()
            return res("Log Book not found in this project", [], 404)

        running_date = parse_date(data.get("runningDate"), "runningDate")
        start_time   = parse_time(data.get("runningStartTime"), "runningStartTime")
        finish_time  = parse_time(data.get("runningFinishTime"), "runningFinishTime")
        check_order(lb, running_date, start_time, finish_time)

        entry = LogBookEntry(
            log_uid              = generate_log_uid(),
            log_book_id          = lb.id,
            project_code         = lb.project_code,
            running_date         = running_date,
            running_start_time   = start_time,
            running_finish_time  = finish_time,
            project_sub_location = data.get("projectSubLocation"),
            segment_layer        = data.get("segmentLayer"),
            work_monitoring_by   = data.get("workMonitoringBy"),
            operator_name        = data.get("operatorName"),
            workflow_status      = "Draft",
            current_level        = 0,
            locked               = False,
            created_by           = user_id,
        )

        db.session.add(entry)
        db.session.commit()

        return res(
            "Log Entry created",
            {"entryId": entry.id, "logUid": entry.log_uid},
            201
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# ENTRY — 2. LIST
# ══════════════════════════════════════════════════════════════════

def get_log_entry_list(data):
    try:

        if not data.get("projectCode"):
            return res("projectCode required", [], 400)

        query = LogBookEntry.query.filter(
            LogBookEntry.project_code == data.get("projectCode")
        )

        if data.get("logBookId"):
            query = query.filter(LogBookEntry.log_book_id == data.get("logBookId"))

        if data.get("workflowStatus"):
            query = query.filter(LogBookEntry.workflow_status == data.get("workflowStatus"))

        if data.get("search"):
            query = query.filter(LogBookEntry.log_uid.ilike(f"%{data.get('search')}%"))

        # newest running time first (entries without a date last)
        rows = paginate_query(query.options(
            joinedload(LogBookEntry.log_book)
            .joinedload(MachineryLogBook.party_order)
            .joinedload(ProjectWorkOrderMaster.vendor)
        ).order_by(
            LogBookEntry.running_date.is_(None),
            LogBookEntry.running_date.desc(),
            LogBookEntry.running_start_time.desc(),
            LogBookEntry.id.desc(),
        ))[0]

        result = []
        for row in rows:
            period = period_of(row)
            result.append({
                "id":               row.id,
                "createdTs": created_ts(getattr(row, "created_at", None)),
                "logUid":           row.log_uid,
                "logBookId":        row.log_book_id,
                "logBookNo":        row.log_book.log_book_no if row.log_book else None,
                "machineryName":    row.log_book.machinery_name if row.log_book else None,
                "machineryRegNo":   row.log_book.machinery_reg_no if row.log_book else None,
                "partyName":        row.log_book.party_order.vendor.ledger_name if row.log_book and row.log_book.party_order and row.log_book.party_order.vendor else None,
                "runningDate":      _fmt_date(row.running_date),
                "runningStartTime": _fmt_time(row.running_start_time),
                "runningFinishTime":_fmt_time(row.running_finish_time),
                "runningTill":      fmt_at(period[1]) if period and row.running_finish_time else None,
                "runningMinutes":   running_minutes(row),
                "operatorName":     row.operator_name,
                "workflowStatus":   row.workflow_status,
            })

        return res("Log Entry list fetched", result, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# ENTRY — 3. DETAILS
# ══════════════════════════════════════════════════════════════════

def get_log_entry_details(entry_id):
    try:

        entry = LogBookEntry.query.get(entry_id)
        if not entry:
            return res("Log Entry not found", [], 404)

        lb = entry.log_book

        data = {
            "id":                  entry.id,
            "logUid":              entry.log_uid,
            "logBookId":           entry.log_book_id,
            "logBookNo":           lb.log_book_no              if lb else None,
            "partyOrderId":        lb.party_order_id           if lb else None,
            "partyOrderNo":        lb.party_order.order_no     if lb and lb.party_order else None,
            "partyName":           lb.party_order.vendor.ledger_name if lb and lb.party_order and lb.party_order.vendor else None,
            "machineryName":       lb.machinery_name           if lb else None,
            "machineryRegNo":      lb.machinery_reg_no         if lb else None,
            "projectCode":         entry.project_code,
            "runningDate":         _fmt_date(entry.running_date),
            "runningStartTime":    _fmt_time(entry.running_start_time),
            "runningFinishTime":   _fmt_time(entry.running_finish_time),
            "projectSubLocation":  entry.project_sub_location,
            "segmentLayer":        entry.segment_layer,
            "workMonitoringBy":    entry.work_monitoring_by,
            "operatorName":        entry.operator_name,
            "workflowStatus":      entry.workflow_status,
            "currentLevel":        entry.current_level,
            "locked":              entry.locked,
            **_audit(entry),
        }

        return res("Log Entry details fetched", data, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# ENTRY — 4. EDIT
# ══════════════════════════════════════════════════════════════════

def edit_log_entry(entry_id, data, user_id):
    try:

        entry = locked(LogBookEntry, entry_id)
        if not entry:
            return res("Log Entry not found", [], 404)

        if entry.locked:
            return res("Log Entry cannot be edited", [], 400)

        if entry.workflow_status not in ["Draft", "Reback"]:
            return res("Only Draft or Reback entries can be edited", [], 400)

        allowed = is_creator(entry.project_code, _MODULE, user_id)
        if not allowed:
            return res("You are not Log Entry creator", [], 403)

        lb = lock_log_book(data.get("logBookId") or entry.log_book_id)
        if not lb or lb.project_code != entry.project_code:
            db.session.rollback()
            return res("Log Book not found in this project", [], 404)

        running_date = parse_date(data.get("runningDate"), "runningDate") or entry.running_date
        start_time   = parse_time(data.get("runningStartTime"), "runningStartTime") or entry.running_start_time
        finish_time  = parse_time(data.get("runningFinishTime"), "runningFinishTime") or entry.running_finish_time
        # moved to another log book: it has no place there yet, so it goes after the last entry
        check_order(lb, running_date, start_time, finish_time,
                    entry=entry if entry.log_book_id == lb.id else None)

        entry.log_book_id         = lb.id
        entry.running_date        = running_date
        entry.running_start_time  = start_time
        entry.running_finish_time = finish_time
        if data.get("projectSubLocation"):
            entry.project_sub_location = data.get("projectSubLocation")
        if data.get("segmentLayer"):
            entry.segment_layer = data.get("segmentLayer")
        if data.get("workMonitoringBy"):
            entry.work_monitoring_by = data.get("workMonitoringBy")
        if data.get("operatorName"):
            entry.operator_name = data.get("operatorName")

        if entry.workflow_status == "Reback":
            entry.correction_sent_at = None

        entry.updated_by = user_id
        entry.updated_at = datetime.utcnow()

        db.session.commit()

        return res(
            "Log Entry updated successfully",
            {"entryId": entry.id, "logUid": entry.log_uid},
            200
        )

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# ENTRY — 5. SUBMIT
# ══════════════════════════════════════════════════════════════════

def submit_log_entry(entry_id, submitted_by=None):
    try:

        entry = locked(LogBookEntry, entry_id)
        if not entry:
            return res("Log Entry not found", [], 404)

        if entry.workflow_status not in ["Draft", "Reback"]:
            return res("Log Entry already submitted", [], 400)

        check_order(lock_log_book(entry.log_book_id), entry.running_date,
                    entry.running_start_time, entry.running_finish_time, entry=entry)

        if entry.workflow_status == "Reback":
            entry.current_level = 0

        first_level = get_first_approver(entry.project_code, _MODULE)

        if not first_level:
            entry.workflow_status   = "Approved"
            entry.locked            = True
            entry.approved_by       = submitted_by
            entry.submitted_at      = datetime.utcnow()
            entry.final_approved_at = datetime.utcnow()
        else:
            entry.workflow_status = f"Pending_L{first_level.level_no}"
            entry.current_level   = first_level.level_no
            entry.locked          = True
            entry.submitted_at    = datetime.utcnow()

        create_history(
            project_code = entry.project_code,
            module_code  = _ENTRY_HISTORY,
            record_id    = entry.id,
            level_no     = entry.current_level,
            action       = "SUBMIT",
            action_by    = submitted_by
        )

        entry.submitted_by = submitted_by
        entry.updated_by   = submitted_by
        entry.updated_at   = datetime.utcnow()

        db.session.commit()

        return res(
            "Log Entry submitted successfully",
            {"entryId": entry.id, "logUid": entry.log_uid, "workflowStatus": entry.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# ENTRY — 6. APPROVE
# ══════════════════════════════════════════════════════════════════

def approve_log_entry(entry_id, approved_by=None, comments=None):
    try:

        entry = locked(LogBookEntry, entry_id)
        if not entry:
            return res("Log Entry not found", [], 404)

        if not entry.workflow_status.startswith("Pending"):
            return res("Log Entry not pending", [], 400)

        allowed = is_current_approver(entry.project_code, _MODULE, entry.current_level, approved_by)
        if not allowed:
            return res("You are not current approver", [], 403)

        gap = get_gap_level(entry.project_code, _MODULE, entry.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        next_level = get_next_approver(entry.project_code, _MODULE, entry.current_level)

        if next_level:
            create_history(
                project_code = entry.project_code,
                module_code  = _ENTRY_HISTORY,
                record_id    = entry.id,
                level_no     = entry.current_level,
                action       = "APPROVE",
                action_by    = approved_by,
                comments     = comments
            )
            entry.current_level   = next_level.level_no
            entry.workflow_status = f"Pending_L{next_level.level_no}"
        else:
            create_history(
                project_code = entry.project_code,
                module_code  = _ENTRY_HISTORY,
                record_id    = entry.id,
                level_no     = entry.current_level,
                action       = "FINAL_APPROVE",
                action_by    = approved_by,
                comments     = comments
            )
            entry.workflow_status   = "Approved"
            entry.locked            = True
            entry.approved_by       = approved_by
            entry.final_approved_at = datetime.utcnow()

        entry.updated_by = approved_by
        entry.updated_at = datetime.utcnow()

        db.session.commit()

        return res(
            "Log Entry approved successfully",
            {"entryId": entry.id, "workflowStatus": entry.workflow_status, "currentLevel": entry.current_level},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# ENTRY — 7. REBACK
# ══════════════════════════════════════════════════════════════════

def reback_log_entry(entry_id, reback_by=None, comments=None):
    try:

        entry = locked(LogBookEntry, entry_id)
        if not entry:
            return res("Log Entry not found", [], 404)

        if not entry.workflow_status.startswith("Pending"):
            return res("Log Entry not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(entry.project_code, _MODULE, entry.current_level, reback_by)
        if not allowed:
            return res("You are not current approver", [], 403)

        entry.workflow_status    = "Reback"
        entry.locked             = False
        entry.correction_sent_at = datetime.utcnow()
        entry.updated_by         = reback_by
        entry.updated_at         = datetime.utcnow()

        create_history(
            project_code = entry.project_code,
            module_code  = _ENTRY_HISTORY,
            record_id    = entry.id,
            level_no     = entry.current_level,
            action       = "REBACK",
            action_by    = reback_by,
            comments     = comments
        )

        db.session.commit()

        return res(
            "Log Entry sent for correction",
            {"entryId": entry.id, "workflowStatus": entry.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# ENTRY — 8. REJECT
# ══════════════════════════════════════════════════════════════════

def reject_log_entry(entry_id, rejected_by=None, comments=None):
    try:

        entry = locked(LogBookEntry, entry_id)
        if not entry:
            return res("Log Entry not found", [], 404)

        if not entry.workflow_status.startswith("Pending"):
            return res("Log Entry not pending", [], 400)

        if not comments:
            return res("Comments required", [], 400)

        allowed = is_current_approver(entry.project_code, _MODULE, entry.current_level, rejected_by)
        if not allowed:
            return res("You are not current approver", [], 403)

        entry.workflow_status = "Rejected"
        entry.locked          = True
        entry.status          = "Inactive"
        entry.rejected_at     = datetime.utcnow()
        entry.rejected_by     = rejected_by
        entry.updated_by      = rejected_by
        entry.updated_at      = datetime.utcnow()

        create_history(
            project_code = entry.project_code,
            module_code  = _ENTRY_HISTORY,
            record_id    = entry.id,
            level_no     = entry.current_level,
            action       = "REJECT",
            action_by    = rejected_by,
            comments     = comments
        )

        db.session.commit()

        return res(
            "Log Entry rejected",
            {"entryId": entry.id, "workflowStatus": entry.workflow_status},
            200
        )

    except SQLAlchemyError as e:
        db.session.rollback()
        return res(str(e), [], 500)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# ENTRY — 9. HISTORY
# ══════════════════════════════════════════════════════════════════

def get_log_entry_history(entry_id):
    try:

        entry = LogBookEntry.query.get(entry_id)
        if not entry:
            return res("Log Entry not found", [], 404)

        rows = get_history(_ENTRY_HISTORY, entry.id)

        data = []
        for row in rows:
            data.append({
                "id":        row.id,
                "action":    row.action,
                "level":     row.level_no,
                "comments":  row.comments,
                "actionBy":  row.user.username if row.user else None,
                "createdAt": row.created_at.strftime("%Y-%m-%d %H:%M:%S") if row.created_at else None,
            })

        steps = get_approval_steps(
            entry.project_code,
            _MODULE,
            entry,
            rows
        )

        return res("Log Entry history fetched", {
            "workflowStatus": entry.workflow_status,
            "currentLevel":   entry.current_level,
            "approvalSteps":  steps,
            "history":        data,
        }, 200)

    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def get_log_book_my_approval_status(log_book_id, user_id):
    try:
        lb = MachineryLogBook.query.get(log_book_id)
        if not lb:
            return res("Log Book not found", [], 404)
        data = get_my_approval_status(lb.project_code, _MODULE, lb, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)


def get_log_entry_my_approval_status(entry_id, user_id):
    try:
        entry = LogBookEntry.query.get(entry_id)
        if not entry:
            return res("Log Entry not found", [], 404)
        data = get_my_approval_status(entry.project_code, _MODULE, entry, user_id)
        return res("Approval status", data, 200)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), [], 400)
    except Exception as e:
        return res(str(e), [], 500)
