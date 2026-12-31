import os
import secrets
import time
from dotenv import load_dotenv

load_dotenv(os.path.join(os.path.dirname(__file__), '..', '.env'))

# ── Clocks ───────────────────────────────────────────────────────────────────
# Stored times depend on these two, so they are fixed here and not left to the server's own setting
# (a new server or a changed system clock would otherwise shift every new record by 5:30 h).
# Do not change them on a database that has data. Rules for times: app/utils/date_utils.py
os.environ["TZ"] = "Asia/Kolkata"        # datetime.now(), date.today(): attendance, "today" defaults
if hasattr(time, "tzset"):               # not on Windows
    time.tzset()
os.environ["PGTZ"] = "Asia/Kolkata"      # Postgres now(): columns with server_default=now(). Read by libpq

class Config:
    # Set both in .env, at least 32 random characters. Without them a new random one is made at every
    # start (logins then end with each restart): never a value someone could read in this file.
    SECRET_KEY = os.getenv("SECRET_KEY") or secrets.token_hex(32)
    JWT_SECRET_KEY = os.getenv("JWT_SECRET_KEY") or secrets.token_hex(32)
    JWT_ACCESS_TOKEN_EXPIRES = False  # every login sets its own end: app/utils/login_token.py
    SQLALCHEMY_DATABASE_URI = (
        f"postgresql://{os.getenv('DB_USER')}:{os.getenv('DB_PASSWORD')}@{os.getenv('DB_HOST')}:{os.getenv('DB_PORT')}/{os.getenv('DB_NAME')}"
    )
    # ── Database connection pool ─────────────────────────────────────────────
    # DB_POOL_MODE=app (default)   SQLAlchemy keeps its own small pool per worker
    #                              (5 + 10 overflow, as before) and checks a
    #                              connection is alive before using it, so a
    #                              Postgres restart does not break the next requests.
    # DB_POOL_MODE=pgbouncer       DB_HOST / DB_PORT point at PgBouncer, which does
    #                              the pooling; SQLAlchemy opens a cheap connection
    #                              to PgBouncer per request and closes it (NullPool),
    #                              so there is no pool on top of a pool.
    # See deploy/pgbouncer/README.md.
    # Fund Heads: when on, every Sale Receipt and Bill Payment must pick a fund head
    # (off until the receipt / payment screens show the head pop-up).
    FUND_HEAD_REQUIRED = (os.getenv("FUND_HEAD_REQUIRED") or "").strip().lower() in ("1", "true", "yes", "on")
    # Purchase Order "pick from indent": True shows fixed-asset indent lines in every PO,
    # whatever the Cost Head. Set PO_SHOW_ASSET_INDENT_ITEMS=false to go back to the old
    # split (asset lines only when Cost Head = Fixed Asset, material lines otherwise).
    PO_SHOW_ASSET_INDENT_ITEMS = (os.getenv("PO_SHOW_ASSET_INDENT_ITEMS") or "true").strip().lower() in ("1", "true", "yes", "on")
    DB_POOL_MODE = (os.getenv("DB_POOL_MODE") or "app").strip().lower()
    if DB_POOL_MODE == "pgbouncer":
        from sqlalchemy.pool import NullPool
        SQLALCHEMY_ENGINE_OPTIONS = {"poolclass": NullPool}
    else:
        SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}

    # ── Redis cache (app/utils/cache.py) ─────────────────────────────────────
    # Optional. Off by default: with REDIS_ENABLED unset every read goes to
    # PostgreSQL exactly as before. Redis is only a cache — never the source
    # of truth — and when it is down the app carries on without it.
    REDIS_ENABLED = (os.getenv("REDIS_ENABLED") or "").strip().lower() in ("1", "true", "yes", "on")
    REDIS_URL = os.getenv("REDIS_URL") or "redis://127.0.0.1:6379/0"
    REDIS_DEFAULT_TTL = int(os.getenv("REDIS_DEFAULT_TTL") or 300)          # seconds
    REDIS_KEY_PREFIX = (os.getenv("REDIS_KEY_PREFIX") or "erp").strip()
    REDIS_SOCKET_TIMEOUT = float(os.getenv("REDIS_SOCKET_TIMEOUT") or 0.5)  # seconds, per command
    REDIS_CONNECT_TIMEOUT = float(os.getenv("REDIS_CONNECT_TIMEOUT") or 0.5)
    REDIS_MAX_CONNECTIONS = int(os.getenv("REDIS_MAX_CONNECTIONS") or 20)   # per worker process
    # After this many Redis errors in a row, skip Redis for REDIS_RETRY_SECONDS.
    REDIS_FAILURES_BEFORE_PAUSE = int(os.getenv("REDIS_FAILURES_BEFORE_PAUSE") or 3)
    REDIS_RETRY_SECONDS = int(os.getenv("REDIS_RETRY_SECONDS") or 30)
    # Per-resource TTLs (seconds) — see app/utils/cache_registry.py
    REDIS_TTL_MASTER_LISTS = int(os.getenv("REDIS_TTL_MASTER_LISTS") or 1800)  # units, groups, cc codes, items …
    REDIS_TTL_SUPPLIER_LISTS = int(os.getenv("REDIS_TTL_SUPPLIER_LISTS") or 300)  # supplier list, ledger dropdown
    REDIS_TTL_PERMISSIONS = int(os.getenv("REDIS_TTL_PERMISSIONS") or 120)        # per user + project; security data

    PDF_STORAGE_PATH =os.getenv("PDF_STORAGE_PATH") or os.path.join(os.getcwd(), "storage", "pdf")
    PDF_BASE_URL = os.getenv("PDF_BASE_URL") or "/resource/order/pdf-file"
    PUBLIC_BASE_URL  = os.getenv("PUBLIC_BASE_URL") or None

    # ── Claude AI ───────────────────────────────────────────────────────────
    ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "")

    # ── Monthly Email Reports ────────────────────────────────────────────────
    MAIL_SENDER       = os.getenv("MAIL_SENDER", "dishaanhitechit@gmail.com")
    MAIL_APP_PASSWORD = os.getenv("MAIL_APP_PASSWORD", "")
    MAIL_SCHEDULE_DAY  = int(os.getenv("MAIL_SCHEDULE_DAY",  "1"))   # 1 = 1st of month
    MAIL_SCHEDULE_HOUR = int(os.getenv("MAIL_SCHEDULE_HOUR", "8"))   # 8 AM
    MAIL_TIMEZONE      = os.getenv("MAIL_TIMEZONE", "Asia/Kolkata")

    # Recipients (comma-separated for multiple addresses)
    MAIL_RECIPIENT_FINANCE      = os.getenv("MAIL_RECIPIENT_FINANCE",      "")
    MAIL_RECIPIENT_HR           = os.getenv("MAIL_RECIPIENT_HR",           "")
    MAIL_RECIPIENT_BILLING      = os.getenv("MAIL_RECIPIENT_BILLING",      "")
    MAIL_RECIPIENT_PROJECT      = os.getenv("MAIL_RECIPIENT_PROJECT",      "")
    MAIL_RECIPIENT_PROJECT_MGMT = os.getenv("MAIL_RECIPIENT_PROJECT_MGMT", "")
    MAIL_RECIPIENT_RESOURCES    = os.getenv("MAIL_RECIPIENT_RESOURCES",    "")
    MAIL_RECIPIENT_MASTER       = os.getenv("MAIL_RECIPIENT_MASTER",       "")
    MAIL_RECIPIENT_COMPANY      = os.getenv("MAIL_RECIPIENT_COMPANY",      "")

