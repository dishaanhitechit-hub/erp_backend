# app/utils/cache.py
"""
Optional Redis cache (cache-aside). PostgreSQL stays the source of truth.

    from app.utils import cache

    def get_all_units(filters):
        key = cache.versioned_key("master:unit", "list", cache.args_hash(filters))
        return cache.get_or_set(key, lambda: _load_units(filters), ttl=1800)

    # after a write has COMMITTED:
    cache.bump_version("master:unit")

Rules
-----
* Off unless REDIS_ENABLED=true. When off, or when Redis is down / slow /
  answering errors, every call behaves like a cache miss: get_or_set() just
  runs the loader (the normal database query) and returns its result.
* A Redis problem never fails a request. A database error raised by the
  loader is NOT caught here — it propagates exactly as without the cache.
* After REDIS_FAILURES_BEFORE_PAUSE errors in a row Redis is skipped for
  REDIS_RETRY_SECONDS (circuit breaker, per worker), so a dead Redis costs
  one short timeout now and then instead of one per request.
* Values are stored as JSON (never pickle). They are encoded with Flask's own
  JSON provider, so a cached value renders to exactly the same response body
  as the uncached one (dates, Decimals, UUIDs come out as Flask writes them).
* Only cache what a caller explicitly asks for. Nothing here caches queries
  automatically.

Keys
----
    {REDIS_KEY_PREFIX}:v1:<namespace>:<parts…>
e.g. erp:v1:master:unit:list:<version>:<filters hash>

Data that is per project or per user must put the project id / user id in the
key parts (e.g. "p12", "u7"). Never build a key from something the client can
choose without the server having checked it first.

Invalidation with versions
--------------------------
versioned_key(ns, …) puts the namespace's current version token in the key;
bump_version(ns) gives the namespace a fresh token, so every older key for it
is never read again and simply expires by TTL. No SCAN / pattern delete is
needed, and it is race-safe: a request that read the old version before a
write committed can only store its (possibly old) result under the old key.
Tokens are random, so a version key lost to eviction never brings back an
older entry.
"""

import hashlib
import json
import logging
import os
import threading
import time
import uuid
from datetime import date, datetime
from decimal import Decimal

from app.utils.resilience import CircuitBreaker

log = logging.getLogger(__name__)

KEY_VERSION = "v1"          # bump if the stored format ever changes
VERSION_TTL = 7 * 24 * 3600  # version tokens are tiny; let them expire if unused
MAX_VALUE_BYTES = int(os.getenv("REDIS_MAX_VALUE_BYTES") or 8 * 1024 * 1024)

_client = None
_client_pid = None
_client_lock = threading.Lock()
_breaker = None
_last_error_log = 0.0

_stats_lock = threading.Lock()
_stats = {}


def _reset_stats():
    with _stats_lock:
        _stats.clear()
        _stats.update({
            "hits": 0, "misses": 0, "sets": 0, "setsSkippedTooLarge": 0,
            "deletes": 0, "versionBumps": 0, "errors": 0, "connectionErrors": 0,
            "skippedWhilePaused": 0, "ops": 0, "opMsTotal": 0.0, "opMsMax": 0.0,
            "largestValueBytes": 0,
        })


_reset_stats()


# ── settings ─────────────────────────────────────────────────────────────

def _cfg(name):
    try:
        from flask import current_app
        if current_app:
            return current_app.config.get(name, getattr(_config_class(), name))
    except RuntimeError:  # no app context
        pass
    return getattr(_config_class(), name)


def _config_class():
    from app.config import Config
    return Config


def enabled():
    return bool(_cfg("REDIS_ENABLED"))


def default_ttl():
    return int(_cfg("REDIS_DEFAULT_TTL"))


def _get_breaker():
    global _breaker
    if _breaker is None:
        _breaker = CircuitBreaker(
            "redis",
            failure_threshold=max(1, int(_cfg("REDIS_FAILURES_BEFORE_PAUSE"))),
            reset_seconds=max(1, int(_cfg("REDIS_RETRY_SECONDS"))),
        )
    return _breaker


# ── connection ───────────────────────────────────────────────────────────

def _make_client():
    import redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    return redis.Redis.from_url(
        _cfg("REDIS_URL"),
        socket_timeout=float(_cfg("REDIS_SOCKET_TIMEOUT")),
        socket_connect_timeout=float(_cfg("REDIS_CONNECT_TIMEOUT")),
        max_connections=int(_cfg("REDIS_MAX_CONNECTIONS")),
        health_check_interval=30,
        retry=Retry(NoBackoff(), 0),   # no hidden retries: one timeout, then fall back
        retry_on_timeout=False,
        decode_responses=True,
    )


def client():
    """The Redis client of this process (one connection pool per worker;
    recreated after a fork). None when the cache is disabled."""
    global _client, _client_pid
    if not enabled():
        return None
    pid = os.getpid()
    if _client is None or _client_pid != pid:
        with _client_lock:
            if _client is None or _client_pid != pid:
                _client = _make_client()
                _client_pid = pid
    return _client


