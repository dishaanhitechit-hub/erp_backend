"""Gang master (labour_gangs): one gang under its leader, reused across mobilizations.

Every gang leader is a Gang Tracker member (labour_gangs.member_id). Typing a leader name
that has no gang yet creates the gang, and the member too if the name is new (see resolve_gang).
"""
from datetime import datetime

from app.extensions import db
from app.utils.pagination import paginate_query
from app.response import res
from app.models.gang_tracker import LabourGang, GangMember, GangMobilization, GANG_STATUSES, canonical_trade


def _clean(v, n=None):
    s = " ".join(str(v).split()) if v not in (None, "") else None
    return s[:n] if s and n else s


def _int_or_none(v, field):
    if v in (None, ""):
        return None
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        raise ValueError(f"{field} must be a number")
    if n < 0:
        raise ValueError(f"{field} cannot be negative")
    return n


def _code_taken(code, exclude_id=None):
    q = LabourGang.query.filter(db.func.lower(LabourGang.code) == code.lower())
    if exclude_id:
        q = q.filter(LabourGang.id != exclude_id)
    return db.session.query(q.exists()).scalar()


def _ensure_code(g):
    """Give a gang without a code the next free G-nnn."""
    if g.code:
        return
    db.session.flush()
    code, n = f"G-{g.id:03d}", 1
    while _code_taken(code, g.id):
        n += 1
        code = f"G-{g.id:03d}-{n}"
    g.code = code


def apply_gang_fields(g, data, partial=True):
    """Copy gang fields from a payload. With partial=True only keys present are touched."""
    def has(k):
        return k in data if partial else True

    if has("gangCode"):
        code = _clean(data.get("gangCode"), 40)
        if code and _code_taken(code, g.id):
            raise ValueError(f"Gang code {code} is already used by another gang")
        if code:
            g.code = code
    if has("leaderName"):
        name = _clean(data.get("leaderName"), 200)
        if name:
            g.leader_name = name
    for key, attr, n in (("leaderPhone", "leader_phone", 20),
                         ("contractor", "contractor", 200), ("originState", "origin_state", 100)):
        if has(key):
            setattr(g, attr, _clean(data.get(key), n))
    if has("trade"):
        g.trade = canonical_trade(data.get("trade"))
    if has("strength"):
        g.strength = _int_or_none(data.get("strength"), "Gang strength")
    if has("status"):
        st = (data.get("status") or "Active").strip()
        if st not in GANG_STATUSES:
            raise ValueError(f"Status must be one of: {', '.join(GANG_STATUSES)}")
        g.status = st
    if has("remarks"):
        g.remarks = (data.get("remarks") or "").strip() or None
    if not g.leader_name:
        raise ValueError("Gang leader name is required")


def link_member(g, user_id=None, member=None):
    """Tie the gang to its leader's Gang Tracker member, registering the leader if new."""
    if member is None and g.member_id:
        return
    if member is None:
        from .thread_service import _resolve_person
        member = _resolve_person({"name": g.leader_name, "mobile": g.leader_phone, "skill": g.trade}, user_id=user_id)
    g.member = member
    if member and not g.leader_phone and member.mobile:
        g.leader_phone = member.mobile


def resolve_gang(raw, details, user_id=None):
    """Gang for a mobilization: an existing id, else the gang already under that leader name,
    else a brand-new gang. `details` (trade, contractor, phone…) are written onto the gang."""
    if isinstance(raw, (int, str)) and str(raw).isdigit():
        raw = {"id": int(raw)}
    if isinstance(raw, str):
        raw = {"leaderName": raw}
    raw = raw or {}
    g = None
    member = None
    if raw.get("memberId") and not raw.get("id"):
        member = db.session.get(GangMember, int(raw["memberId"]))
        if not member:
            raise ValueError(f"Gang member #{raw['memberId']} not found")
        g = LabourGang.query.filter_by(member_id=member.id).order_by(LabourGang.id).first()
        if not g:
            g = LabourGang(leader_name=member.name, leader_phone=member.mobile, trade=member.skill,
                           status="Active", created_by=int(user_id) if user_id else None)
            db.session.add(g)
    elif raw.get("id"):
        g = db.session.get(LabourGang, int(raw["id"]))
        if not g:
            raise ValueError(f"Gang #{raw['id']} not found")
    else:
        name = _clean(raw.get("leaderName") or raw.get("name"), 200)
        if not name:
            raise ValueError("Gang leader is required")
        code = _clean(details.get("gangCode"), 40)
        q = LabourGang.query.filter(db.func.lower(LabourGang.leader_name) == name.lower())
        if code:
            q = q.filter(db.func.lower(LabourGang.code) == code.lower())
        g = q.order_by(LabourGang.id).first()
        if not g:
            g = LabourGang(leader_name=name, status="Active", created_by=int(user_id) if user_id else None)
            db.session.add(g)
    # Only overwrite with values the form actually filled in, so a blank field never wipes the master.
    apply_gang_fields(g, {k: v for k, v in details.items() if v not in (None, "")}, partial=True)
    link_member(g, user_id=user_id, member=member)
    _ensure_code(g)
    return g


