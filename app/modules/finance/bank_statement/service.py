"""
Bank Statement Import + petty cash docket linking.

Statement format (one row = one bank line; the frontend parses xlsx / xls / csv
into plain rows and posts them here):

    DATE | BY-DR | TO-CR | DR | CR | BALANCE | DESC | CR-DR | SITE | REF NO (optional)

Row payload keys: rowNo, date, byDr, toCr, dr, cr, balance, desc, crDr, site, refNo

* Bank account  = bank_cash (Master > Bank/Cash), type BANK, chosen at upload.
* SITE          = projects.project_code. Blank SITE is allowed (line is stored
                  but never offered to a petty cash docket). A SITE must be a
                  project linked to the bank account.
* Duplicates    = same account + date + direction + amount + balance + DESC +
                  parties + ref → skipped (in DB or earlier in the same file).
* DR = outgoing payment, CR = incoming receipt. Only DR lines can be linked to a
  petty cash expense docket, and only one docket per line.

Permissions: super admin, or bank_statement.VIEW / EDIT in at least one project
linked to the bank account. Linking from a docket uses the docket's own
petty_cash creator rule.
"""

from app.utils.date_utils import created_ts
from app.utils.pagination import set_pagination
import hashlib
import json
import logging
import re
from datetime import datetime, date, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from flask import g
from sqlalchemy import String, and_, case, cast, func, or_

from app.extensions import db
from app.utils.pagination import paginate_query
from app.response import res
from app.models.bankCash import BankCash, BankCashProject
from app.models.bankStatement import BankStatementBatch, BankTransaction, BankTransactionLink, BankTransactionLog
from app.models.project import Project
from app.models.user import User

log = logging.getLogger(__name__)

PAGE = "bank_statement"
MAX_ROWS = 10000
_TWO = Decimal("0.01")

_DATE_FORMATS = (
    "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y/%m/%d",
    "%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y", "%d-%b-%y", "%d/%m/%y", "%d-%m-%y",
)
_DIR_ALIASES = {"dr": "DR", "debit": "DR", "d": "DR", "withdrawal": "DR",
                "cr": "CR", "credit": "CR", "c": "CR", "deposit": "CR"}
_UPI_RE = re.compile(r"(?<![A-Z])UPI(?![A-Z])", re.I)


class LinkError(Exception):
    """Business-rule failure while linking a bank transaction to a docket (→ 400)."""


# ══════════════════════════════════════════════════════════════════
# helpers
# ══════════════════════════════════════════════════════════════════

def _s(v):
    return "" if v is None else str(v).strip()


def _key(v):
    return re.sub(r"[\s_\-./]", "", _s(v).lower())


def _fmt(d):
    if d is None:
        return None
    if isinstance(d, datetime):
        return d.strftime("%Y-%m-%d %H:%M")
    return d.strftime("%Y-%m-%d")


def _num(d):
    return float(d) if d is not None else None


def _parse_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    raw = _s(v)
    if not raw:
        return None
    raw = raw.split("T")[0].split(" 00:00")[0].strip()
    for fmt in _DATE_FORMATS:
        try:
            d = datetime.strptime(raw, fmt).date()
            if 1900 <= d.year <= 9999:
                return d
        except ValueError:
            continue
    return None


def _parse_amount(v, allow_negative=False):
    """Returns (Decimal|None, error|None). Blank → None."""
    raw = _s(v).replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    if raw in ("", "-"):
        return None, None
    neg = False
    if raw.startswith("(") and raw.endswith(")"):
        raw, neg = raw[1:-1], True
    if raw.upper().endswith(("DR", "CR")):        # "300000 CR" style balances
        if raw.upper().endswith("DR"):
            neg = True
        raw = raw[:-2].strip()
    try:
        amt = Decimal(raw)
    except InvalidOperation:
        return None, f"'{_s(v)}' is not a valid number"
    if neg:
        amt = -amt
    if amt < 0 and not allow_negative:
        return None, "cannot be negative"
    return amt.quantize(_TWO, rounding=ROUND_HALF_UP), None


def _norm_text(v):
    return re.sub(r"\s+", " ", _s(v)).upper()


def _dedupe_key(account_id, d, ttype, amount, balance, desc, by_dr, to_cr, ref):
    parts = [str(account_id), _fmt(d), ttype, f"{amount:.2f}",
             "" if balance is None else f"{balance:.2f}",
             _norm_text(desc), _norm_text(by_dr), _norm_text(to_cr), _norm_text(ref)]
    return hashlib.sha256("|".join(parts).encode()).hexdigest()


def _is_upi(*texts):
    return any(_UPI_RE.search(t or "") for t in texts)


def _user_id():
    return g.current_user.get("id") if hasattr(g, "current_user") else None


def _username(uid):
    if not uid:
        return None
    u = User.query.get(uid)
    return u.username if u else None


# ── permissions ──────────────────────────────────────────────────

def _is_super(user_id):
    u = User.query.get(user_id) if user_id else None
    return bool(u and u.global_role and u.global_role.name == "super_admin")


def _perm_projects(user_id, action):
    """Project ids where the user holds bank_statement.<action> (EDIT implies VIEW). None = all."""
    if _is_super(user_id):
        return None
    from app.models.project_role import ProjectUserRole
    from app.modules.setting.permission_service import get_user_permissions
    out = set()
    pids = {pid for (pid,) in db.session.query(ProjectUserRole.project_id)
            .filter(ProjectUserRole.user_id == user_id, ProjectUserRole.project_id.isnot(None)).distinct()}
    for pid in pids:
        try:
            perms = get_user_permissions(pid, user_id) or {}
        except Exception:
            db.session.rollback()
            log.warning("permission lookup failed (project %s)", pid, exc_info=True)
            perms = {}
        if perms.get(f"{PAGE}.EDIT") or (action == "VIEW" and perms.get(f"{PAGE}.VIEW")):
            out.add(pid)
    return out


def _account_project_ids(account_id):
    return {pid for (pid,) in db.session.query(BankCashProject.project_id).filter_by(bank_cash_id=account_id)}


def _can_account(user_id, account_id, action):
    allowed = _perm_projects(user_id, action)
    return allowed is None or bool(allowed & _account_project_ids(account_id))


def _allowed_account_ids(user_id, action):
    """None = all accounts (super admin)."""
    allowed = _perm_projects(user_id, action)
    if allowed is None:
        return None
    if not allowed:
        return set()
    return {aid for (aid,) in db.session.query(BankCashProject.bank_cash_id)
            .filter(BankCashProject.project_id.in_(allowed)).distinct()}


def _bank_account(account_id):
    try:
        account_id = int(account_id)
    except (TypeError, ValueError):
        return None, res("bankAccountId required", [], 400)
    acc = BankCash.query.get(account_id)
    if not acc:
        return None, res("Bank account not found", [], 404)
    if (acc.type or "").upper() != "BANK":
        return None, res(f"{acc.bank_code} is a {acc.type} account — statements can be imported only for BANK accounts", [], 400)
    return acc, None


