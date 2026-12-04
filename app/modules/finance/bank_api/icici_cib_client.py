"""
ICICI Bank Corporate API Suite (CIB) client.

Built from ICICI doc "APIGW-Account Services & Payments Suite v2.4". Covers:
registration, payment (FT/NEFT/RTGS/IMPS), transaction status, NEFT incremental status,
balance, bank statement (plain + paginated).

Rules this client keeps:
  * The server picks the environment (SV sandbox / UAT / LIVE) from env vars; a LIVE
    host is refused for SV/UAT and the other way round.
  * A payment is sent ONCE. A timeout, network error, gateway error or unreadable answer
    comes back as Outcome.UNKNOWN; the caller must ask transaction_status() with the
    SAME unique id and never resend blindly.
  * No secrets in logs: CibConfig hides the API key, and mask_payload() masks account
    numbers for audit rows.

Configuration (environment; secrets have no defaults):
  ICICI_CIB_ENV              SV | UAT | LIVE
  ICICI_CIB_API_KEY          developer-portal app key
  ICICI_CIB_AGGRID / ICICI_CIB_AGGRNAME / ICICI_CIB_CORPID / ICICI_CIB_USERID / ICICI_CIB_URN
  ICICI_CIB_ENCRYPTION       hybrid (default) | asymmetric | none (none only in SV)
  ICICI_CIB_BANK_CERT_PATH   ICICI's public certificate (needed unless encryption = none)
  ICICI_CIB_PRIVATE_KEY_PATH our private key, PEM or .p12 (needed unless encryption = none)
  ICICI_CIB_PRIVATE_KEY_PASSWORD   optional
  ICICI_CIB_API_KEY_HEADER   header that carries the API key (default "apikey"; confirm with ICICI)
  ICICI_CIB_SERVICE_NAMES    optional JSON {"transaction": "...", ...} for the hybrid "service" tag
  ICICI_CIB_BASE_URL         optional override; must still be the host of ICICI_CIB_ENV
  ICICI_CIB_TIMEOUT          seconds (default 45)
  ICICI_CIB_MIN_INTERVAL     seconds between calls in one process (default 0.5; ICICI allows 2–3 TPS)
"""

import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from enum import Enum
from typing import Callable
from urllib.parse import urlparse

from app.modules.finance.bank_api import icici_crypto as crypto

log = logging.getLogger(__name__)

SANDBOX_HOST = "apibankingonesandbox.icicibank.com"
LIVE_HOST = "apibankingone.icicibank.com"
ENVIRONMENTS = ("SV", "UAT", "LIVE")
ENCRYPTIONS = ("hybrid", "asymmetric", "none")

# api name -> (UAT/LIVE path, Service Virtualization path)
PATHS = {
    "registration":   ("/api/Corporate/CIB/v1/Registration",       "/api/Corporate/CIB_SV/v1/Registration"),
    "transaction":    ("/api/Corporate/CIB/v1/Transaction",        "/api/Corporate/CIB_SV/v1/Transaction"),
    "inquiry":        ("/api/Corporate/CIB/v1/TransactionInquiry", "/api/Corporate/CIB_SV/v1/TransactionInquiry"),
    "neft_status":    ("/api/v1/CIBNEFTStatus",                    "/api/v1/CIBNEFTStatus_SV"),
    "balance":        ("/api/Corporate/CIB/v1/BalanceInquiry",     "/api/Corporate/CIB_SV/v1/BalanceInquiry"),
    "statement":      ("/api/Corporate/CIB/v1/AccountStatement",   "/api/Corporate/CIB_SV/v1/AccountStatement"),
    "statement_page": ("/api/Corporate/CIB/v1/AccountStatements",  "/api/Corporate/CIB_SV/v1/AccountStatements"),
}

TXN_TYPES = {"TPA": "FT (ICICI to ICICI)", "RGS": "NEFT", "RTG": "RTGS", "IFS": "IMPS"}
ICICI_FT_IFSC = "ICIC0000011"          # static IFSC ICICI requires for TPA (within-bank) transfers
UNIQUE_ID_LEN = 15                     # IMPS narration keeps only 15 chars of UNIQUEID
NEFT_REMARKS_MAX = 32

_IFSC_RE = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
_ALNUM_RE = re.compile(r"^[A-Za-z0-9]+$")
_TEXT_DROP_RE = re.compile(r"[^A-Za-z0-9 ]+")

