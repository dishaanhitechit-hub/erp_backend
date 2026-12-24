# app/modules/auth/otp_store.py
"""
Password-reset OTP codes, shared by every worker (app/utils/runtime_store.py).
6 digits, valid 10 minutes, a correct code works once. After OTP_MAX_TRIES wrong
tries the code is cancelled and a new one must be requested.
"""

import hmac
import secrets

from app.utils import runtime_store

OTP_TTL = 600  # 10 minutes
OTP_MAX_TRIES = 5


class OtpCancelled(Exception):
    """Too many wrong tries: this code no longer works."""


def _key(login_username: str) -> str:
    return f"otp:{login_username}"


def generate_and_store(login_username: str) -> str:
    otp = f"{secrets.randbelow(900000) + 100000}"  # 100000–999999, from a secure random source
    # "id" names this one code, so its wrong tries are counted apart from any other code
    runtime_store.put(_key(login_username), {"otp": otp, "id": secrets.token_hex(8)}, OTP_TTL)
    return otp


def verify_and_consume(login_username: str, otp: str) -> bool:
    entry = runtime_store.get(_key(login_username))
    if not entry or not otp:
        return False
    # Counted before the code is compared, so guesses sent at the same moment count too.
    tries_key = f"rl:otp-try:{entry.get('id') or login_username}"
    allowed, _ = runtime_store.hit_rate(tries_key, OTP_MAX_TRIES, OTP_TTL)
    if not allowed:
        runtime_store.pop(_key(login_username))
        raise OtpCancelled
    if not hmac.compare_digest(str(entry.get("otp", "")).encode(), str(otp).encode()):
        return False
    # pop is atomic: if two requests send the right code at once, only one wins
    return runtime_store.pop(_key(login_username)) is not None