def _audit(txn, action, user_id, doc=None, note=None):
    spec = _kind_of(doc)[1] if doc is not None else None
    db.session.add(BankTransactionLog(
        transaction_id=txn.id,
        doc_type=spec["doc_type"] if spec else None,
        docket_id=doc.id if doc is not None else None,
        docket_no=(spec["no"](doc) if doc is not None else None),
        action=action, note=(note or "")[:255] or None, action_by=user_id,
    ))


def _txn_payload(t, with_link=False):
    out = {
        "id":              t.id,
        "bankAccountId":   t.bank_account_id,
        "bankCode":        t.bank_account.bank_code if t.bank_account else None,
        "batchId":         t.import_batch_id,
        "rowNo":           t.row_no,
        "date":            _fmt(t.transaction_date),
        "byDr":            t.by_dr,
        "toCr":            t.to_cr,
        "dr":              _num(t.debit_amount),
        "cr":              _num(t.credit_amount),
        "balance":         _num(t.balance),
        "desc":            t.description,
        "type":            t.transaction_type,
        "amount":          _num(t.debit_amount if t.transaction_type == "DR" else t.credit_amount),
        "site":            t.site_code,
        "refNo":           t.reference_number,
        "isUpi":           bool(t.is_upi),
        "status":          _status_for(t),
        "mapped":          _num(_mapped_amount(t)),
        "remaining":       _num(_line_amount(t) - _mapped_amount(t)),
        "mappedType":      _mapped_kind(t),                     # docket / receipt / payment / contra, or None
        "createdTs":       created_ts(t.created_at),
    }
    if with_link:
        ca = _counter_account(t)
        out.update({
            "mapTo":        _map_to(t),                          # what the Map button creates
            "counterAccount": {"id": ca.id, "code": ca.bank_code, "type": ca.type} if ca is not None else None,
            "links":        [x for x in (_link_payload(l) for l in t.links) if x],   # every document it is mapped to
            "reconciledAt": _fmt(t.reconciled_at),
        })
    return out


# ══════════════════════════════════════════════════════════════════
# VALIDATION (shared by preview + import)
# ══════════════════════════════════════════════════════════════════

def _validate_rows(rows, account):
    linked_sites = {
        code.upper(): code for (code,) in
        db.session.query(Project.project_code)
        .join(BankCashProject, BankCashProject.project_id == Project.id)
        .filter(BankCashProject.bank_cash_id == account.id)
    }
    site_inputs = {_s(r.get("site")).upper() for r in rows if _s(r.get("site"))}
    all_sites = {}
    if site_inputs:
        all_sites = {c.upper(): c for (c,) in db.session.query(Project.project_code)
                     .filter(func.upper(Project.project_code).in_(site_inputs))}

    out, keys = [], []
    for i, r in enumerate(rows, start=1):
        raw = {k: _s(r.get(k)) for k in ("date", "byDr", "toCr", "dr", "cr", "balance", "desc", "crDr", "site", "refNo")}
        errs = []

        d = _parse_date(raw["date"])
        if not raw["date"]:
            errs.append("DATE is required")
        elif not d:
            errs.append(f"Invalid DATE '{raw['date']}' (use DD-MM-YYYY)")

        dr, e1 = _parse_amount(raw["dr"])
        cr, e2 = _parse_amount(raw["cr"])
        bal, e3 = _parse_amount(raw["balance"], allow_negative=True)
        if e1: errs.append(f"DR {e1}")
        if e2: errs.append(f"CR {e2}")
        if e3: errs.append(f"BALANCE {e3}")
        dr = dr or Decimal("0")
        cr = cr or Decimal("0")

        ttype = _DIR_ALIASES.get(_key(raw["crDr"])) if raw["crDr"] else None
        if raw["crDr"] and not ttype:
            errs.append(f"CR-DR must be DR or CR (got '{raw['crDr']}')")
        if not (e1 or e2):
            if dr > 0 and cr > 0:
                errs.append("Fill either DR or CR, not both")
            elif dr == 0 and cr == 0:
                errs.append("DR or CR amount is required")
            else:
                by_amount = "DR" if dr > 0 else "CR"
                if ttype and ttype != by_amount:
                    errs.append(f"CR-DR says {ttype} but the amount is in the {by_amount} column")
                ttype = ttype or by_amount

        site = None
        if raw["site"]:
            su = raw["site"].upper()
            if su in linked_sites:
                site = linked_sites[su]
            elif su in all_sites:
                errs.append(f"SITE '{raw['site']}' is not linked to bank account {account.bank_code} (Master > Bank/Cash)")
            else:
                errs.append(f"SITE '{raw['site']}' not found — use the project code")

        for k, label, n in (("desc", "DESC", 500), ("byDr", "BY-DR", 200), ("toCr", "TO-CR", 200), ("refNo", "REF NO", 100)):
            if len(raw[k]) > n:
                errs.append(f"{label} is longer than {n} characters")

        amount = dr if ttype == "DR" else cr
        key = None
        if not errs:
            key = _dedupe_key(account.id, d, ttype, amount, bal, raw["desc"], raw["byDr"], raw["toCr"], raw["refNo"])
            keys.append(key)

        out.append({
            "rowNo":   r.get("rowNo") or i,
            **raw,
            "status":  "error" if errs else "valid",
            "errors":  errs,
            "_parsed": None if errs else {
                "date": d, "dr": dr, "cr": cr, "balance": bal, "type": ttype, "amount": amount,
                "site": site, "key": key,
                "isUpi": _is_upi(raw["desc"], raw["byDr"], raw["toCr"], raw["refNo"]),
            },
        })

    existing = set()
    for i in range(0, len(keys), 1000):
        chunk = keys[i:i + 1000]
        existing |= {k for (k,) in db.session.query(BankTransaction.dedupe_key)
                     .filter(BankTransaction.bank_account_id == account.id, BankTransaction.dedupe_key.in_(chunk))}
    seen = {}
    for r in out:
        p = r["_parsed"]
        if not p:
            continue
        if p["key"] in existing:
            r["status"] = "duplicate"
            r["errors"] = ["Already imported earlier (same date, amount, balance and description)"]
        elif p["key"] in seen:
            r["status"] = "duplicate"
            r["errors"] = [f"Same as row {seen[p['key']]} in this file"]
        else:
            seen[p["key"]] = r["rowNo"]
        r["type"] = p["type"]
        r["siteCode"] = p["site"]
        r["isUpi"] = p["isUpi"]
        r["parsedDate"] = _fmt(p["date"])
    return out


def _summary(out):
    valid = [r for r in out if r["status"] == "valid"]
    dates = [r["_parsed"]["date"] for r in valid]
    return {
        "totalRows":   len(out),
        "valid":       len(valid),
        "duplicate":   sum(1 for r in out if r["status"] == "duplicate"),
        "error":       sum(1 for r in out if r["status"] == "error"),
        "totalDebit":  float(sum((r["_parsed"]["dr"] for r in valid), Decimal("0"))),
        "totalCredit": float(sum((r["_parsed"]["cr"] for r in valid), Decimal("0"))),
        "noSite":      sum(1 for r in valid if not r["_parsed"]["site"]),
        "fromDate":    _fmt(min(dates)) if dates else None,
        "toDate":      _fmt(max(dates)) if dates else None,
    }


