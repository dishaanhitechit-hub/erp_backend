import os
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import or_
from sqlalchemy.orm import joinedload, selectinload

from app.cloudinary_uploader import https_url, local_path_from_url, thumb_name
from app.extensions import db
from app.modules.master_access.session import is_visit
from app.models.communication_models import (
    CommMessage,
    CommMessageReceipt,
    CommConversationMember,
    CommTypingStatus,
)

TYPING_EXPIRE_SECONDS = 5


MAX_PAGE = 100

# Everything _msg_dict needs, read with the messages instead of once per message.
_WITH_DETAILS = (
    joinedload(CommMessage.sender),
    joinedload(CommMessage.reply_to).joinedload(CommMessage.sender),
    selectinload(CommMessage.receipts),
)


def _now():
    return datetime.now(timezone.utc)


def send_message(
    conversation_id: int,
    sender_id:       int,
    content:         str  = None,
    message_type:    str  = "text",
    file_url:        str  = None,
    file_name:       str  = None,
    file_size:       int  = None,
    file_mime:       str  = None,
    reply_to_id:     int  = None,
) -> CommMessage:
    from app.models.communication_models import CommConversation

    # the reply shows a preview of the message it answers: only one from this same chat
    if reply_to_id:
        parent = db.session.get(CommMessage, reply_to_id)
        if not parent or parent.conversation_id != conversation_id:
            reply_to_id = None

    now = _now()
    msg = CommMessage(
        conversation_id = conversation_id,
        sender_id       = sender_id,
        message_type    = message_type,
        content         = content,
        file_url        = file_url,
        file_name       = file_name,
        file_size       = file_size,
        file_mime       = file_mime,
        reply_to_id     = reply_to_id,
        created_at      = now,
    )
    db.session.add(msg)

    conv = db.session.get(CommConversation, conversation_id)
    if conv:
        conv.updated_at = now

    db.session.commit()
    _push_new_message(conv, msg)
    return msg


def _push_new_message(conv, msg) -> None:
    """Phone notification to the other (un-muted) members. Never raises."""
    try:
        from app.models.communication_models import CommConversationMember
        from app.modules.communication.chatting.push_service import notify_users

        if conv is None:
            return
        members = CommConversationMember.query.filter(
            CommConversationMember.conversation_id == conv.id,
            CommConversationMember.user_id != msg.sender_id,
        ).all()
        ids = [m.user_id for m in members if not getattr(m, "is_muted", False)]
        if not ids:
            return
        sender = msg.sender.username if msg.sender else "New message"
        title = sender if conv.conv_type == "direct" else f"{conv.name} • {sender}"
        body = msg.content or (f"📎 {msg.file_name}" if msg.file_name else "Sent an attachment")
        notify_users(ids, title, body, kind="message")
    except Exception:
        pass


def get_message_history(
    conversation_id:    int,
    requesting_user_id: int,
    before_id:          int = None,
    limit:              int = 50,
    after_id:           int = None,
    around_id:          int = None,
) -> dict:
    """One page, oldest first: the newest messages, those before before_id, those after after_id, or
    those on both sides of around_id (a search result). hasMore: older ones exist; hasNewer: newer."""
    limit = min(max(limit or 50, 1), MAX_PAGE)
    query = CommMessage.query.options(*_WITH_DETAILS).filter_by(
        conversation_id = conversation_id,
        is_deleted      = False,
    )
    older, newer = [], []
    if not after_id:
        if before_id:
            back = query.filter(CommMessage.id < before_id)
        elif around_id:
            back = query.filter(CommMessage.id <= around_id)
        else:
            back = query
        older = back.order_by(CommMessage.id.desc()).limit(limit).all()
    if after_id or around_id:
        newer = (
            query.filter(CommMessage.id > (after_id or around_id))
            .order_by(CommMessage.id.asc()).limit(limit).all()
        )
    messages = older[::-1] + newer

    return {
        "conversationId": conversation_id,
        "hasMore":        len(older) == limit,
        "hasNewer":       len(newer) == limit,
        "messages":       _open_messages(conversation_id, messages, requesting_user_id),
    }


