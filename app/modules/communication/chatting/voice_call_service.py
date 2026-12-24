import json
from datetime import datetime, timezone, timedelta
from app.extensions import db
from app.models.communication_models import (
    CommCall,
    CommCallParticipant,
    CommCallSignal,
)
from app.modules.communication.chatting.notification_service import push_notification


RING_TIMEOUT = timedelta(seconds=45)
TURN_CRED_TTL = 12 * 3600


def turn_urls() -> list:
    """TURN URLs for the browser/app, from env (see .env.turn.example).

    Without a TURN relay, calls only connect when both sides can reach each
    other through STUN; behind mobile-data/CGNAT or office firewalls ICE fails
    ("Connection failed"). TURN_TLS_PORT adds a `turns:` URL (e.g. 443) for
    networks that block UDP and odd ports."""
    import os

    host = os.getenv("TURN_HOST")
    if not host:
        return []
    port     = os.getenv("TURN_PORT", "3478")
    tls_port = os.getenv("TURN_TLS_PORT")
    urls = [
        f"turn:{host}:{port}?transport=udp",
        f"turn:{host}:{port}?transport=tcp",
    ]
    if tls_port:
        urls.append(f"turns:{os.getenv('TURN_TLS_HOST') or host}:{tls_port}?transport=tcp")
    return urls


def turn_credentials(user_id: int) -> dict:
    """Short-lived TURN credentials for coturn's `use-auth-secret` mode."""
    import base64, hashlib, hmac, os, time

    secret = os.getenv("TURN_SECRET")
    urls   = turn_urls()
    if not secret or not urls:
        return {"iceServers": []}

    username   = f"{int(time.time()) + TURN_CRED_TTL}:{user_id}"
    credential = base64.b64encode(
        hmac.new(secret.encode(), username.encode(), hashlib.sha1).digest()
    ).decode()
    return {
        "iceServers": [{
            "urls":       urls,
            "username":   username,
            "credential": credential,
        }]
    }


def _now():
    return datetime.now(timezone.utc)


def _aware(dt):
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def start_call(
    initiator_id:   int,
    participant_ids: list,
    call_type:      str = "voice",
    room_code:      str = None,
) -> CommCall:
    from app.models.user import User
    import secrets

    if not room_code:
        room_code = secrets.token_urlsafe(12)

    call = CommCall(
        initiator_id = initiator_id,
        call_type    = call_type,
        room_code    = room_code,
        status       = "ringing",
        started_at   = _now(),
    )
    db.session.add(call)
    db.session.flush()

    db.session.add(CommCallParticipant(
        call_id   = call.id,
        user_id   = initiator_id,
        status    = "in_call",
        joined_at = _now(),
    ))

    for uid in participant_ids:
        if uid == initiator_id:
            continue
        db.session.add(CommCallParticipant(
            call_id = call.id,
            user_id = uid,
            status  = "ringing",
        ))

    db.session.commit()

    initiator = db.session.get(User, initiator_id)
    name      = initiator.username if initiator else "Someone"
    for uid in participant_ids:
        if uid != initiator_id:
            push_notification(
                user_id           = uid,
                notification_type = "incoming_call",
                title             = f"Incoming {call_type} call from {name}",
                data              = {
                    "callId":   call.id,
                    "callType": call_type,
                    "roomCode": room_code,
                },
            )

    return call


def invite_to_call(call_id: int, requester_id: int, user_ids: list) -> list | None:
    """Ring more people into a live call. Any participant who is in the call can add."""
    from app.models.user import User

    call = db.session.get(CommCall, call_id)
    req  = CommCallParticipant.query.filter_by(call_id=call_id, user_id=requester_id).first()
    if not call or call.status not in ("ringing", "active") or not req or req.status not in ("in_call", "away"):
        return None

    added = []
    for uid in {int(u) for u in user_ids if u}:
        part = CommCallParticipant.query.filter_by(call_id=call_id, user_id=uid).first()
        if part and part.status in ("in_call", "away", "ringing"):
            continue
        if part:
            part.status, part.left_at = "ringing", None
        else:
            part = CommCallParticipant(call_id=call_id, user_id=uid, status="ringing")
            db.session.add(part)
        part.joined_at = _now()   # ring timer start; overwritten on answer
        added.append(uid)
    db.session.commit()

    me   = db.session.get(User, requester_id)
    name = me.username if me else "Someone"
    for uid in added:
        push_notification(
            user_id=uid, notification_type="incoming_call",
            title=f"{name} added you to a {call.call_type} call",
            data={"callId": call.id, "callType": call.call_type, "roomCode": call.room_code},
        )
    return added


