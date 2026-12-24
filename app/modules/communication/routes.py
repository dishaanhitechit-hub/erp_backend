import hashlib
import hmac
import logging
import os
from flask import Blueprint, request, jsonify
from app.modules.communication.whatsapp_webhook import handle_webhook

wa_bp = Blueprint("whatsapp", __name__)
log = logging.getLogger(__name__)


def _from_meta():
    """Meta signs every message with the app secret. Without WHATSAPP_APP_SECRET in .env the
    signature can't be checked; the message is still taken, and the rules in whatsapp_webhook.py
    (only an answer to a message we sent, from the phone we sent it to) are the only protection."""
    secret = (os.getenv("WHATSAPP_APP_SECRET") or "").strip()
    if not secret:
        log.warning("WHATSAPP_APP_SECRET is not set: the sender of WhatsApp messages can't be verified")
        return True
    expected = "sha256=" + hmac.new(secret.encode(), request.get_data(), hashlib.sha256).hexdigest()
    return hmac.compare_digest(request.headers.get("X-Hub-Signature-256", "").encode(), expected.encode())


@wa_bp.get("/webhook/whatsapp")
def verify():
    """Meta webhook verification — called once during setup."""
    mode = request.args.get("hub.mode")
    token = request.args.get("hub.verify_token")
    challenge = request.args.get("hub.challenge")

    expected = os.getenv("WHATSAPP_VERIFY_TOKEN")
    if mode == "subscribe" and expected and hmac.compare_digest((token or "").encode(), expected.encode()):
        return challenge or "", 200, {"Content-Type": "text/plain"}
    return jsonify({"error": "Forbidden"}), 403


@wa_bp.post("/webhook/whatsapp")
def receive():
    """Receive incoming messages from Meta. Always 200, except for messages Meta did not send."""
    if not _from_meta():
        log.warning("WhatsApp message refused: wrong or missing signature")
        return jsonify({"error": "Forbidden"}), 403
    data = request.get_json(silent=True) or {}
    handle_webhook(data)
    return jsonify({"status": "ok"}), 200