def get_new_messages(
    conversation_id:    int,
    requesting_user_id: int,
    after_id:           int = None,
    changed_within:     int = None,
) -> list:
    """Messages after after_id. With changed_within (seconds), older messages whose attachment was
    deleted in that time come first, so an open chat can update them."""
    query = CommMessage.query.options(*_WITH_DETAILS).filter_by(
        conversation_id = conversation_id,
        is_deleted      = False,
    )
    if after_id:
        query = query.filter(CommMessage.id > after_id)

    messages = query.order_by(CommMessage.id.asc()).limit(100).all()

    changed = []
    if after_id and changed_within:
        since = _now() - timedelta(seconds=min(max(changed_within, 1), 30 * 86400))
        changed = (
            CommMessage.query.options(*_WITH_DETAILS)
            .filter(
                CommMessage.conversation_id == conversation_id,
                CommMessage.id <= after_id,
                CommMessage.is_deleted == False,
                CommMessage.deleted_at >= since,
            )
            .order_by(CommMessage.id.asc())
            .limit(100)
            .all()
        )
    return (
        [_msg_dict(m, requesting_user_id) for m in changed]
        + _open_messages(conversation_id, messages, requesting_user_id)
    )


def delete_message(message_id: int, requesting_user_id: int) -> bool:
    """Soft-delete. Only the sender can delete their own message."""
    msg = db.session.get(CommMessage, message_id)
    if not msg or msg.sender_id != requesting_user_id:
        return False
    msg.is_deleted = True
    msg.deleted_at = _now()
    db.session.commit()
    return True


def search_messages(
    conversation_id:    int,
    requesting_user_id: int,
    text:               str  = None,
    date_from:          date = None,
    date_to:            date = None,
    before_id:          int  = None,
    limit:              int  = 30,
) -> dict:
    """Messages of one conversation with every word of text (in the message or the file's name) and
    sent in the dates given, newest first, a page at a time. Reading results marks nothing as read."""
    words = (text or "").split()[:8]
    if not words and not date_from and not date_to:
        return {"messages": [], "hasMore": False}
    limit = min(max(limit or 30, 1), MAX_PAGE)
    query = CommMessage.query.options(*_WITH_DETAILS).filter_by(
        conversation_id = conversation_id,
        is_deleted      = False,
    )
    for w in words:
        query = query.filter(or_(
            CommMessage.content.icontains(w, autoescape=True),
            CommMessage.file_name.icontains(w, autoescape=True),
        ))
    # plain dates: the same clock as the times shown under the messages
    if date_from:
        query = query.filter(CommMessage.created_at >= datetime.combine(date_from, time.min))
    if date_to:
        query = query.filter(CommMessage.created_at < datetime.combine(date_to + timedelta(days=1), time.min))
    if before_id:
        query = query.filter(CommMessage.id < before_id)
    found = query.order_by(CommMessage.id.desc()).limit(limit).all()
    return {"messages": [_msg_dict(m, requesting_user_id) for m in found], "hasMore": len(found) == limit}


ATTACHMENT_DELETED = "Deleted an attachment"


def delete_attachment(message_id: int, requesting_user_id: int) -> dict | None:
    """Remove the file of one's own message, here and on the server. The message stays and says so:
    is_deleted is False and deleted_at tells when. Returns the message, or None if not allowed."""
    msg = db.session.get(CommMessage, message_id)
    if not msg or msg.is_deleted or msg.sender_id != requesting_user_id or not msg.file_url:
        return None
    url = msg.file_url
    msg.file_url = msg.file_name = msg.file_size = msg.file_mime = None
    msg.message_type = "text"
    msg.content      = msg.content or ATTACHMENT_DELETED     # also what older apps and the chat list show
    msg.deleted_at   = _now()
    db.session.commit()
    _erase_chat_file(url)
    return _msg_dict(msg, requesting_user_id)


def _erase_chat_file(url: str) -> None:
    """Delete an uploaded chat file from the disk, unless another message (a forward) still shows it.
    A message may name any address, so only files in the chat's own folders are ever touched."""
    path = local_path_from_url(url)
    base = os.getenv("MEDIA_BASE_PATH")
    if not path or not base:
        return
    folders = os.path.relpath(path, os.path.realpath(base)).split(os.sep)
    if len(folders) != 3 or folders[0] != "communication" or not folders[1].startswith("conv_"):
        return
    # by file name (a random one), so another spelling of the same address counts too
    used = db.session.query(CommMessage.id).filter(
        CommMessage.is_deleted == False,
        CommMessage.file_url.contains(folders[2], autoescape=True),
    ).first()
    if used:
        return
    for p in (path, thumb_name(path)):
        try:
            os.remove(p)
        except FileNotFoundError:
            pass
        except OSError as e:
            print("Chat file not deleted:", e)