def answer_call(call_id: int, user_id: int) -> bool:
    call = db.session.get(CommCall, call_id)
    if not call:
        return False

    part = CommCallParticipant.query.filter_by(
        call_id=call_id, user_id=user_id
    ).first()
    if not part:
        return False

    part.status   = "in_call"
    part.joined_at = _now()
    if call.status == "ringing":
        call.status = "active"
    db.session.commit()
    return True


def in_call(call_id: int, *user_ids: int) -> bool:
    """Do all these users belong to this call (whatever their state in it)?"""
    want = set(user_ids)
    return len(want) == CommCallParticipant.query.with_entities(CommCallParticipant.user_id).filter(
        CommCallParticipant.call_id == call_id, CommCallParticipant.user_id.in_(want)).distinct().count()


def send_signal(
    call_id:     int,
    sender_id:   int,
    receiver_id: int,
    signal_type: str,
    payload:     dict,
) -> CommCallSignal:
    signal = CommCallSignal(
        call_id     = call_id,
        sender_id   = sender_id,
        receiver_id = receiver_id,
        signal_type = signal_type,
        payload     = json.dumps(payload),
        created_at  = _now(),
    )
    db.session.add(signal)
    db.session.commit()
    return signal


def get_pending_signals(call_id: int, user_id: int) -> list:
    signals = (
        CommCallSignal.query
        .filter_by(call_id=call_id, receiver_id=user_id, is_consumed=False)
        .order_by(CommCallSignal.created_at.asc())
        .all()
    )
    result = []
    for s in signals:
        s.is_consumed = True
        result.append({
            "signalId":   s.id,
            "senderId":   s.sender_id,
            "signalType": s.signal_type,
            "payload":    json.loads(s.payload) if s.payload else {},
            "createdAt":  s.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        })
    db.session.commit()
    return result


def end_call(call_id: int, user_id: int) -> bool:
    call = db.session.get(CommCall, call_id)
    if not call:
        return False

    now = _now()
    call.status   = "ended"
    call.ended_at = now

    if call.started_at:
        delta = now - _aware(call.started_at)
        call.duration_seconds = int(delta.total_seconds())

    other_ids = []
    for part in call.participants:
        if part.status in ("in_call", "ringing"):
            part.status  = "ended"
            part.left_at = now
        if part.user_id != user_id:
            other_ids.append(part.user_id)

    db.session.commit()

    # Notify other participants immediately via signal so they don't wait for poll
    for uid in other_ids:
        try:
            send_signal(call_id, user_id, uid, "ended", {})
        except Exception:
            db.session.rollback()

    return True


def leave_call(call_id: int, user_id: int) -> bool:
    """Leave (or decline) a call without ending it for everyone else.
    The call itself ends once nobody is left to talk to."""
    call = db.session.get(CommCall, call_id)
    if not call:
        return False
    part = CommCallParticipant.query.filter_by(call_id=call_id, user_id=user_id).first()
    if not part:
        return False
    if call.status in ("ended", "missed"):
        return True

    now = _now()
    if part.status == "ringing":
        part.status = "declined"
    elif part.status in ("in_call", "away"):
        part.status  = "left"
        part.left_at = now
    db.session.commit()
    return _after_leave(call, user_id)


def _after_leave(call: CommCall, user_id: int) -> bool:
    """End the call when nobody is left to talk to, otherwise tell the others."""
    # "away" = reloading their page, expected back within AWAY_GRACE
    present = [p for p in call.participants if p.status in ("in_call", "away")]
    ringing = [p for p in call.participants if p.status == "ringing"]
    if not present or (len(present) == 1 and not ringing):
        return end_call(call.id, user_id)

    for p in present:
        if p.status != "in_call":
            continue
        try:
            send_signal(call.id, user_id, p.user_id, "left", {})
        except Exception:
            db.session.rollback()
    return True


AWAY_GRACE = timedelta(seconds=20)


def soft_leave(call_id: int, user_id: int) -> bool:
    """Tab is closing or reloading: mark "away" instead of leaving. If the user
    rejoins within AWAY_GRACE (a page reload) the call carries on; otherwise
    the others' polling turns it into a normal leave (see sweep_away)."""
    call = db.session.get(CommCall, call_id)
    part = CommCallParticipant.query.filter_by(call_id=call_id, user_id=user_id).first()
    if not call or not part or call.status in ("ended", "missed"):
        return False
    if part.status == "in_call":
        part.status  = "away"
        part.left_at = _now()
        db.session.commit()
    return True


