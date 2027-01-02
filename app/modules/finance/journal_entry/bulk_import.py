"""
Bulk Journal Entry import (Excel / CSV).

The frontend parses the uploaded file (xlsx / xls / csv) into plain rows and
posts them here. One row = one Dr or Cr line; rows sharing the same
``voucherRef`` become one journal entry (JV, Draft).

Endpoints (see routes.py):
  POST /finance/journal-entry/bulk/validate  → dry run, no DB writes
  POST /finance/journal-entry/bulk/import    → creates every valid voucher,
                                               returns the invalid ones with
                                               errors so the user can fix and
                                               re-send only those.

Row payload (all values may be raw strings from the sheet):
  { rowNo, voucherRef, date, drCr, accountType, accountCode,
    debit, credit, invoiceNo, remarks }

invoiceNo (optional) makes the voucher on that sale / purchase invoice: TDS,
retention, hold. The rules are those of the journal form (invoices/journal_link.py),
and vouchers of one file share what remains on an invoice.
"""

import re
import uuid as _uuid
from datetime import datetime, date
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP

from sqlalchemy import func
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.response import res
from app.models.journalEntry import JournalEntryMaster, JournalEntryLine
from app.models.cc_code import CCCode
from app.models.vendor import Vendor
from app.models.project import Project
from app.modules.finance.invoices.balance import check_usable, figures, find_by_no, invoice_no
from app.modules.finance.invoices.journal_link import (
    LABEL, REF, ZERO, check_lines_on, check_no_client, given_back, held_on, journal_cuts,
)
from app.modules.work_flow import is_creator
from app.utils.date_utils import parse_entry_date

_MODULE = "journal"
MAX_ROWS = 5000
MAX_VOUCHERS = 1000
_TWO = Decimal("0.01")

# ── normalisers ──────────────────────────────────────────────────

_TYPE_ALIASES = {
    "cc": "CC", "cccode": "CC", "costcentre": "CC", "costcenter": "CC", "expense": "CC",
    "vendor": "Vendor", "ledger": "Vendor", "party": "Vendor", "supplier": "Vendor",
    "creditor": "Vendor", "debtor": "Vendor", "subcontractor": "Vendor",
}

_DRCR_ALIASES = {"dr": "Dr", "debit": "Dr", "d": "Dr", "cr": "Cr", "credit": "Cr", "c": "Cr"}

_DATE_FORMATS = (
    "%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%Y/%m/%d",
    "%d-%b-%Y", "%d %b %Y", "%d-%B-%Y", "%d %B %Y", "%d-%b-%y", "%d/%m/%y", "%d-%m-%y",
)


def _s(v):
    return "" if v is None else str(v).strip()


def _key(v):
    return re.sub(r"[\s_\-./]", "", _s(v).lower())


def _parse_date(v):
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    raw = _s(v)
    if not raw:
        return None
    raw = re.sub(r"(?<=\d)[T ]\d{1,2}:\d{2}.*$", "", raw).strip()      # a time behind the date, not the T of OCT
    for fmt in _DATE_FORMATS:
        try:
            d = datetime.strptime(raw, fmt).date()
            if 1900 <= d.year <= 9999:
                return d
        except ValueError:
            continue
    return None


def _parse_amount(v):
    """Returns (Decimal|None, error|None). Blank → 0."""
    raw = _s(v).replace(",", "").replace("₹", "").replace("Rs.", "").replace("Rs", "").strip()
    if raw in ("", "-"):
        return Decimal("0"), None
    try:
        amt = Decimal(raw)
    except InvalidOperation:
        return None, f"'{_s(v)}' is not a valid amount"
    if not amt.is_finite():
        return None, f"'{_s(v)}' is not a valid amount"
    if amt < 0:
        return None, "Amount cannot be negative"
    return amt.quantize(_TWO, rounding=ROUND_HALF_UP), None


def _fmt(d):
    return d.strftime("%Y-%m-%d") if d else None


# ── lookups (loaded once per request) ────────────────────────────