# Answers that mean OUR setup is wrong (registration, ids), not that the payment failed.
_CONFIG_ERROR_HINTS = ("not registered", "invalid corp id", "aggregator registration missing",
                       "invalid user access", "do not have access to this transaction type")
_NOT_FOUND_HINT = "invalid inquiry req id or unique id"


class CibConfigError(Exception):
    """The ICICI CIB settings are missing or inconsistent."""


class Outcome(str, Enum):
    SUCCESS = "SUCCESS"                    # terminal success (for NEFT: debit done, credit checked separately)
    PENDING = "PENDING"                    # in progress / after cut-off: ask again later
    PENDING_APPROVAL = "PENDING_APPROVAL"  # waiting for a checker in the CIB portal
    FAILED = "FAILED"                      # bank says failed: may be sent again as a NEW attempt
    UNKNOWN = "UNKNOWN"                    # we don't know: never resend, ask status
    NOT_FOUND = "NOT_FOUND"                # bank has no such unique id
    REVERSED = "REVERSED"                  # returned by the beneficiary bank / refunded to us
    UNCERTAIN = "UNCERTAIN"                # bank itself can't tell: never resend, check manually
    ERROR = "ERROR"                        # non-payment call failed (balance, statement, ...)


# ── config ─────────────────────────────────────────────────────────────────────

@dataclass(frozen=True)
class CibConfig:
    env: str
    aggr_id: str
    aggr_name: str
    corp_id: str
    user_id: str
    urn: str
    api_key: str = field(repr=False)
    encryption: str = "hybrid"
    bank_cert_path: str | None = None
    private_key_path: str | None = field(default=None, repr=False)
    private_key_password: str | None = field(default=None, repr=False)
    api_key_header: str = "apikey"
    service_names: dict = field(default_factory=dict)
    base_url: str | None = None
    timeout: float = 45.0
    min_interval: float = 0.5

    def __post_init__(self):
        if self.env not in ENVIRONMENTS:
            raise CibConfigError(f"ICICI_CIB_ENV must be one of {', '.join(ENVIRONMENTS)}")
        if self.encryption not in ENCRYPTIONS:
            raise CibConfigError(f"ICICI_CIB_ENCRYPTION must be one of {', '.join(ENCRYPTIONS)}")
        if self.encryption == "none" and self.env != "SV":
            raise CibConfigError("Unencrypted calls are only allowed against the SV sandbox")
        for name in ("aggr_id", "aggr_name", "corp_id", "user_id", "urn", "api_key"):
            if not (getattr(self, name) or "").strip():
                raise CibConfigError(f"ICICI CIB setting '{name}' is empty")
        if self.encryption != "none" and not (self.bank_cert_path and self.private_key_path):
            raise CibConfigError("ICICI_CIB_BANK_CERT_PATH and ICICI_CIB_PRIVATE_KEY_PATH are required")
        host = urlparse(self.root_url).hostname
        expected = LIVE_HOST if self.env == "LIVE" else SANDBOX_HOST
        if host != expected or urlparse(self.root_url).scheme != "https":
            raise CibConfigError(f"ICICI_CIB_ENV={self.env} must call https://{expected}, not {self.root_url}")

    @property
    def root_url(self) -> str:
        return (self.base_url or f"https://{LIVE_HOST if self.env == 'LIVE' else SANDBOX_HOST}").rstrip("/")

    def url(self, api: str) -> str:
        live_path, sv_path = PATHS[api]
        return self.root_url + (sv_path if self.env == "SV" else live_path)

    @classmethod
    def from_env(cls, environ=None) -> "CibConfig":
        e = os.environ if environ is None else environ
        g = lambda k: (e.get(k) or "").strip()
        try:
            services = json.loads(g("ICICI_CIB_SERVICE_NAMES") or "{}")
        except ValueError as ex:
            raise CibConfigError("ICICI_CIB_SERVICE_NAMES is not valid JSON") from ex
        try:
            timeout = float(g("ICICI_CIB_TIMEOUT") or 45)
            min_interval = float(g("ICICI_CIB_MIN_INTERVAL") or 0.5)
        except ValueError as ex:
            raise CibConfigError("ICICI_CIB_TIMEOUT / ICICI_CIB_MIN_INTERVAL must be numbers") from ex
        return cls(
            env=g("ICICI_CIB_ENV").upper(),
            aggr_id=g("ICICI_CIB_AGGRID"), aggr_name=g("ICICI_CIB_AGGRNAME"),
            corp_id=g("ICICI_CIB_CORPID"), user_id=g("ICICI_CIB_USERID"), urn=g("ICICI_CIB_URN"),
            api_key=g("ICICI_CIB_API_KEY"),
            encryption=(g("ICICI_CIB_ENCRYPTION") or "hybrid").lower(),
            bank_cert_path=g("ICICI_CIB_BANK_CERT_PATH") or None,
            private_key_path=g("ICICI_CIB_PRIVATE_KEY_PATH") or None,
            private_key_password=e.get("ICICI_CIB_PRIVATE_KEY_PASSWORD") or None,
            api_key_header=g("ICICI_CIB_API_KEY_HEADER") or "apikey",
            service_names=services if isinstance(services, dict) else {},
            base_url=g("ICICI_CIB_BASE_URL") or None,
            timeout=timeout, min_interval=min_interval,
        )