def rejoin_call(call_id: int, user_id: int) -> bool:
    """Come back after a page reload."""
    call = db.session.get(CommCall, call_id)
    part = CommCallParticipant.query.filter_by(call_id=call_id, user_id=user_id).first()
    if not call or not part or call.status not in ("ringing", "active"):
        return False
    if part.status not in ("away", "in_call"):
        return False
    part.status  = "in_call"
    part.left_at = None
    db.session.commit()
    return True


def sweep_away(call: CommCall) -> None:
    """Anyone "away" for longer than AWAY_GRACE has really gone."""
    if call.status not in ("ringing", "active"):
        return
    cutoff = _now() - AWAY_GRACE
    gone = [p for p in call.participants
            if p.status == "away" and (_aware(p.left_at) or cutoff) < cutoff]
    for p in gone:
        p.status = "left"
        db.session.commit()
        _after_leave(call, p.user_id)
        if call.status == "ended":
            break


def get_incoming_calls(user_id: int) -> list:
    ringing = (
        CommCallParticipant.query
        .filter_by(user_id=user_id, status="ringing")
        .order_by(CommCallParticipant.id.desc())
        .all()
    )
    cutoff  = _now() - RING_TIMEOUT
    result  = []
    expired = False
    timed_out_active = []
    for part in ringing:
        call = part.call
        # "active" = someone else already answered a group call; still ring the rest
        if not call or call.status not in ("ringing", "active"):
            part.status = "missed"
            expired = True
            continue
        # People added mid-call ring from when they were invited (joined_at)
        started = _aware(part.joined_at or call.started_at or call.created_at)
        if started and started < cutoff:
            # Only this person missed it. The whole call is "missed" only when
            # nobody answered at all — a group call others joined keeps going.
            part.status = "missed"
            if call.status == "ringing":
                call.status = "missed"
            else:
                timed_out_active.append(call)
            expired = True
            continue
        result.append(_call_dict(call, user_id))
    if expired:
        db.session.commit()
    # A call left with one person and nobody else ringing is over
    for call in timed_out_active:
        in_call = [p for p in call.participants if p.status in ("in_call", "away")]
        ringing_left = [p for p in call.participants if p.status == "ringing"]
        if len(in_call) <= 1 and not ringing_left:
            end_call(call.id, in_call[0].user_id if in_call else user_id)
    return result


def get_call_detail(call_id: int, user_id: int) -> dict | None:
    call = db.session.get(CommCall, call_id)
    if not call or all(p.user_id != user_id for p in call.participants):
        return None
    try:
        sweep_away(call)
    except Exception:
        db.session.rollback()
    return _call_dict(call, user_id)


def update_participant_state(call_id: int, user_id: int, state: str) -> bool:
    part = CommCallParticipant.query.filter_by(
        call_id=call_id, user_id=user_id
    ).first()
    if not part:
        return False
    part.status = state
    db.session.commit()
    return True


def get_call_history(user_id: int, limit: int = 20) -> list:
    parts = (
        CommCallParticipant.query
        .filter_by(user_id=user_id)
        .order_by(CommCallParticipant.id.desc())
        .limit(limit)
        .all()
    )
    return [_call_dict(p.call, user_id) for p in parts if p.call]


def _call_dict(call: CommCall, user_id: int) -> dict:
    from app.models.user import User

    participants = []
    for p in call.participants:
        u = db.session.get(User, p.user_id)
        participants.append({
            "userId":   p.user_id,
            "userName": u.username if u else None,
            "state":    p.status,
            "joinedAt": p.joined_at.strftime("%Y-%m-%d %H:%M:%S") if p.joined_at else None,
        })

    initiator = db.session.get(User, call.initiator_id)
    return {
        "callId":          call.id,
        "callType":        call.call_type,
        "status":          call.status,
        "roomCode":        call.room_code,
        "initiatorId":     call.initiator_id,
        "initiatorName":   initiator.username if initiator else None,
        "durationSeconds": call.duration_seconds,
        "participants":    participants,
        "startedAt":       call.started_at.strftime("%Y-%m-%d %H:%M:%S") if call.started_at else None,
        "endedAt":         call.ended_at.strftime("%Y-%m-%d %H:%M:%S") if call.ended_at else None,
    }