class _Lookups:
    def __init__(self, codes_cc, codes_vendor):
        self.cc = {}
        if codes_cc:
            for c in (CCCode.query.options(joinedload(CCCode.group), joinedload(CCCode.sub_group))
                      .filter(func.upper(CCCode.cc_code).in_(codes_cc)).all()):
                self.cc[c.cc_code.upper()] = c
        self.vendor = {}
        self.vendor_by_name = {}
        if codes_vendor:
            for v in Vendor.query.filter(func.upper(Vendor.ledger_code).in_(codes_vendor)).all():
                if v.ledger_code:
                    self.vendor[v.ledger_code.upper()] = v
            # fall back: allow the ledger *name* in the code column
            for v in Vendor.query.filter(func.upper(Vendor.ledger_name).in_(codes_vendor)).all():
                if v.ledger_name:
                    self.vendor_by_name.setdefault(v.ledger_name.upper(), []).append(v)

    def find(self, acc_type, code):
        """Returns (resolved_type, obj, error)."""
        u = code.upper()
        if acc_type == "CC":
            obj = self.cc.get(u)
            return ("CC", obj, None) if obj else ("CC", None, f"CC code '{code}' not found")
        if acc_type == "Vendor":
            obj = self.vendor.get(u)
            if obj:
                return "Vendor", obj, None
            by_name = self.vendor_by_name.get(u) or []
            if len(by_name) == 1:
                return "Vendor", by_name[0], None
            if len(by_name) > 1:
                return "Vendor", None, f"Ledger name '{code}' matches {len(by_name)} ledgers — use the ledger code"
            return "Vendor", None, f"Ledger code '{code}' not found"
        # type blank → infer
        if u in self.cc and u not in self.vendor:
            return "CC", self.cc[u], None
        if u in self.vendor and u not in self.cc:
            return "Vendor", self.vendor[u], None
        if u in self.cc and u in self.vendor:
            return None, None, f"'{code}' exists as both CC and Ledger — set Account Type"
        return None, None, f"Account '{code}' not found as CC code or Ledger code"


class _Invoices:
    """The invoices named in the file. What a voucher uses is gone for the next ones."""

    def __init__(self, project_code, numbers, lock, ccs):
        self.ccs = ccs
        self.by_no = {}
        self.data = {}
        for kind in REF if numbers else ():
            bills = find_by_no(kind, project_code, numbers, lock)
            ids = [b.id for b in bills]
            f, held, cuts = figures(kind, bills), held_on(kind, ids), journal_cuts(kind, ids)
            for b in bills:
                self.by_no.setdefault(self._plain(invoice_no(kind, b)), []).append((kind, b))
                self.data[kind, b.id] = {"f": f[b.id], "held": dict(held.get(b.id, {})), "cut": cuts.get(b.id, ZERO)}

    @staticmethod
    def _plain(no):
        return _s(no).upper().lstrip("0")

    def find(self, no, vendor_ids):
        found = self.by_no.get(self._plain(no), [])
        exact = [x for x in found if _s(invoice_no(*x)).upper() == no.upper()]
        found = exact or found
        if not found:
            raise ValueError(f"Invoice No '{no}' not found in this project")
        # a sale and a purchase invoice can have the same number: the party line tells which one
        mine = [x for x in found if self.data[x[0], x[1].id]["f"]["partyId"] in vendor_ids] or found
        live = [x for x in mine if x[1].workflow_status == "Approved"] or mine
        if len(live) > 1:
            names = " or ".join(f"{LABEL[k]} of {self.data[k, b.id]['f']['partyName']}" for k, b in live[:3])
            raise ValueError(f"Invoice No '{no}' can be the {names}: add the line of its party")
        return live[0]

    def use(self, no, entry_date, lines, clients):
        """Check the lines on the invoice and keep the amount. Returns what the screen shows."""
        kind, bill = self.find(no, {l["vendorId"] for l in lines if l.get("vendorId")})
        check_usable(kind, bill)
        d = self.data[kind, bill.id]
        f = d["f"]
        net = check_lines_on(kind, f, entry_date, lines, clients, self.ccs, lambda: (d["held"], d["cut"]))
        before = f["_open"]
        if net > 0:                                    # a draft that gives back counts only once approved
            f["_open"] -= net
            d["cut"] += net
        for cc_id, amount in given_back(kind, lines).items():
            d["held"][cc_id] = d["held"].get(cc_id, ZERO) - amount
        return {"refBillType": REF[kind], "refBillId": bill.id, "invoiceNo": f["invoiceNo"],
                "partyName": f["partyName"], "remaining": float(before), "after": float(before - net)}