def conversation_of(message_id: int):
    return db.session.query(CommMessage.conversation_id).filter_by(id=message_id).scalar()


def mark_message_read(message_id: int, user_id: int) -> None:
    receipt = CommMessageReceipt.query.filter_by(
        message_id=message_id, user_id=user_id
    ).first()
    if receipt:
        if receipt.status != "read":
            receipt.status     = "read"
            receipt.created_at = _now()
    else:
        db.session.add(CommMessageReceipt(
            message_id = message_id,
            user_id    = user_id,
            status     = "read",
        ))
    db.session.commit()


def set_typing(conversation_id: int, user_id: int) -> None:
    ts = CommTypingStatus.query.filter_by(
        conversation_id=conversation_id, user_id=user_id
    ).first()
    now = _now()
    if ts:
        ts.updated_at = now
    else:
        db.session.add(CommTypingStatus(
            conversation_id = conversation_id,
            user_id         = user_id,
            updated_at      = now,
        ))
    db.session.commit()


def get_typing_users(conversation_id: int, exclude_user_id: int) -> list:
    from app.models.user import User

    cutoff = _now() - timedelta(seconds=TYPING_EXPIRE_SECONDS)
    rows   = (
        db.session.query(CommTypingStatus, User)
        .join(User, User.id == CommTypingStatus.user_id)
        .filter(
            CommTypingStatus.conversation_id == conversation_id,
            CommTypingStatus.user_id         != exclude_user_id,
            CommTypingStatus.updated_at      >= cutoff,
        )
        .all()
    )
    return [{"userId": u.id, "userName": u.username} for ts, u in rows]


# ─── private helpers ──────────────────────────────────────────────────────────

def _open_messages(conversation_id: int, messages: list, user_id: int) -> list:
    """The messages (oldest first) as sent to the client, now delivered to and read by this user."""
    if not messages:
        return []
    if is_visit():      # a Master ID is looking: the real user has not seen these yet
        return [_msg_dict(msg, user_id) for msg in messages]
    out = []
    for msg in messages:
        d = _msg_dict(msg, user_id)
        if msg.sender_id != user_id and user_id not in d["receipts"]:
            db.session.add(CommMessageReceipt(message_id=msg.id, user_id=user_id, status="delivered"))
            d["receipts"][user_id] = "delivered"
        out.append(d)

    mem = CommConversationMember.query.filter_by(conversation_id=conversation_id, user_id=user_id).first()
    # only forward: reading back through old messages must not make newer ones unread again
    if mem and messages[-1].id > (mem.last_read_message_id or 0):
        mem.last_read_message_id = messages[-1].id
    db.session.commit()
    return out


def _reply_preview(msg: CommMessage) -> dict | None:
    parent = msg.reply_to
    if not parent:
        return None
    return {
        "id":         parent.id,
        "senderName": parent.sender.username if parent.sender else None,
        "type":       parent.message_type,
        "content":    None if parent.is_deleted else (parent.content or "")[:120],
        "fileName":   None if parent.is_deleted else parent.file_name,
        "isDeleted":  parent.is_deleted,
    }


def _msg_dict(msg: CommMessage, requesting_user_id: int) -> dict:
    receipts = {r.user_id: r.status for r in msg.receipts}
    return {
        "id":         msg.id,
        "senderId":   msg.sender_id,
        "senderName": msg.sender.username if msg.sender else None,
        "type":       msg.message_type,
        "content":    msg.content,
        "fileUrl":    https_url(msg.file_url),
        "fileName":   msg.file_name,
        "fileSize":   msg.file_size,
        "fileMime":   msg.file_mime,
        "replyToId":  msg.reply_to_id,
        "replyTo":    _reply_preview(msg),
        "isMine":     msg.sender_id == requesting_user_id,
        "receipts":   receipts,
        "isDeleted":  msg.is_deleted,
        "sentAt":     msg.created_at.strftime("%Y-%m-%d %H:%M:%S"),
        "attachmentDeletedAt": msg.deleted_at.strftime("%Y-%m-%d %H:%M:%S") if msg.deleted_at and not msg.is_deleted else None,
    }
