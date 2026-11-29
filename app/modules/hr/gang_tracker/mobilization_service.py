"""Gang Mobilization register: planned vs deployed manpower per gang and site.

The list returns raw rows; the page works out shortfall, fill %, overdue and the
per-site / per-status totals so they follow its filters without another call.
"""
from datetime import datetime

from app.extensions import db
from app.response import res
from app.models.gang_tracker import (
    GangMember, GangMobilization, GangMobilizationHistory, GangThread, LabourGang, MobRequirement, MOBILIZATION_STATUSES,
    auto_mobilization_status,
)
from .thread_service import _parse_date
from .gang_service import apply_gang_fields, resolve_gang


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
    q = GangMobilization.query.outerjoin(LabourGang, GangMobilization.gang_id == LabourGang.id)
    skill_col = db.func.coalesce(GangMobilization.skill, LabourGang.trade)
    for key, col in (("site", GangMobilization.site), ("trade", LabourGang.trade), ("skill", skill_col),
                     ("status", GangMobilization.status)):
        v = (params.get(key) or "").strip()
        if v:
            q = q.filter(col == v)
    gang_id = (params.get("gangId") or "").strip()
    if gang_id.isdigit():
        q = q.filter(GangMobilization.gang_id == int(gang_id))
    search = (params.get("search") or "").strip()
    if search:
        like = f"%{search}%"
        q = q.filter(db.or_(LabourGang.code.ilike(like), LabourGang.leader_name.ilike(like),
                            GangMobilization.site.ilike(like), LabourGang.trade.ilike(like),
                            LabourGang.contractor.ilike(like), GangMobilization.remarks.ilike(like)))
    rows = q.order_by(GangMobilization.planned_report_date.asc().nullslast(), GangMobilization.id).all()
    return res("ok", [r.to_dict() for r in rows])


def get_mobilization(mid):
    m = db.session.get(GangMobilization, mid)
    if not m:
        return res("Gang mobilization not found", {}, 404)
    return res("ok", {**m.to_dict(), "history": [h.to_dict() for h in m.history]})


def _apply(m, data, user_id):
    # The gang: an existing one by id, or a leader name — a name with no gang yet becomes a new gang.
    details = {k: data.get(k) for k in ("gangCode", "leaderPhone", "trade", "contractor", "originState")
               if k in data}
    if "gang" in data or not m.gang:
        m.gang = resolve_gang(data.get("gang"), details, user_id=user_id)
    elif details:
        apply_gang_fields(m.gang, {k: v for k, v in details.items() if v not in (None, "")})
    if "requirementId" in data:
        rid = data.get("requirementId")
        if rid:
            req = db.session.get(MobRequirement, int(rid))
            if not req:
                raise ValueError("Requirement not found")
            m.requirement = req
        else:
            m.requirement = None
    if "site" in data:
        m.site = _clean(data.get("site"), 200)
    if m.requirement:   # a gang on a requirement works at its site, in its skill
        m.site, m.skill = m.requirement.site, m.requirement.skill
    if data.get("threadId"):
        t = db.session.get(GangThread, int(data["threadId"]))
        if not t:
            raise ValueError("Conversation not found")
        m.thread = t
    if "skill" in data and not m.requirement:
        m.skill = _clean(data.get("skill"), 100)
    if not m.skill and m.gang:
        m.skill = m.gang.trade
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
    if m.gang.strength is None:
        m.gang.strength = m.planned   # a new gang's usual headcount starts as what was first planned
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


# fields whose changes go into the requirement history
_TRACKED = (("requirement_id", "Requirement"), ("site", "Site"), ("skill", "Skill"), ("planned", "Planned"), ("actual", "Deployed"),
            ("planned_report_date", "Planned reporting"), ("actual_report_date", "Actual reporting"),
            ("status", "Status"), ("gang_id", "Gang"))


def _snapshot(m):
    out = {}
    for attr, label in _TRACKED:
        v = getattr(m, attr)
        if attr == "gang_id":
            v = m.gang.display_code if m.gang else None
        elif attr == "requirement_id":
            v = f"R-{v:03d}" if v else None
        elif hasattr(v, "isoformat"):
            v = v.isoformat()
        out[label] = v
    return out


def _log(m, action, before, data, user_id):
    after = _snapshot(m)
    changes = {k: [before.get(k), v] for k, v in after.items() if before.get(k) != v}
    note = (data.get("changeNote") or "").strip() or None
    if action == "updated" and not changes and not note:
        return
    m.history.append(GangMobilizationHistory(action=action, changes=changes, note=note,
                                             changed_by=int(user_id) if user_id else None))


def create_mobilization(data, user_id=None):
    """One requirement, or a skill-wise one: `lines` = [{skill, planned, actual}] makes one row per
    skill for the same gang, site and dates, saved together."""
    lines = data.get("lines")
    if lines:
        lines = [l for l in lines if l and (str(l.get("skill") or "").strip() or l.get("planned"))]
        if not lines:
            return res("Add at least one skill with its planned manpower", {}, 400)
        made = []
        try:
            for i, line in enumerate(lines, 1):
                body = {**{k: v for k, v in data.items() if k != "lines"},
                        "skill": line.get("skill"), "planned": line.get("planned"), "actual": line.get("actual")}
                if not str(body["skill"] or "").strip():
                    raise ValueError(f"Skill is missing on line {i}")
                m = GangMobilization(created_by=int(user_id) if user_id else None)
                _apply(m, body, user_id)
                _log(m, "created", {}, body, user_id)
                db.session.add(m)
                db.session.flush()
                made.append(m)
        except ValueError as e:
            db.session.rollback()
            return res(str(e), {}, 400)
        db.session.commit()
        return res(f"Requirement added for {len(made)} skill{'s' if len(made) != 1 else ''}",
                   [m.to_dict() for m in made], 201)

    m = GangMobilization(created_by=int(user_id) if user_id else None)
    try:
        _apply(m, data, user_id)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    _log(m, "created", {}, data, user_id)
    db.session.add(m)
    db.session.commit()
    return res("Gang mobilization added", m.to_dict(), 201)


def update_mobilization(mid, data, user_id=None):
    m = db.session.get(GangMobilization, mid)
    if not m:
        return res("Gang mobilization not found", {}, 404)
    before = _snapshot(m)
    try:
        _apply(m, data, user_id)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    _log(m, "updated", before, data, user_id)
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
    gangs = LabourGang.query.order_by(LabourGang.code, LabourGang.id).all()
    return res("ok", {
        "statuses": list(MOBILIZATION_STATUSES),
        "sites": distinct(GangMobilization.site),
        "trades": distinct(LabourGang.trade),
        "skills": sorted(set(distinct(GangMobilization.skill)) | set(distinct(LabourGang.trade))
                         | set(distinct(GangMember.skill))),
        "contractors": distinct(LabourGang.contractor),
        "states": distinct(LabourGang.origin_state),
        "gangs": [{**g.mini(), "status": g.status} for g in gangs],
    })