def set_client(new_client):
    """Tests only: use this client (e.g. fakeredis) instead of REDIS_URL."""
    global _client, _client_pid, _breaker
    _client = new_client
    _client_pid = os.getpid() if new_client is not None else None
    _breaker = None
    _reset_stats()


# ── running a Redis call safely ──────────────────────────────────────────

class _Unavailable(Exception):
    """Redis is off, paused or failed — treat as a miss."""


def _run(op):
    """Run op(redis_client). Any Redis / socket error → _Unavailable."""
    import redis

    r = client()
    if r is None:
        raise _Unavailable()
    brk = _get_breaker()
    if not brk.allow():
        _count("skippedWhilePaused")
        raise _Unavailable()
    started = time.perf_counter()
    try:
        result = op(r)
    except (redis.RedisError, OSError) as exc:
        brk.record_failure(f"{type(exc).__name__}")
        _count("errors")
        if isinstance(exc, (redis.ConnectionError, redis.TimeoutError, OSError)):
            _count("connectionErrors")
        _log_error(exc)
        raise _Unavailable() from exc
    brk.record_success()
    ms = (time.perf_counter() - started) * 1000
    with _stats_lock:
        _stats["ops"] += 1
        _stats["opMsTotal"] += ms
        if ms > _stats["opMsMax"]:
            _stats["opMsMax"] = ms
    return result


def _log_error(exc):
    # at most one line per 10 s per worker; never the URL (it holds the password)
    global _last_error_log
    now = time.monotonic()
    if now - _last_error_log >= 10:
        _last_error_log = now
        log.warning("Redis cache unavailable, using the database: %s: %s",
                    type(exc).__name__, str(exc)[:200])


def _count(name, n=1):
    with _stats_lock:
        _stats[name] += n


# ── serialization ────────────────────────────────────────────────────────

def _fallback_default(o):
    if isinstance(o, datetime):
        return o.isoformat()
    if isinstance(o, date):
        return o.isoformat()
    if isinstance(o, Decimal):
        return str(o)
    if isinstance(o, uuid.UUID):
        return str(o)
    raise TypeError(f"Object of type {type(o).__name__} is not JSON serializable")


def dumps(value):
    """JSON text, written the same way Flask writes responses when an app is
    active (so cached and uncached responses match byte for byte)."""
    try:
        from flask import current_app
        if current_app:
            return current_app.json.dumps(value)
    except RuntimeError:
        pass
    return json.dumps(value, default=_fallback_default, sort_keys=True)


def loads(text):
    return json.loads(text)


# ── keys ─────────────────────────────────────────────────────────────────

def key(*parts):
    """{prefix}:v1:part1:part2… Parts are str()-ed; ':' is the separator."""
    clean = [str(p) for p in parts if p is not None and p != ""]
    return ":".join([_cfg("REDIS_KEY_PREFIX"), KEY_VERSION, *clean])


def args_hash(params):
    """Short stable hash of filter / query parameters for a key part.
    Empty values are dropped, so {} and {"search": ""} share a key."""
    if not params:
        return "all"
    items = {str(k): v for k, v in dict(params).items() if v not in (None, "")}
    if not items:
        return "all"
    raw = json.dumps(items, sort_keys=True, default=str)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def _version_key(namespace):
    return key("ver", namespace)


def _new_token():
    return f"{time.time_ns():x}{uuid.uuid4().hex[:6]}"


def version(namespace):
    """Current version token of a namespace (created when missing).
    Raises _Unavailable when Redis cannot be used."""
    vk = _version_key(namespace)

    def op(r):
        v = r.get(vk)
        if v is None:
            r.set(vk, _new_token(), nx=True, ex=VERSION_TTL)
            v = r.get(vk)
        return v

    return _run(op)


def versioned_key(namespace, *parts):
    """key(namespace, <version>, *parts), or None when Redis cannot be used
    (get_or_set(None, …) then just runs the loader)."""
    try:
        v = version(namespace)
    except _Unavailable:
        return None
    if v is None:
        return None
    return key(namespace, v, *parts)


def versioned_key_multi(namespaces, *parts):
    """Key carrying the version of EVERY namespace given, e.g.
    (("perm", "perm:p12"), "p12", "u7") → erp:v1:perm:<v perm>:<v perm:p12>:p12:u7.
    Bumping any one of them invalidates the key. None when Redis is unusable."""
    versions_ = []
    try:
        for ns in namespaces:
            v = version(ns)
            if v is None:
                return None
            versions_.append(v)
    except _Unavailable:
        return None
    return key(namespaces[0], *versions_, *parts)


def bump_version(namespace):
    """Invalidate every versioned key of a namespace. Call only AFTER the
    database transaction committed. Returns False when Redis could not be
    reached (entries then expire by their TTL)."""
    vk = _version_key(namespace)
    try:
        _run(lambda r: r.set(vk, _new_token(), ex=VERSION_TTL))
    except _Unavailable:
        return False
    _count("versionBumps")
    return True