# ── core validation ──────────────────────────────────────────────

def _validate(rows, project_code, lock=False):
    """Group rows into vouchers and validate. lock: keep the invoices until the vouchers are saved."""
    # pre-normalise
    norm = []
    cc_codes, vendor_codes = set(), set()
    for i, r in enumerate(rows, start=1):
        acc_type_raw = _s(r.get("accountType"))
        acc_type = _TYPE_ALIASES.get(_key(acc_type_raw)) if acc_type_raw else None
        code = _s(r.get("accountCode"))
        n = {
            "rowNo":       r.get("rowNo") or i,
            "voucherRef":  _s(r.get("voucherRef")),
            "date":        _s(r.get("date")),
            "drCr":        _s(r.get("drCr")),
            "accountType": acc_type_raw,
            "accountCode": code,
            "debit":       _s(r.get("debit")),
            "credit":      _s(r.get("credit")),
            "invoiceNo":   _s(r.get("invoiceNo")),
            "remarks":     _s(r.get("remarks")),
            "_type":       acc_type,
            "_typeBad":    bool(acc_type_raw) and acc_type is None,
        }
        if code:
            if acc_type in ("CC", None):
                cc_codes.add(code.upper())
            if acc_type in ("Vendor", None):
                vendor_codes.add(code.upper())
        norm.append(n)

    lk = _Lookups(cc_codes, vendor_codes)
    invoices = _Invoices(project_code, {n["invoiceNo"] for n in norm if n["invoiceNo"]}, lock,
                         {c.id: c for c in lk.cc.values()})

    groups = {}
    order = []
    for n in norm:
        ref = n["voucherRef"] or f"__row{n['rowNo']}"
        if ref not in groups:
            groups[ref] = []
            order.append(ref)
        groups[ref].append(n)

    vouchers = []
    for ref in order:
        g_rows = groups[ref]
        v_errors = []
        dates = set()
        clients = {}
        numbers = {n["invoiceNo"].upper(): n["invoiceNo"] for n in g_rows if n["invoiceNo"]}
        link = None
        remarks = ""
        tot_dr = Decimal("0")
        tot_cr = Decimal("0")
        out_rows = []
        n_dr = n_cr = 0

        if ref.startswith("__row"):
            v_errors.append("Voucher Ref is missing")

        for n in g_rows:
            errs = []
            # date
            d = _parse_date(n["date"])
            if not n["date"]:
                errs.append("Date is required")
            elif not d:
                errs.append(f"Invalid date '{n['date']}' (use DD-MM-YYYY)")
            else:
                try:
                    dates.add(parse_entry_date(d, "Date"))
                except ValueError as e:
                    errs.append(str(e))

            # amounts
            dr_amt, e1 = _parse_amount(n["debit"])
            cr_amt, e2 = _parse_amount(n["credit"])
            if e1: errs.append(f"Debit: {e1}")
            if e2: errs.append(f"Credit: {e2}")
            dr_amt = dr_amt or Decimal("0")
            cr_amt = cr_amt or Decimal("0")

            # Dr / Cr side
            side_raw = n["drCr"]
            side = _DRCR_ALIASES.get(_key(side_raw)) if side_raw else None
            if side_raw and not side:
                errs.append(f"Dr/Cr must be 'Dr' or 'Cr' (got '{side_raw}')")
            if not side and not side_raw:
                if dr_amt > 0 and cr_amt == 0:
                    side = "Dr"
                elif cr_amt > 0 and dr_amt == 0:
                    side = "Cr"
            if dr_amt > 0 and cr_amt > 0:
                errs.append("Fill either Debit or Credit, not both")
            elif side == "Dr":
                if dr_amt <= 0 and not e1:
                    # tolerate amount placed in the Credit column for a Dr row
                    if cr_amt > 0:
                        errs.append("Dr row has amount in Credit column")
                    else:
                        errs.append("Debit amount must be greater than 0")
            elif side == "Cr":
                if cr_amt <= 0 and not e2:
                    if dr_amt > 0:
                        errs.append("Cr row has amount in Debit column")
                    else:
                        errs.append("Credit amount must be greater than 0")
            elif not side_raw and not (e1 or e2):
                errs.append("Dr/Cr is required (or enter an amount in Debit or Credit)")

            # account
            acc_type = n["_type"]
            account_id = None
            account_name = None
            resolved_type = acc_type
            if n["_typeBad"]:
                errs.append(f"Account Type must be CC or Vendor (got '{n['accountType']}')")
            elif not n["accountCode"]:
                errs.append("Account Code is required")
            else:
                resolved_type, obj, err = lk.find(acc_type, n["accountCode"])
                if err:
                    errs.append(err)
                elif resolved_type == "CC":
                    account_id, account_name = obj.id, obj.cc_name
                else:
                    account_id, account_name = obj.id, obj.ledger_name
                    if obj.is_debtor:
                        clients[obj.id] = obj.ledger_name

            if n["remarks"] and not remarks:
                remarks = n["remarks"]

            if side == "Dr" and not errs:
                tot_dr += dr_amt; n_dr += 1
            elif side == "Cr" and not errs:
                tot_cr += cr_amt; n_cr += 1

            out_rows.append({
                "rowNo":        n["rowNo"],
                "voucherRef":   n["voucherRef"],
                "date":         n["date"],
                "drCr":         side or n["drCr"],
                "accountType":  resolved_type or n["accountType"],
                "accountCode":  n["accountCode"],
                "accountId":    account_id,
                "accountName":  account_name,
                # error rows echo raw input so the user can correct it in place
                "debit":        n["debit"]  if errs else (float(dr_amt) if side == "Dr" else 0),
                "credit":       n["credit"] if errs else (float(cr_amt) if side == "Cr" else 0),
                "invoiceNo":    n["invoiceNo"],
                "remarks":      n["remarks"],
                "errors":       errs,
            })

        row_errors = any(r["errors"] for r in out_rows)
        if len(dates) > 1:
            v_errors.append("All rows of a voucher must have the same Date")
        if not row_errors:
            if n_dr == 0:
                v_errors.append("Voucher needs at least one Dr line")
            if n_cr == 0:
                v_errors.append("Voucher needs at least one Cr line")
            if tot_dr != tot_cr:
                v_errors.append(f"Not balanced: Debit {tot_dr:,.2f} ≠ Credit {tot_cr:,.2f} (diff {abs(tot_dr - tot_cr):,.2f})")
        if len(g_rows) > 200:
            v_errors.append("A voucher can have at most 200 lines")
        if len(numbers) > 1:
            v_errors.append("A voucher can have only one Invoice No")
        elif not numbers:
            try:
                check_no_client(clients)
            except ValueError:
                v_errors.append(f"{next(iter(clients.values()))} is a client: enter the Invoice No of the sale invoice")
        elif not row_errors and not v_errors:          # last: only a voucher that is fine uses the invoice
            try:
                link = invoices.use(next(iter(numbers.values())), next(iter(dates)),
                                    [{"ccId" if r["accountType"] == "CC" else "vendorId": r["accountId"],
                                      "debitAmount": r["debit"], "creditAmount": r["credit"]} for r in out_rows], clients)
            except ValueError as e:
                v_errors.append(str(e))

        vouchers.append({
            "voucherRef":  "" if ref.startswith("__row") else ref,
            "date":        _fmt(next(iter(dates))) if len(dates) == 1 else None,
            "remarks":     remarks,
            "invoiceNo":   next(iter(numbers.values()), ""),
            "invoice":     link,
            "totalDebit":  float(tot_dr),
            "totalCredit": float(tot_cr),
            "lineCount":   len(g_rows),
            "valid":       not row_errors and not v_errors,
            "errors":      v_errors,
            "rows":        out_rows,
        })

    return vouchers