# ── results ────────────────────────────────────────────────────────────────────

@dataclass
class CibResult:
    api: str
    outcome: Outcome
    data: dict = field(default_factory=dict)     # decrypted answer, keys upper-cased
    http_status: int | None = None
    status: str = ""                             # bank STATUS text
    message: str = ""
    error_code: str = ""
    utr: str = ""
    req_id: str = ""
    error: str = ""                              # transport / decoding problem on our side

    @property
    def ok(self) -> bool:
        return self.outcome == Outcome.SUCCESS


@dataclass
class StatementRow:
    transaction_id: str
    txn_datetime: datetime | None
    value_date: date | None
    type: str                 # DR / CR
    amount: Decimal
    balance: Decimal | None
    remarks: str
    cheque_no: str


# ── helpers (pure) ─────────────────────────────────────────────────────────────

def make_unique_id(number: int, prefix: str = "BP") -> str:
    """15-char alphanumeric UNIQUEID, e.g. BP0000000012345. Survives IMPS narration (15 chars)."""
    if not _ALNUM_RE.match(prefix) or len(prefix) >= UNIQUE_ID_LEN:
        raise ValueError("prefix must be short and alphanumeric")
    width = UNIQUE_ID_LEN - len(prefix)
    if number < 0 or len(str(number)) > width:
        raise ValueError(f"number does not fit in {width} digits")
    return f"{prefix}{number:0{width}d}"


def clean_text(value: str, max_len: int) -> str:
    """ICICI rejects special characters in payee name / remarks: keep letters, digits, spaces."""
    return " ".join(_TEXT_DROP_RE.sub(" ", value or "").split())[:max_len].strip()


def format_amount(amount) -> str:
    try:
        d = Decimal(str(amount)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError) as e:
        raise ValueError("amount is not a number") from e
    if d <= 0:
        raise ValueError("amount must be more than zero")
    if d >= Decimal("1e15"):
        raise ValueError("amount is too large")
    return f"{d:.2f}"


def _parse_decimal(value) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        return Decimal(str(value).replace(",", "").strip())
    except InvalidOperation:
        return None


def _parse_dt(value, fmts) -> datetime | None:
    s = str(value or "").strip()
    for f in fmts:
        try:
            return datetime.strptime(s, f)
        except ValueError:
            continue
    return None


