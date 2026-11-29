from datetime import date, datetime
from app.extensions import db
from app.response import res
from app.models.gang_tracker import GangMember, GangFollowupLog, MEMBER_STATUSES


def _today():
    return date.today()


# ── list ─────────────────────────────────────────────────────────────────────
def list_members(params):
    q = GangMember.query

    search = (params.get("search") or "").strip()
    if search:
        q = q.filter(
            db.or_(
                GangMember.name.ilike(f"%{search}%"),
                GangMember.skill.ilike(f"%{search}%"),
                GangMember.location.ilike(f"%{search}%"),
                GangMember.site.ilike(f"%{search}%"),
            )
        )

    status = (params.get("status") or "").strip()
    if status:
        q = q.filter(GangMember.status == status)

    skill = (params.get("skill") or "").strip()
    if skill:
        q = q.filter(GangMember.skill == skill)

    members = q.order_by(GangMember.name).all()
    talks = _open_talks_by_member()
    from .gang_service import mobilization_by_member
    mob = mobilization_by_member()
    rows = []
    for m in members:
        d = m.to_dict()
        d["talks"] = talks.get(m.id, {"open": 0})
        d["mobilization"] = mob.get(m.id)
        rows.append(d)
    return res("ok", rows)


# ── open conversations per person (for the member list) ──────────────────────
_STATUS_RANK = {"Scheduled": 0, "Ongoing": 1, "Waiting": 2}


def _open_talks_by_member():
    """member_id → {open, status, topic, threadId, nextFollowup} for the most pressing open conversation."""
    from app.models.gang_tracker import GangThread, CLOSED_STATUSES
    out = {}
    for t in GangThread.query.filter(GangThread.status.notin_(CLOSED_STATUSES)).all():
        # earliest follow-up first, then by status
        key = (t.next_followup_date or date.max, _STATUS_RANK.get(t.status, 9))
        for p in t.people():
            cur = out.get(p.id)
            if cur is None:
                cur = out[p.id] = {"open": 0, "_key": None}
            cur["open"] += 1
            if cur["_key"] is None or key < cur["_key"]:
                cur.update(_key=key, threadId=t.id, topic=t.topic, status=t.status,
                           nextFollowup=t.next_followup_date.isoformat() if t.next_followup_date else None,
                           nextWithMe=bool(t.next_member_id == p.id))
    for v in out.values():
        v.pop("_key", None)
    return out


# ── get one ───────────────────────────────────────────────────────────────────
def get_member(member_id):
    m = GangMember.query.get(member_id)
    if not m:
        return res("Member not found", {}, 404)
    return res("ok", m.to_dict())


# ── create ────────────────────────────────────────────────────────────────────
def create_member(data, user_id=None):
    name   = (data.get("name") or "").strip()
    mobile = (data.get("mobile") or "").strip()
    if not name:
        return res("name is required", {}, 400)

    followup = None
    if data.get("followup"):
        try:
            followup = datetime.strptime(data["followup"], "%Y-%m-%d").date()
        except ValueError:
            pass

    if data.get("status") and data["status"] not in MEMBER_STATUSES:
        return res(f"Status must be one of: {', '.join(MEMBER_STATUSES)}", {}, 400)
    m = GangMember(
        name=name,
        skill=data.get("skill"),
        mobile=mobile or None,
        whatsapp=data.get("whatsapp"),
        location=data.get("location"),
        status=data.get("status") or "Interested",
        site=data.get("site"),
        followup_date=followup,
        notes=data.get("notes"),
        created_by=user_id,
    )
    db.session.add(m)
    db.session.flush()

    if data.get("notes"):
        log = GangFollowupLog(member_id=m.id, log_date=_today(), note=data["notes"])
        db.session.add(log)

    # optional: start a conversation with the new member in the same save
    conv = data.get("conversation")
    thread = None
    if conv:
        from .thread_service import new_thread
        try:
            thread = new_thread({**conv, "person": {"id": m.id}}, user_id)
        except ValueError as e:
            db.session.rollback()
            return res(str(e), {}, 400)

    db.session.commit()
    out = m.to_dict()
    if thread is not None:
        out["conversation"] = thread.to_dict(with_entries=True)
    return res("Member created" + (" and conversation started" if thread is not None else ""), out, 201)


# ── update ────────────────────────────────────────────────────────────────────
def update_member(member_id, data):
    m = GangMember.query.get(member_id)
    if not m:
        return res("Member not found", {}, 404)

    if data.get("status") and data["status"] not in MEMBER_STATUSES:
        return res(f"Status must be one of: {', '.join(MEMBER_STATUSES)}", {}, 400)
    for field in ("name", "skill", "mobile", "whatsapp", "location", "status", "site", "notes"):
        if field in data:
            setattr(m, field, (data[field] or "").strip() if isinstance(data[field], str) else data[field])

    if "followup" in data:
        if data["followup"]:
            try:
                m.followup_date = datetime.strptime(data["followup"], "%Y-%m-%d").date()
            except ValueError:
                pass
        else:
            m.followup_date = None

    db.session.commit()
    return res("Member updated", m.to_dict())


# ── delete ────────────────────────────────────────────────────────────────────
def delete_member(member_id):
    m = GangMember.query.get(member_id)
    if not m:
        return res("Member not found", {}, 404)
    db.session.delete(m)
    db.session.commit()
    return res("Member deleted", {})


# ── add follow-up log ─────────────────────────────────────────────────────────
def add_followup(member_id, data):
    m = GangMember.query.get(member_id)
    if not m:
        return res("Member not found", {}, 404)

    note       = (data.get("note") or "").strip()
    new_status = (data.get("status") or "").strip()
    new_date   = (data.get("followup") or "").strip()

    if not note and not new_status and not new_date:
        return res("Provide at least note, status, or followup date", {}, 400)

    if note:
        log = GangFollowupLog(member_id=m.id, log_date=_today(), note=note)
        db.session.add(log)

    if new_status:
        if new_status not in MEMBER_STATUSES:
            return res(f"Status must be one of: {', '.join(MEMBER_STATUSES)}", {}, 400)
        m.status = new_status

    if new_date:
        try:
            m.followup_date = datetime.strptime(new_date, "%Y-%m-%d").date()
        except ValueError:
            pass

    db.session.commit()
    return res("Follow-up saved", m.to_dict())


# ── skills list ───────────────────────────────────────────────────────────────
def list_skills():
    rows = db.session.query(GangMember.skill).filter(GangMember.skill.isnot(None)).distinct().all()
    return res("ok", sorted(r[0] for r in rows))