def _summary(vouchers):
    valid = [v for v in vouchers if v["valid"]]
    return {
        "totalVouchers":   len(vouchers),
        "validVouchers":   len(valid),
        "invalidVouchers": len(vouchers) - len(valid),
        "totalRows":       sum(v["lineCount"] for v in vouchers),
        "validAmount":     round(sum(v["totalDebit"] for v in valid), 2),
    }


def _precheck(data, user_id):
    project_code = data.get("projectCode")
    if not project_code:
        return None, None, res("projectCode required", [], 400)
    project = Project.query.filter_by(project_code=project_code).first()
    if not project:
        return None, None, res("Project not found", [], 404)
    if not is_creator(project_code, _MODULE, user_id):
        return None, None, res("You are not authorized to create journal entries", [], 403)
    rows = data.get("rows") or []
    if not isinstance(rows, list) or not rows:
        return None, None, res("No rows found in the file", [], 400)
    if len(rows) > MAX_ROWS:
        return None, None, res(f"Too many rows ({len(rows)}). Max {MAX_ROWS} per upload — split the file.", [], 400)
    return project, rows, None


# ══════════════════════════════════════════════════════════════════
# PUBLIC: VALIDATE (dry run)
# ══════════════════════════════════════════════════════════════════

def validate_bulk_journal(data, user_id):
    try:
        project, rows, err = _precheck(data, user_id)
        if err:
            return err
        vouchers = _validate(rows, project.project_code)
        if len(vouchers) > MAX_VOUCHERS:
            return res(f"Too many vouchers ({len(vouchers)}). Max {MAX_VOUCHERS} per upload.", [], 400)
        return res("Validated", {"summary": _summary(vouchers), "vouchers": vouchers}, 200)
    except Exception as e:
        return res(str(e), [], 500)


