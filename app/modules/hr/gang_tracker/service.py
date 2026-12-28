from datetime import date, datetime
from app.extensions import db
from app.utils.pagination import paginate_query
from app.response import res
from app.models.gang_tracker import GangMember, GangFollowupLog, trade_case, trade_key, canonical_trade, known_trades, linked_status, comm_status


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
        q = q.filter(db.func.lower(GangMember.skill) == skill.lower())

    members = paginate_query(q.order_by(GangMember.name))[0]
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

    try:
        status = linked_status(data.get("status"))
        comm = comm_status(data.get("commStatus"))
        capacity = _capacity(data.get("capacity"))
    except ValueError as e:
        return res(str(e), {}, 400)
    m = GangMember(
        name=name,
        skill=canonical_trade(data.get("skill")),
        mobile=mobile or None,
        whatsapp=data.get("whatsapp"),
        location=data.get("location"),
        status=status or "Interested",
        comm_status=comm,
        site=data.get("site"),
        followup_date=followup,
        notes=data.get("notes"),
        gang_active=_truthy(data.get("gangActive")),
        capacity=capacity,
        created_by=user_id,
    )
    db.session.add(m)
    db.session.flush()
    if m.gang_active:
        from .gang_service import sync_member_gang
        sync_member_gang(m, user_id)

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
def _truthy(v):
    return v is True or str(v).strip().lower() in ("1", "true", "yes", "active")


def _capacity(v):
    if v in (None, ""):
        return None
    try:
        n = int(float(v))
    except (TypeError, ValueError):
        raise ValueError("No. of people must be a number")
    if n < 0:
        raise ValueError("No. of people cannot be negative")
    return n


def update_member(member_id, data, user_id=None):
    m = GangMember.query.get(member_id)
    if not m:
        return res("Member not found", {}, 404)
    try:
        if "capacity" in data:
            m.capacity = _capacity(data.get("capacity"))
        if "status" in data:
            m.status = linked_status(data.get("status")) or m.status
        if "commStatus" in data:
            m.comm_status = comm_status(data.get("commStatus"))
    except ValueError as e:
        db.session.rollback()
        return res(str(e), {}, 400)
    gang_touched = "gangActive" in data or "capacity" in data
    if "gangActive" in data:
        m.gang_active = _truthy(data.get("gangActive"))

    for field in ("name", "skill", "mobile", "whatsapp", "location", "site", "notes"):
        if field in data:
            setattr(m, field, (data[field] or "").strip() if isinstance(data[field], str) else data[field])
    if "skill" in data:
        m.skill = canonical_trade(data.get("skill"))

    if "followup" in data:
        if data["followup"]:
            try:
                m.followup_date = datetime.strptime(data["followup"], "%Y-%m-%d").date()
            except ValueError:
                pass
        else:
            m.followup_date = None

    if gang_touched and (m.gang_active or "gangActive" in data):
        from .gang_service import sync_member_gang
        sync_member_gang(m, user_id)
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
        try:
            m.status = linked_status(new_status)
        except ValueError as e:
            db.session.rollback()
            return res(str(e), {}, 400)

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
    out = {}
    for r in rows:   # one entry per trade even if old rows still hold two spellings
        t = trade_case(r[0])
        if t:
            out.setdefault(trade_key(t), t)
    return res("ok", sorted(out.values()))


# ── bulk upload (Excel / CSV parsed in the browser) ──────────────────────────
def _digits(v):
    return "".join(ch for ch in str(v or "") if ch.isdigit())


def bulk_members(data, user_id=None):
    """rows: [{rowNo, name, mobile, whatsapp, skill, location, status, notes}].
    Each row comes back as ok / skip (already in the list, or repeated in the file) / error.
    With dryRun nothing is saved; otherwise the ok rows are added in one go."""
    rows = data.get("rows") or []
    dry = bool(data.get("dryRun"))
    if not rows:
        return res("The file has no rows", {}, 400)
    if len(rows) > 2000:
        return res("Upload at most 2000 rows at a time", {}, 400)

    existing = GangMember.query.with_entities(GangMember.id, GangMember.name, GangMember.mobile).all()
    by_mobile = {_digits(m)[-10:]: n for _, n, m in existing if len(_digits(m)) >= 10}
    by_name = {(n or "").strip().lower(): n for _, n, _m in existing}
    seen_mobile, seen_name = {}, {}
    known = known_trades()   # looked up once for the whole file
    results, to_add = [], []

    for i, r in enumerate(rows, 1):
        row_no = r.get("rowNo") or i + 1
        name = " ".join(str(r.get("name") or "").split())
        mobile = _digits(r.get("mobile"))
        whatsapp = _digits(r.get("whatsapp"))
        errors = []
        try:
            status = linked_status(r.get("status")) or "Interested"
        except ValueError as e:
            status = None
            errors.append(str(e))
        if not name:
            errors.append("Name is required")
        if mobile and len(mobile) < 10:
            errors.append("Mobile must have 10 digits")
        if whatsapp and len(whatsapp) < 10:
            errors.append("WhatsApp must have 10 digits")
        out = {"rowNo": row_no, "name": name, "mobile": mobile[-10:] if mobile else ""}
        if errors:
            results.append({**out, "result": "error", "message": "; ".join(errors)})
            continue
        m10 = mobile[-10:] if mobile else ""
        dup = (m10 and by_mobile.get(m10)) or by_name.get(name.lower())
        if dup:
            results.append({**out, "result": "skip", "message": f"Already in the gang list as {dup}"})
            continue
        again = (m10 and seen_mobile.get(m10)) or seen_name.get(name.lower())
        if again:
            results.append({**out, "result": "skip", "message": f"Same person as row {again} in this file"})
            continue
        if m10:
            seen_mobile[m10] = row_no
        seen_name[name.lower()] = row_no
        results.append({**out, "result": "ok", "message": ""})
        to_add.append(GangMember(
            name=name[:200], mobile=m10 or None, whatsapp=(whatsapp[-10:] or None),
            skill=canonical_trade(r.get("skill"), known),
            location=(str(r.get("location") or "").strip()[:200] or None),
            status=status, notes=(str(r.get("notes") or "").strip() or None), created_by=user_id,
        ))

    counts = {k: sum(1 for x in results if x["result"] == k) for k in ("ok", "skip", "error")}
    if dry:
        return res("checked", {"rows": results, "counts": counts})
    if counts["error"]:
        return res("Fix the rows with errors first", {"rows": results, "counts": counts}, 400)
    db.session.add_all(to_add)
    db.session.commit()
    return res(f"{len(to_add)} gang leader{'s' if len(to_add) != 1 else ''} added", {"rows": results, "counts": counts}, 201)
