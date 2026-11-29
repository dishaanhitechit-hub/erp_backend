"""Mobilization requirements: what a site needs — skill, manpower, by when.

Gangs are assigned against a requirement afterwards (gang_mobilizations.requirement_id);
each requirement reports how much of it the assigned gangs cover and have deployed.
Every change is kept in mob_requirement_history with an optional reason.
"""
from datetime import datetime

from app.extensions import db
from app.response import res
from app.models.gang_tracker import GangMobilization, GangThread, MobRequirement, MobRequirementHistory
from .thread_service import _parse_date


def _clean(v, n=None):
    s = " ".join(str(v).split()) if v not in (None, "") else None
    return s[:n] if s and n else s


def _int(v, field):
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a number")
    if n <= 0:
        raise ValueError(f"{field} must be more than 0")
    return n


_TRACKED = (("site", "Site"), ("skill", "Skill"), ("required", "Manpower"), ("required_by", "Required by"),
            ("remarks", "Remarks"))


def _snapshot(r):
    out = {}
    for attr, label in _TRACKED:
        v = getattr(r, attr)
        out[label] = v.isoformat() if hasattr(v, "isoformat") else v
    return out


def _log(r, action, before, note, user_id):
    after = _snapshot(r)
    changes = {k: [before.get(k), v] for k, v in after.items() if before.get(k) != v}
    note = (note or "").strip() or None
    if action == "updated" and not changes and not note:
        return
    r.history.append(MobRequirementHistory(action=action, changes=changes, note=note,
                                           changed_by=int(user_id) if user_id else None))


def _apply(r, data):
    if "site" in data:
        r.site = _clean(data.get("site"), 200)
    if "skill" in data:
        r.skill = _clean(data.get("skill"), 100)
    if "required" in data:
        r.required = _int(data.get("required"), "Manpower")
    if "requiredBy" in data:
        r.required_by = _parse_date(data.get("requiredBy"))
    if "remarks" in data:
        r.remarks = (data.get("remarks") or "").strip() or None
    if not r.site:
        raise ValueError("Site is required")
    if not r.skill:
        raise ValueError("Skill is required")
    if not r.required:
        raise ValueError("Manpower is required")


def list_requirements(params):
    q = MobRequirement.query
    for key, col in (("site", MobRequirement.site), ("skill", MobRequirement.skill)):
        v = (params.get(key) or "").strip()
        if v:
            q = q.filter(col == v)
    rows = [r.to_dict() for r in q.order_by(MobRequirement.required_by.asc().nullslast(), MobRequirement.id).all()]
    if (params.get("open") or "") in ("1", "true"):
        rows = [r for r in rows if r["unassigned"] > 0]
    return res("ok", rows)


def get_requirement(rid):
    r = db.session.get(MobRequirement, rid)
    if not r:
        return res("Requirement not found", {}, 404)
    return res("ok", {**r.to_dict(), "history": [h.to_dict() for h in r.history]})


def create_requirements(data, user_id=None):
    """Site + one line per skill: lines = [{skill, required, requiredBy}]."""
    lines = data.get("lines") or [{"skill": data.get("skill"), "required": data.get("required"),
                                   "requiredBy": data.get("requiredBy")}]
    lines = [l for l in lines if l and (_clean(l.get("skill")) or l.get("required"))]
    if not lines:
        return res("Add at least one skill with its manpower", {}, 400)
    thread = None
    if data.get("threadId"):
        thread = db.session.get(GangThread, int(data["threadId"]))
    made = []
    try:
        for i, line in enumerate(lines, 1):
            r = MobRequirement(created_by=int(user_id) if user_id else None, thread=thread)
            try:
                _apply(r, {"site": data.get("site"), "remarks": data.get("remarks"),
                           "skill": line.get("skill"), "required": line.get("required"),
                           "requiredBy": line.get("requiredBy") or data.get("requiredBy")})
            except ValueError as e:
                raise ValueError(f"Line {i}: {e}" if len(lines) > 1 else str(e))
            _log(r, "created", {}, None, user_id)
            db.session.add(r)
            db.session.flush()
            made.append(r)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    db.session.commit()
    return res(f"Requirement added for {len(made)} skill{'s' if len(made) != 1 else ''}",
               [r.to_dict() for r in made], 201)


def update_requirement(rid, data, user_id=None):
    r = db.session.get(MobRequirement, rid)
    if not r:
        return res("Requirement not found", {}, 404)
    before = _snapshot(r)
    try:
        _apply(r, data)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    # gangs assigned to it follow its site and skill
    for m in r.gangs:
        m.site, m.skill = r.site, r.skill
    _log(r, "updated", before, data.get("changeNote"), user_id)
    r.updated_at = datetime.utcnow()
    db.session.commit()
    return res("Requirement updated", r.to_dict())


def delete_requirement(rid):
    r = db.session.get(MobRequirement, rid)
    if not r:
        return res("Requirement not found", {}, 404)
    used = GangMobilization.query.filter_by(requirement_id=rid).count()
    if used:
        return res(f"{r.code} has {used} gang{'s' if used != 1 else ''} assigned. Remove those first.", {}, 400)
    db.session.delete(r)
    db.session.commit()
    return res("Requirement deleted", {})