# ══════════════════════════════════════════════════════════════════
# PUBLIC: IMPORT (creates valid vouchers as Draft)
# ══════════════════════════════════════════════════════════════════

def import_bulk_journal(data, user_id):
    try:
        project, rows, err = _precheck(data, user_id)
        if err:
            return err
        from app.modules.finance.journal_entry.service import next_voucher_nos
        next_voucher_nos("new_voucher", 1)          # locks the numbers first, then the invoices: see utils/row_lock.py
        vouchers = _validate(rows, project.project_code, lock=True)
        if len(vouchers) > MAX_VOUCHERS:
            db.session.rollback()
            return res(f"Too many vouchers ({len(vouchers)}). Max {MAX_VOUCHERS} per upload.", [], 400)

        # All good vouchers are saved together: after an error nothing is half saved,
        # and the same file can be sent again.
        good = [v for v in vouchers if v["valid"]]
        failed = [v for v in vouchers if not v["valid"]]
        entries = []
        for v, number in zip(good, next_voucher_nos("new_voucher", len(good)) if good else ()):
            link = v["invoice"] or {}
            entries.append(JournalEntryMaster(
                voucher_no      = number,
                journal_uuid    = str(_uuid.uuid4()),
                entry_date      = datetime.strptime(v["date"], "%Y-%m-%d").date(),
                project_code    = project.project_code,
                entry_mode      = "new_voucher",
                remarks         = v["remarks"] or None,
                total_debit     = Decimal(str(v["totalDebit"])),
                total_credit    = Decimal(str(v["totalCredit"])),
                ref_bill_type   = link.get("refBillType"),
                ref_bill_id     = link.get("refBillId"),
                workflow_status = "Draft",
                current_level   = 0,
                locked          = False,
                created_by      = user_id,
                lines           = [JournalEntryLine(
                    sl_no         = sl,
                    account_type  = r["accountType"],
                    dr_cr         = r["drCr"],
                    cc_id         = r["accountId"] if r["accountType"] == "CC" else None,
                    vendor_id     = r["accountId"] if r["accountType"] == "Vendor" else None,
                    debit_amount  = Decimal(str(r["debit"] or 0)),
                    credit_amount = Decimal(str(r["credit"] or 0)),
                ) for sl, r in enumerate(v["rows"], start=1)],
            ))
        db.session.add_all(entries)
        db.session.flush()
        created = [{
            "voucherRef":  v["voucherRef"],
            "id":          e.id,
            "voucherNo":   e.voucher_no,
            "date":        v["date"],
            "amount":      v["totalDebit"],
            "lineCount":   v["lineCount"],
        } for v, e in zip(good, entries)]
        db.session.commit()

        msg = f"{len(created)} journal entr{'y' if len(created) == 1 else 'ies'} created as Draft"
        if failed:
            msg += f", {len(failed)} need correction"
        return res(msg, {
            "created": created,
            "failed":  failed,
            "summary": {
                "createdCount": len(created),
                "failedCount":  len(failed),
                "createdAmount": round(sum(c["amount"] for c in created), 2),
            },
        }, 200)
    except Exception as e:
        db.session.rollback()
        return res(f"Nothing was saved, please import again. {e}", [], 500)