def _stats():
    rows = (db.session.query(GangMobilization.gang_id, GangMobilization.site,
                             db.func.count(GangMobilization.id), db.func.sum(GangMobilization.planned),
                             db.func.sum(GangMobilization.actual))
            .filter(GangMobilization.gang_id.isnot(None))
            .group_by(GangMobilization.gang_id, GangMobilization.site).all())
    out = {}
    for gid, site, cnt, planned, actual in rows:
        s = out.setdefault(gid, {"count": 0, "sites": [], "planned": 0, "deployed": 0})
        s["count"] += cnt
        s["planned"] += int(planned or 0)
        s["deployed"] += int(actual or 0)
        if site:
            s["sites"].append(site)
    return out


def list_gangs(params):
    q = LabourGang.query
    for key, col in (("trade", LabourGang.trade), ("status", LabourGang.status),
                     ("contractor", LabourGang.contractor)):
        v = (params.get(key) or "").strip()
        if v:
            q = q.filter(col == v)
    search = (params.get("search") or "").strip()
    if search:
        like = f"%{search}%"
        q = q.filter(db.or_(LabourGang.code.ilike(like), LabourGang.leader_name.ilike(like),
                            LabourGang.leader_phone.ilike(like), LabourGang.trade.ilike(like),
                            LabourGang.contractor.ilike(like), LabourGang.origin_state.ilike(like)))
    stats = _stats()
    rows = paginate_query(q.order_by(LabourGang.code, LabourGang.id))[0]
    return res("ok", [g.to_dict(stats.get(g.id)) for g in rows])


def get_gang(gid):
    g = db.session.get(LabourGang, gid)
    if not g:
        return res("Gang not found", {}, 404)
    data = g.to_dict(_stats().get(g.id))
    data["history"] = [m.to_dict() for m in GangMobilization.query.filter_by(gang_id=gid)
                       .order_by(GangMobilization.planned_report_date.desc().nullslast()).all()]
    return res("ok", data)


def create_gang(data, user_id=None):
    g = LabourGang(status="Active", created_by=int(user_id) if user_id else None)
    try:
        apply_gang_fields(g, data, partial=True)
        db.session.add(g)
        link_member(g, user_id=user_id)
        _ensure_code(g)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    db.session.commit()
    return res("Gang added", g.to_dict(), 201)


def update_gang(gid, data, user_id=None):
    g = db.session.get(LabourGang, gid)
    if not g:
        return res("Gang not found", {}, 404)
    try:
        apply_gang_fields(g, data, partial=True)
        _ensure_code(g)
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    g.updated_at = datetime.utcnow()
    db.session.commit()
    return res("Gang updated", g.to_dict(_stats().get(g.id)))


def delete_gang(gid):
    g = db.session.get(LabourGang, gid)
    if not g:
        return res("Gang not found", {}, 404)
    used = GangMobilization.query.filter_by(gang_id=gid).count()
    if used:
        return res(f"{g.display_code} is on {used} mobilization{'s' if used != 1 else ''}. "
                   "Delete those first, or mark the gang Inactive.", {}, 400)
    db.session.delete(g)
    db.session.commit()
    return res("Gang deleted", {})


def mobilization_by_member():
    """member_id → what that leader's gang(s) have on site, for the Gang Tracker member list."""
    rows = (db.session.query(LabourGang.member_id, LabourGang.id, LabourGang.code, GangMobilization.site,
                             GangMobilization.planned, GangMobilization.actual, GangMobilization.status)
            .outerjoin(GangMobilization, GangMobilization.gang_id == LabourGang.id)
            .filter(LabourGang.member_id.isnot(None)).all())
    out = {}
    for mid, gid, code, site, planned, actual, status in rows:
        s = out.setdefault(mid, {"gangId": gid, "gangCode": code, "planned": 0, "deployed": 0,
                                 "sites": [], "mobilizations": 0, "statuses": []})
        if site is None and planned is None:
            continue
        s["mobilizations"] += 1
        s["planned"] += int(planned or 0)
        s["deployed"] += int(actual or 0)
        if site and site not in s["sites"]:
            s["sites"].append(site)
        if status:
            s["statuses"].append(status)
    return out


def sync_member_gang(member, user_id=None):
    """Member marked Active gang → make sure they have a gang (created if needed), status Active and
    strength = what they can provide. Marked Inactive → their gang(s) go Inactive. Nothing is deleted."""
    gangs = LabourGang.query.filter_by(member_id=member.id).order_by(LabourGang.id).all()
    if member.gang_active:
        if not gangs:
            g = resolve_gang({"memberId": member.id}, {}, user_id=user_id)
            gangs = [g]
        for g in gangs:
            g.status = "Active"
        if member.capacity is not None:
            gangs[0].strength = member.capacity
        if member.skill and not gangs[0].trade:
            gangs[0].trade = member.skill
    else:
        for g in gangs:
            g.status = "Inactive"