def _public(out):
    return [{k: v for k, v in r.items() if k != "_parsed"} for r in out]


def _precheck(data, user_id, action):
    acc, err = _bank_account(data.get("bankAccountId"))
    if err:
        return None, None, err
    if not _can_account(user_id, acc.id, action):
        return None, None, res("You do not have Bank Statement permission for this account", [], 403)
    rows = data.get("rows") or []
    if not isinstance(rows, list) or not rows:
        return None, None, res("No rows found in the file", [], 400)
    if len(rows) > MAX_ROWS:
        return None, None, res(f"Too many rows ({len(rows)}). Max {MAX_ROWS} per upload — split the file.", [], 400)
    return acc, rows, None


# ══════════════════════════════════════════════════════════════════
# STATEMENT APIs
# ══════════════════════════════════════════════════════════════════

def get_accounts(user_id):
    """BANK accounts the user may work with, with linked sites."""
    try:
        allowed = _allowed_account_ids(user_id, "VIEW")
        q = BankCash.query.filter(func.upper(BankCash.type) == "BANK")
        if allowed is not None:
            if not allowed:
                return res("Accounts fetched", [], 200)
            q = q.filter(BankCash.id.in_(allowed))
        out = []
        for a in q.order_by(BankCash.bank_code).all():
            sites = [c for (c,) in db.session.query(Project.project_code)
                     .join(BankCashProject, BankCashProject.project_id == Project.id)
                     .filter(BankCashProject.bank_cash_id == a.id)
                     .order_by(Project.project_code)]
            out.append({
                "id": a.id, "bankCode": a.bank_code,
                "name": a.bank_holder_name or a.bank_name or "",
                "bankName": a.bank_name, "accountNo": a.bank_account_number,
                "sites": sites,
                "canImport": _can_account(user_id, a.id, "EDIT"),
                "cibEnabled": bool(a.cib_enabled),      # ICICI Corporate API: statement can be fetched
            })
        return res("Accounts fetched", out, 200)
    except Exception as e:
        return res(str(e), [], 500)


def validate_statement(data, user_id):
    try:
        acc, rows, err = _precheck(data, user_id, "VIEW")
        if err:
            return err
        out = _validate_rows(rows, acc)
        return res("Validated", {"summary": _summary(out), "rows": _public(out)}, 200)
    except Exception as e:
        return res(str(e), [], 500)