# ── public cache API ─────────────────────────────────────────────────────

_MISS = object()


def _get_raw(k):
    if k is None:
        return _MISS
    try:
        text = _run(lambda r: r.get(k))
    except _Unavailable:
        return _MISS
    if text is None:
        return _MISS
    try:
        return loads(text)
    except (TypeError, ValueError):
        # unreadable entry: drop it and treat as a miss
        delete(k)
        return _MISS


def get(k, default=None):
    """Cached value, or `default` on miss / Redis unavailable."""
    value = _get_raw(k)
    if value is _MISS:
        _count("misses")
        return default
    _count("hits")
    return value


def set(k, value, ttl=None):  # noqa: A001 — the cache's own set()
    """Store a JSON-serializable value. False when not stored (disabled,
    unavailable, too large or not serializable) — never raises."""
    if k is None or not enabled():
        return False
    try:
        text = dumps(value)
    except (TypeError, ValueError) as exc:
        log.warning("Cache value for %s not JSON serializable, not cached: %s", k, exc)
        return False
    size = len(text.encode())
    if size > MAX_VALUE_BYTES:
        _count("setsSkippedTooLarge")
        log.warning("Cache value for %s is %s bytes (> REDIS_MAX_VALUE_BYTES %s), not cached",
                    k.split(":", 3)[2] if k.count(":") >= 3 else "?", size, MAX_VALUE_BYTES)
        return False
    with _stats_lock:
        if size > _stats["largestValueBytes"]:
            _stats["largestValueBytes"] = size
    seconds = int(ttl if ttl is not None else default_ttl())
    if seconds <= 0:
        return False
    try:
        _run(lambda r: r.set(k, text, ex=seconds))
    except _Unavailable:
        return False
    _count("sets")
    return True


def delete(*keys):
    """Delete exact keys. Returns how many existed (0 when unavailable)."""
    keys = [k for k in keys if k]
    if not keys:
        return 0
    try:
        n = _run(lambda r: r.delete(*keys))
    except _Unavailable:
        return 0
    _count("deletes", n or 0)
    return n or 0


def exists(k):
    try:
        return bool(_run(lambda r: r.exists(k)))
    except _Unavailable:
        return False


def delete_pattern(pattern, batch=500):
    """Delete keys matching a glob pattern with SCAN (never KEYS). For
    maintenance only — normal invalidation uses bump_version(). The pattern
    must start with the app prefix and name a namespace (no bare '*')."""
    prefix = key()
    if not pattern.startswith(prefix + ":") or pattern[len(prefix) + 1:].lstrip("*:") == "":
        raise ValueError("delete_pattern needs a pattern under a namespace, e.g. erp:v1:master:unit:*")

    def op(r):
        total, chunk = 0, []
        for k in r.scan_iter(match=pattern, count=batch):
            chunk.append(k)
            if len(chunk) >= batch:
                total += r.unlink(*chunk)
                chunk = []
        if chunk:
            total += r.unlink(*chunk)
        return total

    try:
        n = _run(op)
    except _Unavailable:
        return 0
    _count("deletes", n)
    return n


def get_or_set(k, loader, ttl=None):
    """Cache-aside: cached value if present, else loader() (the normal DB
    query), stored for `ttl` seconds and returned. Errors from loader()
    propagate unchanged. With k=None (Redis unusable) just runs loader().

    The returned value on a hit is the JSON-decoded copy; on a miss it is the
    loader's own value — callers must only cache plain JSON-like data so the
    two render the same."""
    value = _get_raw(k)
    if value is not _MISS:
        _count("hits")
        return value
    _count("misses")
    value = loader()
    set(k, value, ttl)
    return value


# ── health / observability ───────────────────────────────────────────────

def stats():
    """Counters for THIS worker process (no URL, no password)."""
    with _stats_lock:
        s = dict(_stats)
    lookups = s["hits"] + s["misses"]
    s["hitRate"] = round(s["hits"] / lookups, 3) if lookups else None
    s["opMsAvg"] = round(s["opMsTotal"] / s["ops"], 2) if s["ops"] else None
    s["opMsTotal"] = round(s["opMsTotal"], 1)
    s["opMsMax"] = round(s["opMsMax"], 2)
    return s


def health():
    """{enabled, ok, ms, breaker, stats} — safe to show to admins."""
    if not enabled():
        return {"enabled": False, "ok": None, "stats": stats()}
    started = time.perf_counter()
    try:
        _run(lambda r: r.ping())
        ok, error = True, None
    except _Unavailable as exc:
        ok = False
        cause = exc.__cause__
        error = type(cause).__name__ if cause else "paused"
    snap = _get_breaker().snapshot()
    return {
        "enabled": True,
        "ok": ok,
        "error": error,
        "ms": round((time.perf_counter() - started) * 1000, 1),
        "breaker": {k: snap[k] for k in ("state", "failuresInARow", "retryInSeconds", "failures", "rejectedWhileOpen", "lastErrorAt")},
        "stats": stats(),
    }
