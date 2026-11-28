"""Gang Mobilization register: planned vs deployed manpower per gang and site.

The list returns raw rows; the page works out shortfall, fill %, overdue and the
per-site / per-status totals so they follow its filters without another call.
"""
from datetime import datetime

from app.extensions import db
from app.response import res
from app.models.gang_tracker import (
    GangMobilization, MOBILIZATION_STATUSES, auto_mobilization_status,
)
from .thread_service import _parse_date, _resolve_person


def _int(v, field):
    if v in (None, ""):
        return 0
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a number")
    if n < 0:
        raise ValueError(f"{field} cannot be negative")
    return n


def _clean(v, n=None):
    s = " ".join(str(v).split()) if v not in (None, "") else None
    return s[:n] if s and n else s


def list_mobilizations(params):
    q = GangMobilization.query
    for key, col in (("site", GangMobilization.site), ("trade", GangMobilization.trade),
                     ("status", GangMobilization.status)):
        v = (params.get(key) or "").strip()
        if v:
            q = q.filter(col == v)
    search = (params.get("search") or "").strip()
    if search:
        like = f"%{search}%"
        q = q.filter(db.or_(GangMobilization.gang_code.ilike(like), GangMobilization.site.ilike(like),
                            GangMobilization.trade.ilike(like), GangMobilization.contractor.ilike(like),
                            GangMobilization.remarks.ilike(like)))
    rows = q.order_by(GangMobilization.planned_report_date.asc().nullslast(), GangMobilization.id).all()
    return res("ok", [r.to_dict() for r in rows])


def get_mobilization(mid):
    m = db.session.get(GangMobilization, mid)
    if not m:
        return res("Gang mobilization not found", {}, 404)
    return res("ok", m.to_dict())


def _apply(m, data, user_id):
    if "gangCode" in data:
        m.gang_code = _clean(data.get("gangCode"), 40)
    if "leader" in data:
        m.leader = _resolve_person(data.get("leader"), user_id=user_id)
    for key, attr, n in (("trade", "trade", 100), ("contractor", "contractor", 200),
                         ("site", "site", 200), ("originState", "origin_state", 100)):
        if key in data:
            setattr(m, attr, _clean(data.get(key), n))
    if "remarks" in data:
        m.remarks = (data.get("remarks") or "").strip() or None
    if "planned" in data:
        m.planned = _int(data.get("planned"), "Planned manpower")
    if "actual" in data:
        m.actual = _int(data.get("actual"), "Deployed manpower")
    if "plannedReportDate" in data:
        m.planned_report_date = _parse_date(data.get("plannedReportDate"))
    if "actualReportDate" in data:
        m.actual_report_date = _parse_date(data.get("actualReportDate"))

    if not m.planned:
        raise ValueError("Planned manpower is required")
    if not m.site:
        raise ValueError("Site is required")

    # "Auto" (or blank) derives the status from the numbers; In Transit is only ever set by hand.
    # Leaving "status" out of an update keeps the current one.
    status = (data.get("status") or "").strip()
    if status and status != "Auto":
        if status not in MOBILIZATION_STATUSES:
            raise ValueError(f"Status must be one of: {', '.join(MOBILIZATION_STATUSES)}")
        m.status = status
    elif "status" in data or not m.status:
        m.status = auto_mobilization_status(m.planned, m.actual, m.planned_report_date)


def create_mobilization(data, user_id=None):
    m = GangMobilization(created_by=int(user_id) if user_id else None)
    try:
        _apply(m, data, user_id)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    db.session.add(m)
    db.session.commit()
    return res("Gang mobilization added", m.to_dict(), 201)


def update_mobilization(mid, data, user_id=None):
    m = db.session.get(GangMobilization, mid)
    if not m:
        return res("Gang mobilization not found", {}, 404)
    try:
        _apply(m, data, user_id)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    m.updated_at = datetime.utcnow()
    db.session.commit()
    return res("Gang mobilization updated", m.to_dict())


def delete_mobilization(mid):
    m = db.session.get(GangMobilization, mid)
    if not m:
        return res("Gang mobilization not found", {}, 404)
    db.session.delete(m)
    db.session.commit()
    return res("Gang mobilization deleted", {})


def mobilization_options():
    """Distinct sites / trades / contractors / states used so far, for the form's suggestions."""
    def distinct(col):
        return sorted({r[0] for r in db.session.query(col).filter(col.isnot(None)).distinct().all() if r[0]})
    return res("ok", {
        "statuses": list(MOBILIZATION_STATUSES),
        "sites": distinct(GangMobilization.site),
        "trades": distinct(GangMobilization.trade),
        "contractors": distinct(GangMobilization.contractor),
        "states": distinct(GangMobilization.origin_state),
    })