def import_statement(data, user_id):
    """All valid, non-duplicate rows are inserted in ONE transaction with the batch."""
    try:
        acc, rows, err = _precheck(data, user_id, "EDIT")
        if err:
            return err
        # serialise imports per account so two users uploading the same file
        # cannot both pass the duplicate check
        db.session.query(BankCash.id).filter(BankCash.id == acc.id).with_for_update().first()

        out = _validate_rows(rows, acc)
        summ = _summary(out)
        valid = [r for r in out if r["status"] == "valid"]
        if not valid:
            db.session.rollback()
            return res("Nothing to import — every row is a duplicate or has errors",
                       {"summary": summ, "rows": _public(out), "batch": None}, 400)

        batch = BankStatementBatch(
            bank_account_id=acc.id,
            file_name=_s(data.get("fileName"))[:255] or None,
            total_rows=summ["totalRows"], imported_count=summ["valid"],
            skipped_count=summ["duplicate"], failed_count=summ["error"],
            from_date=_parse_date(summ["fromDate"]), to_date=_parse_date(summ["toDate"]),
            total_debit=Decimal(str(summ["totalDebit"])), total_credit=Decimal(str(summ["totalCredit"])),
            created_by=user_id,
        )
        db.session.add(batch)
        db.session.flush()
        for r in valid:
            p = r["_parsed"]
            db.session.add(BankTransaction(
                bank_account_id=acc.id, import_batch_id=batch.id, row_no=r["rowNo"] if isinstance(r["rowNo"], int) else None,
                transaction_date=p["date"], by_dr=r["byDr"] or None, to_cr=r["toCr"] or None,
                debit_amount=p["dr"], credit_amount=p["cr"], balance=p["balance"],
                description=r["desc"] or None, transaction_type=p["type"], site_code=p["site"],
                reference_number=r["refNo"] or None, is_upi=p["isUpi"], dedupe_key=p["key"],
                reconciliation_status="Unreconciled", created_by=user_id,
            ))
        db.session.commit()
        for r in valid:
            r["status"] = "imported"
        msg = f"{summ['valid']} imported"
        if summ["duplicate"]:
            msg += f", {summ['duplicate']} skipped as duplicates"
        if summ["error"]:
            msg += f", {summ['error']} failed"
        return res(msg, {"summary": summ, "rows": _public(out), "batch": _batch_payload(batch)}, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def _batch_payload(b):
    return {
        "id": b.id, "bankAccountId": b.bank_account_id,
        "bankCode": b.bank_account.bank_code if b.bank_account else None,
        "fileName": b.file_name, "totalRows": b.total_rows,
        "imported": b.imported_count, "skipped": b.skipped_count, "failed": b.failed_count,
        "fromDate": _fmt(b.from_date), "toDate": _fmt(b.to_date),
        "totalDebit": _num(b.total_debit), "totalCredit": _num(b.total_credit),
        "status": b.status,
        "createdBy": b.creator.username if b.creator else None, "createdAt": _fmt(b.created_at),
        "createdTs": created_ts(b.created_at),
        "revertedBy": b.reverter.username if b.reverter else None, "revertedAt": _fmt(b.reverted_at),
    }


def list_batches(args, user_id):
    try:
        allowed = _allowed_account_ids(user_id, "VIEW")
        q = BankStatementBatch.query
        if args.get("bankAccountId"):
            q = q.filter(BankStatementBatch.bank_account_id == int(args["bankAccountId"]))
        if allowed is not None:
            if not allowed:
                return res("History fetched", [], 200)
            q = q.filter(BankStatementBatch.bank_account_id.in_(allowed))
        batches = paginate_query(q.order_by(BankStatementBatch.id.desc()))[0]
        linked = dict(db.session.query(BankTransaction.import_batch_id, func.count(BankTransaction.id))
                      .filter(BankTransaction.import_batch_id.in_([b.id for b in batches] or [0]),
                              _status_filter("Mapped"))
                      .group_by(BankTransaction.import_batch_id))
        out = []
        for b in batches:
            p = _batch_payload(b)
            p["linkedCount"] = linked.get(b.id, 0)
            out.append(p)
        return res("History fetched", out, 200)
    except Exception as e:
        return res(str(e), [], 500)


def revert_batch(batch_id, user_id):
    """Undo an import — only while none of its lines is linked to a docket."""
    try:
        b = BankStatementBatch.query.get(batch_id)
        if not b:
            return res("Import not found", [], 404)
        if not _can_account(user_id, b.bank_account_id, "EDIT"):
            return res("You do not have Bank Statement permission for this account", [], 403)
        if b.status == "Reverted":
            return res("Import already reverted", [], 400)
        # lock the batch's lines so no docket can link one while we delete them
        locked = [t.id for t in BankTransaction.query.filter(BankTransaction.import_batch_id == b.id)
                  .with_for_update().all()]
        busy = (BankTransactionLink.query.filter(BankTransactionLink.transaction_id.in_(locked or [0]))
                .with_entities(func.count(func.distinct(BankTransactionLink.transaction_id))).scalar() or 0)
        if busy:
            return res(f"{busy} transaction(s) of this import are linked to dockets / receipts / payments "
                       "— unlink them first", [], 400)
        n = BankTransaction.query.filter_by(import_batch_id=b.id).delete(synchronize_session=False)
        b.status = "Reverted"
        b.reverted_by = user_id
        b.reverted_at = datetime.utcnow()
        db.session.commit()
        return res(f"Import reverted — {n} transactions removed", _batch_payload(b), 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)


def _column_sql():
    """{column: (text shown in the column's filter, value it sorts by)} of the Transactions table."""
    T, L = BankTransaction, BankTransactionLink
    text = lambda c: func.coalesce(func.nullif(c, ""), "-")
    money = lambda c: func.coalesce(cast(c, String), "-")
    mapped, amount = _mapped_sql(), _line_amount_sql()
    # one line is mapped to one type of document only, so any of its links tells the type
    doc = (db.session.query(func.min(case((L.docket_id.isnot(None), "Docket"), (L.receipt_id.isnot(None), "Receipt"),
                                          (L.payment_id.isnot(None), "Payment"), else_="Contra")))
           .filter(L.transaction_id == T.id).correlate(T).scalar_subquery())
    linked = func.coalesce(doc, "-")
    bank = (db.session.query(BankCash.bank_code).filter(BankCash.id == T.bank_account_id)
            .correlate(T).scalar_subquery())
    return {
        # days are written as on the screen: 24 Nov 2026
        "date": (func.to_char(T.transaction_date, "DD Mon YYYY"), T.transaction_date),
        "bankCode": (text(bank), func.lower(bank)),
        "byDr": (text(T.by_dr), func.lower(T.by_dr)),
        "toCr": (text(T.to_cr), func.lower(T.to_cr)),
        "dr": (money(T.debit_amount), T.debit_amount),
        "cr": (money(T.credit_amount), T.credit_amount),
        "balance": (money(T.balance), T.balance),
        "desc": (text(T.description), func.lower(T.description)),
        "site": (text(T.site_code), T.site_code),
        "status": (case((mapped <= 0, STATUS_NONE), (mapped >= amount, STATUS_FULL), else_=STATUS_PART),
                   case((mapped <= 0, 0), (mapped >= amount, 2), else_=1)),
        "mappedType": (linked, linked),
        # created_at is UTC; the day is the Indian one, as on the screen
        "createdTs": (func.to_char(T.created_at + timedelta(hours=5, minutes=30), "DD Mon YYYY"), T.created_at),
    }


def _filtered_transactions(args, user_id, skip_column=None):
    """The lines the user may see that pass every filter: the boxes above the table and the
    column filters (colFilters = JSON {column: [ticked values]}). None = no account allowed."""
    allowed = _allowed_account_ids(user_id, "VIEW")
    q = BankTransaction.query
    if allowed is not None:
        if not allowed:
            return None
        q = q.filter(BankTransaction.bank_account_id.in_(allowed))
    if args.get("bankAccountId"):
        q = q.filter(BankTransaction.bank_account_id == int(args["bankAccountId"]))
    if args.get("batchId"):
        q = q.filter(BankTransaction.import_batch_id == int(args["batchId"]))
    if args.get("site"):
        q = q.filter(func.upper(BankTransaction.site_code) == args["site"].upper())
    if args.get("type") in ("DR", "CR"):
        q = q.filter(BankTransaction.transaction_type == args["type"])
    st_filter = _status_filter(args.get("status"))
    if st_filter is not None:
        q = q.filter(st_filter)
    if args.get("fromDate"):
        q = q.filter(BankTransaction.transaction_date >= args["fromDate"])
    if args.get("toDate"):
        q = q.filter(BankTransaction.transaction_date <= args["toDate"])
    if args.get("search"):
        t = f"%{args['search']}%"
        q = q.filter(or_(BankTransaction.description.ilike(t), BankTransaction.by_dr.ilike(t),
                         BankTransaction.to_cr.ilike(t), BankTransaction.reference_number.ilike(t)))
    if args.get("colFilters"):
        columns = _column_sql()
        for name, values in json.loads(args["colFilters"]).items():
            if values and name in columns and name != skip_column:
                q = q.filter(columns[name][0].in_([str(v) for v in values]))
    return q


def transaction_column_values(args, user_id):
    """Every value of one column over the whole list (not one page), for its filter drop-down.
    The other filters apply, the column's own does not, as in Excel."""
    try:
        name = args.get("column")
        columns = _column_sql()
        if name not in columns:
            return res("Unknown column", [], 400)
        q = _filtered_transactions(args, user_id, skip_column=name)
        if q is None:
            return res("Values fetched", [], 200)
        shown, sort = columns[name]
        # the id keeps the lines in the query: a column made of a subquery alone drops them when nothing filters the list
        sub = q.with_entities(BankTransaction.id, shown.label("v"), sort.label("s")).subquery()
        rows = db.session.query(sub.c.v).group_by(sub.c.v).order_by(func.min(sub.c.s).nulls_first(), sub.c.v).all()
        return res("Values fetched", [r[0] for r in rows], 200)
    except Exception as e:
        return res(str(e), [], 500)


def list_transactions(args, user_id):
    try:
        q = _filtered_transactions(args, user_id)
        if q is None:
            return res("Transactions fetched", {"list": [], "total": 0, "totals": {"dr": 0, "cr": 0, "net": 0}}, 200)
        # Totals over the whole filtered set (not just this page)
        cnt, dr_sum, cr_sum = q.with_entities(
            func.count(BankTransaction.id),
            func.coalesce(func.sum(BankTransaction.debit_amount), 0),
            func.coalesce(func.sum(BankTransaction.credit_amount), 0),
        ).order_by(None).first()
        total = int(cnt or 0)
        totals = {"dr": float(dr_sum or 0), "cr": float(cr_sum or 0),
                  "net": round(float(cr_sum or 0) - float(dr_sum or 0), 2)}
        page = max(int(args.get("page") or 1), 1)
        size = min(max(int(args.get("limit") or args.get("pageSize") or 50), 1), 500)
        order = [BankTransaction.transaction_date.desc(), BankTransaction.id.desc()]
        sort_by = _column_sql().get(args.get("sortBy"))
        if sort_by is not None:
            order.insert(0, sort_by[1].desc().nulls_last() if args.get("sortDir") == "desc"
                         else sort_by[1].asc().nulls_first())
            if args.get("sortBy") == "date" and args.get("sortDir") != "desc":
                order = [BankTransaction.transaction_date.asc(), BankTransaction.id.asc()]   # oldest line first within a day too
        rows = (q.order_by(*order)
                .offset((page - 1) * size).limit(size).all())
        set_pagination(total, page, size)  # standard top-level "pagination"
        return res("Transactions fetched", {"list": [_txn_payload(t, with_link=True) for t in rows],
                                            "total": total, "totals": totals,
                                            "page": page, "pageSize": size}, 200)
    except Exception as e:
        return res(str(e), [], 500)


def get_transaction(txn_id, user_id):
    """One statement line with its mappings — the Map button opens a new receipt / payment with it."""
    try:
        t = BankTransaction.query.get(txn_id)
        if not t:
            return res("Transaction not found", [], 404)
        if not _can_account(user_id, t.bank_account_id, "VIEW"):
            return res("Access denied", [], 403)
        p = _txn_payload(t, with_link=True)
        p["available"] = p["remaining"]
        return res("Transaction fetched", p, 200)
    except Exception as e:
        return res(str(e), [], 500)


def transaction_history(txn_id, user_id):
    try:
        t = BankTransaction.query.get(txn_id)
        if not t:
            return res("Transaction not found", [], 404)
        if not _can_account(user_id, t.bank_account_id, "VIEW"):
            return res("Access denied", [], 403)
        logs = BankTransactionLog.query.filter_by(transaction_id=t.id).order_by(BankTransactionLog.id).all()
        return res("History fetched", {
            "transaction": _txn_payload(t, with_link=True),
            "importedBy": _username(t.created_by), "importedAt": _fmt(t.created_at),
            "history": [{"action": l.action, "docType": (l.doc_type or "DOCKET") if l.docket_id else None,
                         "docketId": l.docket_id, "docketNo": l.docket_no, "note": l.note,
                         "by": l.user.username if l.user else None, "at": _fmt(l.action_at)} for l in logs],
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def update_transaction_site(txn_id, data, user_id):
    """Set / change / clear SITE on one imported line (e.g. missed in the file).
    Site must be a project linked to the account; locked once a docket holds the line."""
    try:
        t = BankTransaction.query.filter_by(id=txn_id).with_for_update().first()
        if not t:
            return res("Transaction not found", [], 404)
        if not _can_account(user_id, t.bank_account_id, "EDIT"):
            return res("You do not have edit access to this bank account's statements", [], 403)
        if t.links:
            return res("This line is already linked to a document — unlink it there before changing the site", [], 400)

        site = _s(data.get("site")).upper() or None
        if site:
            project = (Project.query.join(BankCashProject, BankCashProject.project_id == Project.id)
                       .filter(BankCashProject.bank_cash_id == t.bank_account_id,
                               func.upper(Project.project_code) == site).first())
            if not project:
                return res(f"Site {site} is not linked to this bank account (Master > Bank/Cash)", [], 400)
            site = project.project_code
        old = t.site_code
        if (old or None) == site:
            return res("Site unchanged", _txn_payload(t, with_link=True), 200)
        t.site_code = site
        _audit(t, "SITE", user_id, note=f"Site {old or '(blank)'} -> {site or '(blank)'}")
        db.session.commit()
        return res("Site updated", _txn_payload(t, with_link=True), 200)
    except Exception as e:
        db.session.rollback()
        log.exception("update site failed")
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# DOCUMENT MAPPING — petty cash docket (DR), bill payment (DR), sale receipt (CR)
# One bank line ↔ many documents (BankTransactionLink). Each document maps its
# full amount; a line's links may not add up to more than the line. A mapping is
# reconciled as soon as it is saved. Reject / delete / cancel / unlink removes it.
# ══════════════════════════════════════════════════════════════════

STATUS_NONE, STATUS_PART, STATUS_FULL = "Unreconciled", "Partly reconciled", "Reconciled"


def _kinds():
    from app.models.pettyCashDocketVoucher import PettyCashDocketVoucher
    from app.models.saleReceipt import SaleReceiptMaster
    from app.models.billPaymentReceipt import BillPaymentReceiptMaster
    from app.models.contraEntry import ContraEntryMaster
    return {
        "docket": dict(model=PettyCashDocketVoucher, col="docket_id", rel="docket", type="DR",
                       doc_type="DOCKET", label="docket", page="petty_cash",
                       bank=lambda d: d.bank_cash_id, amount=lambda d: d.total_amount, no=lambda d: d.voucher_no,
                       total_label="Docket total", status=lambda d: d.workflow_status),
        "receipt": dict(model=SaleReceiptMaster, col="receipt_id", rel="receipt", type="CR",
                        doc_type="RECEIPT", label="receipt", page="receipt",
                        bank=lambda d: d.bank_ac_id, amount=lambda d: d.total_amount, no=lambda d: d.receipt_no,
                        total_label="Receipt amount", status=lambda d: "Posted"),
        "payment": dict(model=BillPaymentReceiptMaster, col="payment_id", rel="payment", type="DR",
                        doc_type="PAYMENT", label="payment", page="payment",
                        bank=lambda d: d.bank_ac_id, amount=lambda d: d.total_invoice_amount, no=lambda d: d.receipt_no,
                        total_label="Payment amount", status=lambda d: d.workflow_status),
        # contra: either side — a DR line takes the contra's Cr on this account, a CR line its Dr
        "contra": dict(model=ContraEntryMaster, col="contra_id", rel="contra", type=None,
                       doc_type="CONTRA", label="contra", page="contra",
                       bank=None, amount=lambda d: d.total_amount, no=lambda d: d.voucher_no,
                       total_label="Contra amount", status=lambda d: d.workflow_status),
    }


def _contra_amount_on(entry, t):
    """What a contra moves through this line's account, on the line's side
    (statement DR = money out = contra Cr line; statement CR = money in = contra Dr line)."""
    from app.models.contraEntry import ContraEntryLine
    side = "Cr" if t.transaction_type == "DR" else "Dr"
    rows = ContraEntryLine.query.filter_by(contra_id=entry.id, account_id=t.bank_account_id, dr_cr=side).all()
    col = "credit_amount" if side == "Cr" else "debit_amount"
    return sum((Decimal(str(getattr(r, col) or 0)) for r in rows), Decimal("0")).quantize(_TWO)


_NORM_RE = re.compile(r"[^A-Z0-9]")


def _norm_party(v):
    return _NORM_RE.sub("", (v or "").upper())


_PARTY_RE = re.compile(r"^([A-Z]+?)[^A-Z0-9]*([0-9]{3,})$")   # "ICICI 912", "AXIS-4910", "HDFC_00123"
_NAME_STOP = {"BANK", "LTD", "LIMITED", "OF", "THE", "AC", "ACCOUNT", "CURRENT", "SAVINGS", "CA", "SB", "OD", "CC"}


_ACRONYM_SKIP = {"OF", "THE", "LTD", "LIMITED", "AND", "CO"}


def _name_tokens(*texts):
    """Words that name the bank of an account: 'ICICI Bank Ltd' / 'ICICI257' → {'ICICI'};
    plus the initials of a long name: 'State Bank of India' → 'SBI', 'Punjab National Bank' → 'PNB'."""
    out = set()
    for x in texts:
        words = [w for w in re.split(r"[^A-Z]+", (x or "").upper()) if w]
        for w in words:
            if len(w) >= 3 and w not in _NAME_STOP:
                out.add(w)
        initials = "".join(w[0] for w in words if w not in _ACRONYM_SKIP)
        if len(initials) >= 2:
            out.add(initials)
    return out


def _own_accounts():
    """Every active bank & cash account with what a statement may call it (cached per request)."""
    from flask import g, has_app_context
    cache = getattr(g, "_bs_own_accounts", None) if has_app_context() else None
    if cache is None:
        cache = []
        for a in BankCash.query.filter(func.coalesce(BankCash.status, "Active") == "Active").all():
            cache.append({
                "acc": a,
                "cash": (a.type or "").upper() == "CASH",
                "keys": {k for k in (_norm_party(a.bank_code), _norm_party(a.bank_account_number)) if len(k) >= 3},
                "digits": re.sub(r"[^0-9]", "", a.bank_account_number or "") or re.sub(r"[^0-9]", "", a.bank_code or ""),
                "names": _name_tokens(a.bank_name, a.bank_code),
            })
        if has_app_context():
            g._bs_own_accounts = cache
    return cache


def _match_own(party):
    """The company's own bank / cash account a statement party names, or None.
    Read from the master, nothing hard-coded:
      * exact bank code / account number            'ICICI257', '738205000257'
      * bank name + last digits of the account no.  'ICICI 912', 'AXIS 4910'
      (cash lines are handled in _transfer_of)"""
    k = _norm_party(party)
    if len(k) < 3:
        return None
    accs = _own_accounts()
    hit = [x for x in accs if k in x["keys"]]
    if len(hit) == 1:
        return hit[0]["acc"]
    m = _PARTY_RE.match(k)
    if m:
        name, digits = m.groups()
        hit = [x for x in accs if x["digits"] and x["digits"].endswith(digits)
               and any(n == name or (len(name) >= 3 and (n.startswith(name) or name.startswith(n)))
                       for n in x["names"])]
        if not hit:      # name differs in the master (e.g. a short code) — digits alone, if unique
            hit = [x for x in accs if not x["cash"] and len(digits) >= 4 and x["digits"].endswith(digits)]
        if len(hit) == 1:
            return hit[0]["acc"]
    return None


# cash side of a line: party 'CASH', 'BY CASH', 'CASH KGOF', 'PETTY CASH', 'SELF' (self cheque),
# or a narration like 'CASH DEP …' / 'CASH WDL …' / 'ATM WDL …'
_CASH_PARTY_RE = re.compile(r"(?<![A-Z])(CASH|SELF)(?![A-Z])")
_CASH_DESC_RE = re.compile(r"(?<![A-Z])(CASH\s*(DEP|DEPOSIT|DEPO|WDL|WITHDRAWAL|WITHDRAW|PAID|RECEIVED)|"
                           r"(BY|TO)\s+CASH|SELF\s*(CHQ|CHEQUE|WDL)|ATM\s*(WDL|CASH|WITHDRAWAL)|CSH\s*DEP)(?![A-Z])")


def _cash_account_for(t, party):
    """The CASH account of a cash line: the one the party names ('CASH KGOF'), else the only cash
    account linked to the line's site, else the only cash account. None when it can't be told."""
    cash = [x for x in _own_accounts() if x["cash"]]
    k = _norm_party(party)
    named = [x for x in cash if any(key in k for key in x["keys"])
             or any(n != "CASH" and n in k for n in x["names"])] if k else []
    if len(named) == 1:
        return named[0]["acc"]
    if t.site_code:
        site_ids = {r.bank_cash_id for r in (BankCashProject.query.join(Project, Project.id == BankCashProject.project_id)
                                             .filter(func.upper(Project.project_code) == t.site_code.upper()).all())}
        on_site = [x for x in cash if x["acc"].id in site_ids]
        if len(on_site) == 1:
            return on_site[0]["acc"]
    return cash[0]["acc"] if len(cash) == 1 else None


def _transfer_of(t):
    """(is_transfer, other own account or None) for a statement line.
    Both BY-DR and TO-CR are read (statements are not consistent about which side holds the bank);
    a party that is this statement's own account is skipped. Bank↔bank and bank↔cash lines are
    transfers → contra, not receipt / payment. A cash line is a transfer even when the cash
    account can't be told (the user picks it in the contra)."""
    for party in (t.by_dr, t.to_cr):
        acc = _match_own(party)
        if acc is not None and acc.id != t.bank_account_id:
            return True, acc
    for party in (t.by_dr, t.to_cr):
        if _CASH_PARTY_RE.search((party or "").upper()):
            return True, _cash_account_for(t, party)
    if _CASH_DESC_RE.search((t.description or "").upper()):
        return True, _cash_account_for(t, None)
    return False, None


def _counter_account(t):
    return _transfer_of(t)[1]


def _map_to(t):
    mk = _mapped_kind(t)
    if mk:
        return mk
    if _transfer_of(t)[0]:
        return "contra"
    return "payment" if t.transaction_type == "DR" else "receipt"


def _kind_of(doc):
    for k, spec in _kinds().items():
        if isinstance(doc, spec["model"]):
            return k, spec
    raise LinkError("This document type cannot be mapped to a bank transaction")


def _line_amount(t):
    return Decimal(str((t.debit_amount if t.transaction_type == "DR" else t.credit_amount) or 0)).quantize(_TWO)


def _mapped_amount(t, exclude_link_id=None):
    return sum((Decimal(str(l.amount or 0)) for l in t.links if l.id != exclude_link_id), Decimal("0")).quantize(_TWO)


def _mapped_kind(t, exclude_link_id=None):
    """docket / receipt / payment — the one document type a line is mapped to (None = nothing yet)."""
    for l in t.links:
        if l.id == exclude_link_id:
            continue
        for k, spec in _kinds().items():
            if getattr(l, spec["col"]):
                return k
    return None


def _status_for(t):
    mapped, total = _mapped_amount(t), _line_amount(t)
    if mapped <= 0:
        return STATUS_NONE
    return STATUS_FULL if mapped >= total else STATUS_PART


def _refresh_status(t, user_id):
    """Keep reconciliation_status in step with the mapped total. Caller commits."""
    db.session.flush()
    db.session.expire(t, ["links"])
    st = _status_for(t)
    if st != t.reconciliation_status:
        t.reconciliation_status = st
        if st == STATUS_NONE:
            t.reconciled_by = t.reconciled_at = None
        elif not t.reconciled_at:
            t.reconciled_by, t.reconciled_at = user_id, datetime.utcnow()


# mapped total per line, for SQL filters (no stored counter to drift)
def _mapped_sql():
    return (db.session.query(func.coalesce(func.sum(BankTransactionLink.amount), 0))
            .filter(BankTransactionLink.transaction_id == BankTransaction.id)
            .correlate(BankTransaction).scalar_subquery())


def _line_amount_sql():
    return func.coalesce(BankTransaction.debit_amount, 0) + func.coalesce(BankTransaction.credit_amount, 0)


def _status_filter(st):
    m, a = _mapped_sql(), _line_amount_sql()
    if st == STATUS_FULL:
        return m >= a
    if st == STATUS_PART:
        return and_(m > 0, m < a)
    if st == STATUS_NONE:
        return m == 0
    if st == "Mapped":                      # anything mapped
        return m > 0
    return None


def _link_payload(l):
    for k, spec in _kinds().items():
        if getattr(l, spec["col"]):
            d = getattr(l, spec["rel"])
            return {"linkId": l.id, "docType": k, "docId": getattr(l, spec["col"]),
                    "docNo": spec["no"](d) if d is not None else None,
                    "docStatus": spec["status"](d) if d is not None else None,
                    "amount": _num(l.amount), "linkedAt": _fmt(l.linked_at)}
    return None


def _doc_links(doc, lock=False):
    kind, spec = _kind_of(doc)
    if not getattr(doc, "id", None):
        return []
    q = (BankTransactionLink.query.filter(getattr(BankTransactionLink, spec["col"]) == doc.id)
         .order_by(BankTransactionLink.id))
    return q.with_for_update().all() if lock else q.all()


def _doc_link(doc, lock=False):
    links = _doc_links(doc, lock)
    return links[0] if links else None


def _can_pick(kind, project_code, user_id):
    if _is_super(user_id):
        return True
    if kind in ("docket", "contra"):
        from app.modules.work_flow import is_creator
        return is_creator(project_code, "petty_cash" if kind == "docket" else "contra", user_id)
    from app.middleware.project_guard import _user_has_edit
    return _user_has_edit(project_code, int(user_id), (_kinds()[kind]["page"],))


def available_lines(kind, args, user_id):
    """Lines of this site + bank account (DR for docket / payment, CR for receipt) with money
    left to map. The document being edited (docId) also sees its own line, and every row says
    how much is still available to it."""
    try:
        spec = _kinds().get(kind)
        if not spec:
            return res("Unknown document type", [], 400)
        project_code = args.get("projectCode")
        if not project_code:
            return res("projectCode required", [], 400)
        if not _can_pick(kind, project_code, user_id):
            return res(f"You are not authorized to create {spec['label']}s in {project_code}", [], 403)
        acc, err = _bank_account(args.get("bankCashId"))
        if err:
            return err
        project = Project.query.filter_by(project_code=project_code).first()
        if not project or not BankCashProject.query.filter_by(bank_cash_id=acc.id, project_id=project.id).first():
            return res("This account is not linked to the project", [], 400)

        raw_doc = args.get("docId") or args.get("docketId")
        doc_id = int(raw_doc) if str(raw_doc or "").isdigit() else None
        side = spec["type"] or (args.get("type") or "").upper()
        if side not in ("DR", "CR"):
            return res("type DR or CR required", [], 400)
        q = BankTransaction.query.filter(
            BankTransaction.bank_account_id == acc.id,
            BankTransaction.site_code == project.project_code,        # site filter is mandatory
            BankTransaction.transaction_type == side,
        )
        has_room = _mapped_sql() < _line_amount_sql()
        if doc_id:
            own = (db.session.query(BankTransactionLink.transaction_id)
                   .filter(getattr(BankTransactionLink, spec["col"]) == doc_id))
            q = q.filter(or_(has_room, BankTransaction.id.in_(own)))
        else:
            q = q.filter(has_room)
        kind_f = (args.get("kind") or "all").lower()
        if kind_f == "upi":
            q = q.filter(BankTransaction.is_upi.is_(True))
        elif kind_f == "bank":
            q = q.filter(BankTransaction.is_upi.is_(False))
        if args.get("fromDate"):
            q = q.filter(BankTransaction.transaction_date >= args["fromDate"])
        if args.get("toDate"):
            q = q.filter(BankTransaction.transaction_date <= args["toDate"])
        if args.get("search"):
            t = f"%{args['search']}%"
            q = q.filter(or_(BankTransaction.description.ilike(t), BankTransaction.by_dr.ilike(t),
                             BankTransaction.to_cr.ilike(t), BankTransaction.reference_number.ilike(t)))
        rows = q.order_by(BankTransaction.transaction_date.desc(), BankTransaction.id.desc()).limit(500).all()
        out = []
        for t in rows:
            mk = _mapped_kind(t)
            if mk and mk != kind:
                continue            # mapped to another document type — one line, one type
            p = _txn_payload(t, with_link=True)
            mine = next((l for l in t.links if getattr(l, spec["col"]) == doc_id), None) if doc_id else None
            p["mine"] = mine is not None
            p["available"] = _num(_line_amount(t) - _mapped_amount(t, exclude_link_id=mine.id if mine else None))
            out.append(p)
        return res("Transactions fetched", {"site": project.project_code, "bankCode": acc.bank_code,
                                            "type": side, "list": out}, 200)
    except Exception as e:
        return res(str(e), [], 500)


def available_for_docket(args, user_id):
    return available_lines("docket", args, user_id)


def reserve_line(txn_id, doc, user_id):
    """Map the document to the line (or re-check / re-size an existing mapping) → reconciled.
    Caller commits. Raises LinkError on a rule failure."""
    kind, spec = _kind_of(doc)
    try:
        txn_id = int(txn_id)
    except (TypeError, ValueError):
        raise LinkError("Invalid bank transaction")
    t = BankTransaction.query.filter_by(id=txn_id).with_for_update().first()   # serialises mappings per line
    if not t:
        raise LinkError("Bank transaction not found")
    mode = (getattr(doc, "mode_of_payment", None) or getattr(doc, "payment_mode", None) or "").lower()
    if mode == "cash":
        raise LinkError(f"A Cash {spec['label']} cannot be mapped to a bank transaction")
    if spec["type"] and t.transaction_type != spec["type"]:
        direction = "DR (outgoing)" if spec["type"] == "DR" else "CR (incoming)"
        raise LinkError(f"Only {direction} bank transactions can be mapped to a {spec['label']}")
    if spec["bank"] and t.bank_account_id != spec["bank"](doc):
        raise LinkError(f"The bank transaction belongs to a different bank account than the {spec['label']}")
    if (t.site_code or "").upper() != (doc.project_code or "").upper():
        raise LinkError(f"The bank transaction belongs to site {t.site_code or '(none)'}, not {doc.project_code}")

    if kind == "contra":
        amount = _contra_amount_on(doc, t)
        if amount <= 0:
            side = "Cr (money out of)" if t.transaction_type == "DR" else "Dr (money into)"
            raise LinkError(f"The contra has no {side} {t.bank_account.bank_code} line for this bank "
                            f"{t.transaction_type} line")
    else:
        amount = Decimal(str(spec["amount"](doc) or 0)).quantize(_TWO)
    if amount <= 0:
        raise LinkError(f"{spec['total_label']} must be more than 0 to map a bank transaction")
    link = next((l for l in t.links if getattr(l, spec["col"]) == doc.id), None)
    other_kind = _mapped_kind(t, exclude_link_id=link.id if link else None)
    if other_kind and other_kind != kind:
        raise LinkError(f"This bank line is already mapped to {other_kind}s — one line can be split across several "
                        f"{other_kind}s, but not mixed with {spec['label']}s")
    room = _line_amount(t) - _mapped_amount(t, exclude_link_id=link.id if link else None)
    if amount > room:
        raise LinkError(f"{spec['total_label']} {amount:,.2f} is more than the {room:,.2f} still unmapped on this bank "
                        f"{spec['type']} line of {_line_amount(t):,.2f}")
    if link is None:
        if kind == "contra":       # one line per account; a contra may sit on both statements
            for o in _doc_links(doc, lock=True):
                if o.transaction is not None and o.transaction.bank_account_id == t.bank_account_id:
                    _release_link(o, doc, user_id, "Moved to another bank line")
        elif _doc_link(doc, lock=True) is not None:      # the document sat on another line → move it
            release_line(doc, user_id, "Moved to another bank line")
        link = BankTransactionLink(transaction_id=t.id, amount=amount, linked_by=user_id, linked_at=datetime.utcnow())
        setattr(link, spec["col"], doc.id)
        db.session.add(link)
        _audit(t, "LINK", user_id, doc, f"{amount:,.2f}")
    elif Decimal(str(link.amount)).quantize(_TWO) != amount:
        _audit(t, "AMOUNT", user_id, doc, f"{Decimal(str(link.amount)):,.2f} -> {amount:,.2f}")
        link.amount = amount
    _refresh_status(t, user_id)
    return t


def _release_link(link, doc, user_id, note=None):
    t = BankTransaction.query.filter_by(id=link.transaction_id).with_for_update().first()
    _audit(t, "UNLINK", user_id, doc, note)
    db.session.delete(link)
    _refresh_status(t, user_id)
    return t


def release_line(doc, user_id, note=None, force=False):
    """Remove the document's mapping(s). Caller commits. (force kept for old callers.)"""
    t = None
    for link in _doc_links(doc, lock=True):
        t = _release_link(link, doc, user_id, note)
    return t


def current_line_id(doc):
    link = _doc_link(doc)
    return link.transaction_id if link else None


def reconcile_line(doc, user_id, note=None):
    """Mappings are reconciled when saved; kept so approval hooks stay harmless."""
    link = _doc_link(doc)
    return link.transaction if link else None


def unreconcile_line(doc, user_id, note=None):
    """Reback after approval keeps the mapping (the document comes back for correction)."""
    link = _doc_link(doc)
    return link.transaction if link else None


def sync_line(doc, data, user_id, note="Changed on edit"):
    """Apply the bankTxnId the form sent (only when the key is present):
    '' / null → unmap, same id → re-check / re-size, other id → move. Caller commits."""
    if "bankTxnId" not in data:
        link = _doc_link(doc)                  # amount may have changed — re-check the mapping
        return reserve_line(link.transaction_id, doc, user_id) if link else None
    raw = data.get("bankTxnId")
    new_id = int(raw) if str(raw or "").strip().isdigit() else None
    mode = (getattr(doc, "mode_of_payment", None) or getattr(doc, "payment_mode", None) or "").lower()
    if mode == "cash":
        new_id = None
    cur = current_line_id(doc)
    if cur and cur != new_id:
        release_line(doc, user_id, note)
    if new_id:
        return reserve_line(new_id, doc, user_id)
    return None


def set_receipt_date(receipt):
    """A receipt mapped to a statement line is dated on the bank date, the day the money came in."""
    link = _doc_link(receipt)
    if link is not None and link.transaction is not None and receipt.entry_date != link.transaction.transaction_date:
        receipt.entry_date = link.transaction.transaction_date
    return receipt.entry_date


def line_payload(doc):
    link = _doc_link(doc)
    if not link:
        return None
    p = _txn_payload(link.transaction, with_link=True)
    p["mine"] = True
    p["available"] = _num(_line_amount(link.transaction) - _mapped_amount(link.transaction, exclude_link_id=link.id))
    p["mappedHere"] = _num(link.amount)
    return p


# ── petty cash docket names (kept for existing callers) ──────────

def reserve_for_docket(txn_id, voucher, user_id):
    return reserve_line(txn_id, voucher, user_id)


def release_for_docket(voucher, user_id, note=None):
    return release_line(voucher, user_id, note)


def current_txn_id(voucher):
    return current_line_id(voucher)


def reconcile_for_docket(voucher, user_id):
    return reconcile_line(voucher, user_id)


def docket_link_payload(voucher):
    return line_payload(voucher)


# ── contra entries: one statement line per bank account of the contra ──

def sync_contra_lines(entry, lines_data, user_id, note="Changed on edit"):
    """lines[].bankTxnId from the contra form → links. Lines without the key leave that account's
    link alone (re-sized to the new amount). Caller commits; raises LinkError."""
    db.session.flush()
    wanted, touched = {}, set()
    for row in lines_data or []:
        try:
            acc_id = int(row.get("accountId"))
        except (TypeError, ValueError):
            continue
        if "bankTxnId" not in row:
            continue
        touched.add(acc_id)
        raw = row.get("bankTxnId")
        if str(raw or "").strip().isdigit():
            wanted[acc_id] = int(raw)
    contra_accounts = {l.account_id for l in entry.lines}
    for link in _doc_links(entry, lock=True):
        acc = link.transaction.bank_account_id if link.transaction is not None else None
        if acc not in contra_accounts or (acc in touched and wanted.get(acc) != link.transaction_id):
            _release_link(link, entry, user_id, note)
    db.session.flush()
    db.session.expire(entry, ["lines"])
    for acc_id, txn_id in wanted.items():
        t = BankTransaction.query.get(txn_id)
        if t is None:
            raise LinkError("Bank transaction not found")
        if t.bank_account_id != acc_id:
            raise LinkError(f"That bank line belongs to {t.bank_account.bank_code}, not this contra row's account")
        reserve_line(txn_id, entry, user_id)
    for link in _doc_links(entry):                       # amounts may have changed on rows not touched
        if link.transaction is not None and link.transaction.bank_account_id not in touched:
            reserve_line(link.transaction_id, entry, user_id)
    set_contra_date(entry)


def set_contra_date(entry):
    """A contra mapped to statement line(s) is dated on the bank date (the earliest line, when the
    transfer sits on both banks' statements) — that is also the date it posts to accounts."""
    dates = [l.transaction.transaction_date for l in _doc_links(entry)
             if l.transaction is not None and l.transaction.transaction_date]
    if dates and entry.entry_date != min(dates):
        entry.entry_date = min(dates)
    return entry.entry_date


def contra_line_payloads(entry):
    """{accountId: line payload} of the statement lines this contra is mapped to."""
    out = {}
    for link in _doc_links(entry):
        t = link.transaction
        if t is None:
            continue
        p = _txn_payload(t, with_link=True)
        p["mine"] = True
        p["available"] = _num(_line_amount(t) - _mapped_amount(t, exclude_link_id=link.id))
        p["mappedHere"] = _num(link.amount)
        out[t.bank_account_id] = p
    return out