def _upper_keys(obj):
    if isinstance(obj, dict):
        return {str(k).upper(): _upper_keys(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_upper_keys(v) for v in obj]
    return obj


def _s(v) -> str:
    return "" if v is None else str(v).strip()


_MASK_KEYS = {"DEBITACC", "CREDITACC", "ACCOUNTNO", "BNFACCNO"}
_DROP_KEYS = {"OTP"}


def mask_payload(payload: dict) -> dict:
    """Copy safe to store in an audit log: account numbers show last 4 digits, OTP removed."""
    out = {}
    for k, v in (payload or {}).items():
        ku = str(k).upper()
        if ku in _DROP_KEYS:
            continue
        if ku in _MASK_KEYS and v not in (None, ""):
            s = str(v)
            out[k] = "X" * max(len(s) - 4, 0) + s[-4:]
        elif isinstance(v, dict):
            out[k] = mask_payload(v)
        elif isinstance(v, list):
            out[k] = [mask_payload(x) if isinstance(x, dict) else x for x in v]
        else:
            out[k] = v
    return out


def interpret_payment(data: dict) -> Outcome:
    """Outcome of a Transaction or TransactionInquiry answer (doc §3.1 and §3.5 handling rules)."""
    resp, status = _s(data.get("RESPONSE")).upper(), _s(data.get("STATUS")).upper()
    message = _s(data.get("MESSAGE")).lower()
    if any(h in message for h in _CONFIG_ERROR_HINTS):
        return Outcome.UNKNOWN            # our setup is wrong; says nothing about the payment
    if not status:
        return Outcome.UNKNOWN            # gateway error without a STATUS tag: ask again
    if status == "SUCCESS":
        return Outcome.SUCCESS if resp == "SUCCESS" else Outcome.UNKNOWN
    if "APPROVAL" in status:
        return Outcome.PENDING_APPROVAL
    if status.startswith("PENDING"):
        return Outcome.PENDING if resp == "SUCCESS" else Outcome.UNKNOWN
    if status == "REVERSED":
        return Outcome.REVERSED
    if status == "UNCERTAIN":
        return Outcome.UNCERTAIN
    if status == "UNKNOWN":
        return Outcome.NOT_FOUND if _NOT_FOUND_HINT in message else Outcome.UNKNOWN
    if status in ("FAILURE", "FAILED"):
        return Outcome.FAILED
    return Outcome.UNKNOWN                # DUPLICATE and anything new: never treat as failed


def interpret_neft(data: dict) -> Outcome:
    """NEFT Incremental Status (doc §3.6): credit to the beneficiary, or money back to us."""
    status = _s(data.get("STATUS")).lower()
    if "credited to beneficiary" in status:
        return Outcome.SUCCESS
    if "refunded to remitter" in status or "reversed" in status or "rejected" in status:
        return Outcome.REVERSED
    if "posted to rbi" in status or "in process" in status or status == "paid":
        return Outcome.PENDING
    return Outcome.UNKNOWN                # invalid UTR / not processed: check the normal inquiry


# ── client ─────────────────────────────────────────────────────────────────────

Transport = Callable[[str, str, dict, float], tuple]   # (url, body, headers, timeout) -> (status, text)


def _requests_transport(url, body, headers, timeout):
    import requests
    resp = requests.post(url, data=body.encode("utf-8"), headers=headers, timeout=timeout)
    return resp.status_code, resp.text


class IciciCibClient:
    _lock = threading.Lock()
    _last_call = 0.0

    def __init__(self, config: CibConfig, transport: Transport | None = None):
        self.cfg = config
        self._transport = transport or _requests_transport
        self._bank_key = self._own_key = None
        if config.encryption != "none":
            with open(config.bank_cert_path, "rb") as f:
                self._bank_key = crypto.load_public_key(f.read())
            with open(config.private_key_path, "rb") as f:
                self._own_key = crypto.load_private_key(f.read(), config.private_key_password)

    @classmethod
    def from_env(cls, transport: Transport | None = None) -> "IciciCibClient":
        return cls(CibConfig.from_env(), transport)

    # ── low level ──────────────────────────────────────────────────────────────

    def _throttle(self):
        with IciciCibClient._lock:
            wait = IciciCibClient._last_call + self.cfg.min_interval - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            IciciCibClient._last_call = time.monotonic()

    def _encode(self, api: str, payload: dict) -> tuple[str, str]:
        raw = crypto.to_json_bytes(payload)
        if self.cfg.encryption == "hybrid":
            env = crypto.hybrid_encrypt(raw, self._bank_key, service=self.cfg.service_names.get(api, ""))
            return json.dumps(env), "application/json"
        if self.cfg.encryption == "asymmetric":
            return crypto.asymmetric_encrypt(raw, self._bank_key), "text/plain"
        return raw.decode("utf-8"), "application/json"

    def _decode(self, text: str) -> dict:
        t = (text or "").strip()
        if not t:
            raise ValueError("empty response")
        obj = None
        if t[0] in "{[":
            obj = json.loads(t)
        if crypto.is_hybrid_envelope(obj):
            obj = json.loads(crypto.hybrid_decrypt(obj, self._own_key))
        elif obj is None:
            if self._own_key is None:
                raise ValueError("response is not JSON")
            obj = json.loads(crypto.asymmetric_decrypt(t, self._own_key))
        if not isinstance(obj, dict):
            obj = {"RECORD": obj}
        return _upper_keys(obj)

    def _call(self, api: str, payload: dict) -> CibResult:
        body, ctype = self._encode(api, payload)   # bad keys raise here, before anything is sent
        headers = {self.cfg.api_key_header: self.cfg.api_key, "Content-Type": ctype, "Accept": "*/*"}
        self._throttle()
        started = time.monotonic()
        try:
            http_status, text = self._transport(self.cfg.url(api), body, headers, self.cfg.timeout)
        except Exception as e:                     # timeout / connection: the bank may have it
            log.warning("ICICI CIB %s: no answer (%s)", api, type(e).__name__)
            return CibResult(api=api, outcome=Outcome.UNKNOWN, error=f"{type(e).__name__}: no answer from bank")
        try:
            data = self._decode(text)
        except Exception as e:
            log.warning("ICICI CIB %s: HTTP %s, unreadable answer (%s)", api, http_status, type(e).__name__)
            return CibResult(api=api, outcome=Outcome.UNKNOWN, http_status=http_status,
                             error=f"HTTP {http_status}: unreadable answer ({type(e).__name__})")
        log.info("ICICI CIB %s: HTTP %s in %.1fs", api, http_status, time.monotonic() - started)
        return CibResult(
            api=api, outcome=Outcome.UNKNOWN, data=data, http_status=http_status,
            status=_s(data.get("STATUS")), message=_s(data.get("MESSAGE")),
            error_code=_s(data.get("ERRORCODE")), utr=_s(data.get("UTRNUMBER")), req_id=_s(data.get("REQID")),
        )

    def _ids(self, with_name=True) -> dict:
        d = {"AGGRID": self.cfg.aggr_id, "CORPID": self.cfg.corp_id, "USERID": self.cfg.user_id, "URN": self.cfg.urn}
        if with_name:
            d["AGGRNAME"] = self.cfg.aggr_name
        return d

    @staticmethod
    def _generic_outcome(r: CibResult) -> Outcome:
        if r.error:
            return Outcome.ERROR
        return Outcome.SUCCESS if _s(r.data.get("RESPONSE")).upper() == "SUCCESS" else Outcome.ERROR

    # ── APIs ───────────────────────────────────────────────────────────────────

    def register(self, alias_id: str = "") -> CibResult:
        """One-time CIB registration of the configured user (then self-approve in CIB)."""
        r = self._call("registration", {**self._ids(), "ALIASID": alias_id})
        r.outcome = self._generic_outcome(r)
        return r

    def build_payment(self, *, unique_id: str, debit_account: str, credit_account: str, ifsc: str,
                      amount, txn_type: str, payee_name: str, remarks: str = "",
                      workflow_required: bool = True, bene_lei: str = "") -> dict:
        """Validated Transaction request. Raises ValueError before anything is sent."""
        if not _ALNUM_RE.match(unique_id or "") or len(unique_id) > 40:
            raise ValueError("unique_id must be 1-40 letters/digits")
        if txn_type not in TXN_TYPES:
            raise ValueError(f"txn_type must be one of {', '.join(TXN_TYPES)}")
        debit_account, credit_account = _s(debit_account), _s(credit_account)
        if not debit_account.isdigit() or len(debit_account) > 34:
            raise ValueError("debit account must be digits")
        if not _ALNUM_RE.match(credit_account) or len(credit_account) > 34:
            raise ValueError("credit account must be 1-34 letters/digits")
        ifsc = ICICI_FT_IFSC if txn_type == "TPA" else _s(ifsc).upper()
        if not _IFSC_RE.match(ifsc):
            raise ValueError("IFSC is not valid")
        name = clean_text(payee_name, 80)
        if not name:
            raise ValueError("payee name is required")
        payload = {
            **self._ids(), "UNIQUEID": unique_id, "DEBITACC": debit_account, "CREDITACC": credit_account,
            "IFSC": ifsc, "AMOUNT": format_amount(amount), "CURRENCY": "INR", "TXNTYPE": txn_type,
            "PAYEENAME": name, "REMARKS": clean_text(remarks, NEFT_REMARKS_MAX if txn_type == "RGS" else 255),
            "WORKFLOW_REQD": "Y" if workflow_required else "N",
        }
        if bene_lei:
            if not re.match(r"^[A-Za-z0-9]{20}$", bene_lei):
                raise ValueError("beneficiary LEI must be 20 letters/digits")
            payload["BENLEI"] = bene_lei
        return payload

    def pay(self, payload: dict) -> CibResult:
        """Send ONE payment built by build_payment(). Never retried here."""
        r = self._call("transaction", payload)
        if not r.error:
            r.outcome = interpret_payment(r.data)
        return r

    def transaction_status(self, unique_id: str) -> CibResult:
        r = self._call("inquiry", {**self._ids(with_name=False), "UNIQUEID": unique_id})
        if not r.error:
            r.outcome = interpret_payment(r.data)
        return r

    def neft_status(self, utr: str) -> CibResult:
        r = self._call("neft_status", {**self._ids(with_name=False), "UTRNUMBER": utr})
        if not r.error:
            r.outcome = interpret_neft(r.data)
        return r

    def balance(self, account_no: str) -> tuple[CibResult, Decimal | None]:
        r = self._call("balance", {**self._ids(with_name=False), "ACCOUNTNO": _s(account_no)})
        r.outcome = self._generic_outcome(r)
        return r, (_parse_decimal(r.data.get("EFFECTIVEBAL")) if r.ok else None)

    @staticmethod
    def parse_records(data: dict) -> list[StatementRow]:
        recs = data.get("RECORD") or []
        if isinstance(recs, dict):
            recs = [recs]
        rows = []
        for rec in recs:
            if not isinstance(rec, dict):
                continue
            value_dt = _parse_dt(rec.get("VALUEDATE"), ("%d-%m-%Y",))
            rows.append(StatementRow(
                transaction_id=_s(rec.get("TRANSACTIONID")),
                txn_datetime=_parse_dt(rec.get("TXNDATE"), ("%d-%m-%Y %H:%M:%S", "%d-%m-%Y")),
                value_date=value_dt.date() if value_dt else None,
                type=_s(rec.get("TYPE")).upper(),
                amount=_parse_decimal(rec.get("AMOUNT")) or Decimal("0"),
                balance=_parse_decimal(rec.get("BALANCE")),
                remarks=_s(rec.get("REMARKS")),
                cheque_no=_s(rec.get("CHEQUENO")),
            ))
        return rows

    def statement(self, account_no: str, from_date: date, to_date: date) -> tuple[CibResult, list[StatementRow]]:
        """Up to 2000 rows. If the bank says there are more, use statement_all()."""
        r = self._call("statement", {**self._ids(with_name=False), "ACCOUNTNO": _s(account_no),
                                     "FROMDATE": from_date.strftime("%d-%m-%Y"),
                                     "TODATE": to_date.strftime("%d-%m-%Y")})
        r.outcome = self._generic_outcome(r)
        return r, (self.parse_records(r.data) if r.ok else [])

    def statement_page(self, account_no: str, from_date: date, to_date: date,
                       last_trid: str = "") -> tuple[CibResult, list[StatementRow], str]:
        """200 rows per call. Returns the LASTTRID to pass next ("" when there are no more pages)."""
        r = self._call("statement_page", {**self._ids(with_name=False), "ACCOUNTNO": _s(account_no),
                                          "FROMDATE": from_date.strftime("%d-%m-%Y"),
                                          "TODATE": to_date.strftime("%d-%m-%Y"),
                                          "CONFLG": "Y" if last_trid else "N", "LASTTRID": last_trid})
        r.outcome = self._generic_outcome(r)
        if not r.ok:
            return r, [], ""
        return r, self.parse_records(r.data), _s(r.data.get("LASTTRID"))

    def statement_all(self, account_no: str, from_date: date, to_date: date,
                      max_pages: int = 60) -> tuple[CibResult, list[StatementRow]]:
        """Whole statement through the pagination API (up to max_pages × 200 rows)."""
        rows, last, seen = [], "", set()
        for _ in range(max_pages):
            r, page, nxt = self.statement_page(account_no, from_date, to_date, last)
            if not r.ok:
                return r, rows
            rows.extend(page)
            if not nxt or nxt in seen:
                return r, rows
            seen.add(nxt)
            last = nxt
        r.outcome = Outcome.ERROR
        r.error = f"statement has more than {max_pages} pages; use a shorter date range"
        return r, rows
