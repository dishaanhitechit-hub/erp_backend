"""Mobilization requirements: what a site needs — one requirement (site, required-by date) with
many skill lines (skill, manpower).

Requirements are made only here (the central list on Gang Mobilization). Gangs are mobilised
separately — from a conversation or the page — with a site and skill; a gang at the same site
in the same skill counts towards the requirement (see allocate()).
Every change is kept in mob_requirement_history with an optional reason.
"""
from datetime import date, datetime

from app.extensions import db
from app.response import res
from app.models.gang_tracker import (
    GangMobilization, GangThread, MobRequirement, MobRequirementHistory, MobRequirementSet,
)
from .thread_service import _parse_date
from app.models.gang_tracker import canonical_trade, known_trades, trade_key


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


def _snapshot(rs):
    """Header fields plus one entry per skill line, so the history reads "Mason: 20 → 24"."""
    out = {"Site": rs.site, "Required by": rs.required_by.isoformat() if rs.required_by else None, "Remarks": rs.remarks}
    for l in rs.lines:
        out[l.skill] = l.required
    return out


def _log(rs, action, before, note, user_id):
    after = _snapshot(rs)
    keys = list(after) + [k for k in before if k not in after]
    changes = {k: [before.get(k), after.get(k)] for k in keys if before.get(k) != after.get(k)}
    note = (note or "").strip() or None
    if action == "updated" and not changes and not note:
        return
    rs.history.append(MobRequirementHistory(action=action, changes=changes, note=note,
                                            changed_by=int(user_id) if user_id else None))


def _key(site, skill):
    return ((site or "").strip().lower(), (skill or "").strip().lower())


def allocate(reqs=None):
    """requirement id → {assigned, deployed, gangs}. Gang lines are matched to requirements by
    site + skill; when one site has several requirements for a skill, the gangs fill them in
    order of required-by date (earliest first), and any extra stays with the last one."""
    reqs = reqs if reqs is not None else MobRequirement.query.all()
    groups = {}
    for r in reqs:
        groups.setdefault(_key(r.site, r.skill), []).append(r)
    if not groups:
        return {}
    mobs = {}
    for m in GangMobilization.query.all():
        mobs.setdefault(_key(m.site, m.skill), []).append(m)
    out = {}
    for key, rs in groups.items():
        rs.sort(key=lambda r: (r.required_by or date.max, r.id))
        lines = mobs.get(key, [])
        assigned_pool = sum(m.planned or 0 for m in lines)
        deployed_pool = sum(m.actual or 0 for m in lines)
        gangs = [{"id": m.id, "gangId": m.code, "gangLeader": m.gang.leader_name if m.gang else None,
                  "planned": m.planned or 0, "actual": m.actual or 0, "status": m.status} for m in lines]
        for i, r in enumerate(rs):
            last = i == len(rs) - 1
            need = r.required or 0
            a = assigned_pool if last else min(need, assigned_pool)
            d = deployed_pool if last else min(need, deployed_pool)
            assigned_pool -= a
            deployed_pool -= d
            out[r.id] = {"assigned": a, "deployed": d, "gangs": gangs}
    return out


def _apply(rs, data, user_id=None):
    """Header (site, requiredBy, remarks) + lines [{id?, skill, required}]: a line with an id is
    updated, one without is added, and a line left out is removed."""
    if "site" in data:
        rs.site = _clean(data.get("site"), 200)
    if "requiredBy" in data:
        rs.required_by = _parse_date(data.get("requiredBy"))
    if "remarks" in data:
        rs.remarks = (data.get("remarks") or "").strip() or None
    if not rs.site:
        raise ValueError("Site is required")
    if "lines" in data:
        raw = [l for l in (data.get("lines") or []) if l and (_clean(l.get("skill")) or l.get("required"))]
        if not raw:
            raise ValueError("Add at least one skill with its manpower")
        by_id = {l.id: l for l in rs.lines}
        keep, seen = [], set()
        known = known_trades()
        for i, l in enumerate(raw, 1):
            skill = canonical_trade(l.get("skill"), known)
            if not skill:
                raise ValueError(f"Line {i}: skill is required")
            if trade_key(skill) in seen:
                raise ValueError(f"{skill} is listed twice — put its manpower on one line")
            seen.add(trade_key(skill))
            try:
                required = _int(l.get("required"), "Manpower")
            except ValueError as e:
                raise ValueError(f"{skill}: {e}")
            line = by_id.get(int(l["id"])) if l.get("id") else None
            if line is None:
                line = MobRequirement(created_by=int(user_id) if user_id else None)
                rs.lines.append(line)
            line.skill, line.required = skill, required
            keep.append(line)
        for l in list(rs.lines):
            if l not in keep:
                rs.lines.remove(l)
    # lines carry the header's site and date too: gangs are matched to them by site + skill
    for l in rs.lines:
        l.site, l.required_by, l.thread_id = rs.site, rs.required_by, rs.thread_id


def _out(rs):
    return rs.to_dict(allocate())


def list_requirements(params):
    q = MobRequirementSet.query
    site = (params.get("site") or "").strip()
    if site:
        q = q.filter(MobRequirementSet.site == site)
    alloc = allocate()
    rows = [r.to_dict(alloc) for r in q.order_by(MobRequirementSet.required_by.asc().nullslast(), MobRequirementSet.id).all()]
    skill = (params.get("skill") or "").strip().lower()
    if skill:
        rows = [r for r in rows if any(s.lower() == skill for s in r["skills"])]
    if (params.get("open") or "") in ("1", "true"):
        rows = [r for r in rows if r["unassigned"] > 0]
    return res("ok", rows)


def get_requirement(sid):
    rs = db.session.get(MobRequirementSet, sid)
    if not rs:
        return res("Requirement not found", {}, 404)
    return res("ok", {**_out(rs), "history": [h.to_dict() for h in rs.history]})


def create_requirements(data, user_id=None):
    """One requirement: site, requiredBy, remarks, lines = [{skill, required}]."""
    rs = MobRequirementSet(created_by=int(user_id) if user_id else None)
    if data.get("threadId"):
        rs.thread = db.session.get(GangThread, int(data["threadId"]))
    try:
        _apply(rs, {**data, "lines": data.get("lines") or []}, user_id)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    db.session.add(rs)
    db.session.flush()
    _log(rs, "created", {}, None, user_id)
    db.session.commit()
    n = len(rs.lines)
    return res(f"Requirement {rs.code} added with {n} skill{'s' if n != 1 else ''}", _out(rs), 201)


def update_requirement(sid, data, user_id=None):
    rs = db.session.get(MobRequirementSet, sid)
    if not rs:
        return res("Requirement not found", {}, 404)
    before = _snapshot(rs)
    try:
        _apply(rs, data, user_id)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    _log(rs, "updated", before, data.get("changeNote"), user_id)
    rs.updated_at = datetime.utcnow()
    db.session.commit()
    return res("Requirement updated", _out(rs))


def delete_requirement(sid):
    rs = db.session.get(MobRequirementSet, sid)
    if not rs:
        return res("Requirement not found", {}, 404)
    ids = [l.id for l in rs.lines]
    if ids:   # gangs are matched by site + skill, so they simply stop counting towards it
        GangMobilization.query.filter(GangMobilization.requirement_id.in_(ids)).update(
            {"requirement_id": None}, synchronize_session=False)
    db.session.delete(rs)
    db.session.commit()
    return res("Requirement deleted", {})
