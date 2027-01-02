"""
Many debit / credit notes at once, from Excel / CSV or from the grid on the screen.

One row = one line of a note; rows with the same Site and Note No are one note. A file may hold notes of
every site (project) the user may create them in: each row is checked against the rights of its own site
(sites_of), and its number and invoice have to be of that site. The other rules are those of the
form, by the same functions (notes.read_line, notes.plan_note, note_numbers): nothing can be uploaded
that the form would refuse. All notes on one invoice are added up first: when together they are more than
what is left on it, every one of them is stopped, never only the later ones (_together).

  options   what the page and the template offer: open invoices, reasons, CC codes, the next number
  validate  a check without any write
  save      checks again with the invoices locked, saves the good notes together as Draft and gives
            back the others with their errors; after a crash nothing is half saved

A number of queries that does not grow with the file.
Row: { rowNo, site, noteNo, date, invoiceNo, reason, ccCode, description, basic, gstPercent, gstType,
       refNo, refDate, remarks, and from the page `id` (comes back with the row) and
       `group` (which note the row is of) }
"""
import re
import uuid
from decimal import Decimal

from sqlalchemy.orm import joinedload, selectinload

from app.extensions import db
from app.models.cc_code import CCCode
from app.models.project import Project
from app.modules.finance.journal_entry.bulk_import import _fmt, _parse_amount, _parse_date, _s
from app.modules.work_flow import get_approval_module
from app.response import res
from app.utils.date_utils import fmt_date, parse_entry_date, today_ist
from . import note_numbers as numbers
from .balance import MODEL, active_invoices, check_usable, figures, find_in_sites, invoice_no
from .journal_link import ZERO, d2
from .notes import MAX_GST, MODES, LineError, _gst_account, _in_profit_and_loss, is_cost, load_ccs, plan_note, put_plan, read_line
from .reasons import COST, NEVER, NOT_A_NOTE, RATE, RULES, reason_rows
from .service import accounts_of, gst_of, nature_of, orders_of, used_on_ccs

MAX_ROWS, MAX_NOTES, MAX_LINES = 2000, 500, 100
PAISE = Decimal("0.02")
MODULE = {"purchase": "debit_note", "sale": "credit_note"}
WORD = {"purchase": "debit note", "sale": "credit note"}
OTHER = {"purchase": "credit_note", "sale": "debit_note"}
FIELDS = ("site", "noteNo", "date", "invoiceNo", "reason", "ccCode", "description", "basic", "gstPercent", "gstType",
          "refNo", "refDate", "remarks")
# what is the same on every line of a note: (key, name); the first filled one counts
SHARED = (("date", "Date"), ("invoiceNo", "Invoice No"), ("gstType", "GST Type"), ("refNo", "other note no"),
          ("refDate", "other note date"), ("remarks", "Remarks"))
SMALL_RATES = (Decimal("0.1"), Decimal("0.25"))          # the only GST rates below 1 %
LENGTH = {"description": 2000, "refNo": 200, "remarks": 2000}
# names of read_line's columns on the sheet
COLUMN = {"basicAmount": "basic"}


def _plain(v):
    return re.sub(r"[^a-z0-9]", "", _s(v).lower())


def _bad(field, text):
    return {"field": field, "text": text[:1].upper() + text[1:]}


def _with_lines(kind, ids):
    """Lines and GST rows of these invoices, loaded in two queries."""
    M = MODEL[kind]
    if ids:
        M.query.options(selectinload(M.items), selectinload(M.gst_lines)).filter(M.id.in_(ids)).all()


def sites_of(kind, user_id):
    """
    {code: {id, name, client}} of the sites where the user may create this note: creator in the approval path and EDIT on
    the page there, the same two things the form asks for (is_creator, middleware/project_guard.py).
    """
    from app.middleware.role_middleware import role_of
    from app.models.approval_path import ApprovalPath
    from app.modules.setting.permission_service import get_user_permissions
    found = (db.session.query(Project.id, Project.project_code, Project.project_name, Project.client_name)
             .join(ApprovalPath, ApprovalPath.project_code == Project.project_code)
             .filter(ApprovalPath.user_id == user_id, ApprovalPath.path_type == "CREATOR",
                     ApprovalPath.module_code == get_approval_module(MODULE[kind]))
             .distinct().order_by(Project.project_code).all())
    everywhere = bool(found) and role_of(user_id) == "super_admin"
    return {code: {"id": i, "name": name or "", "client": client or ""} for i, code, name, client in found
            if everywhere or (get_user_permissions(i, user_id) or {}).get(f"{MODULE[kind]}.EDIT")}


# ── reading single cells ─────────────────────────────────────────

def _reasons(kind):
    """{code or name as typed: code}, old ones too so that they can be explained."""
    out = {}
    for code, (name, *_) in {**NOT_A_NOTE[kind], **RULES[kind]}.items():
        out[_plain(code)] = out[_plain(name)] = code
        out[_plain(f"{code} {name}")] = code
    return out


def _mode(text):
    """'IGST' | 'CGST_SGST' | '' | None (not understood)"""
    t = _plain(text).replace("and", "")
    return "" if not t else "IGST" if t == "igst" else "CGST_SGST" if t in ("cgstsgst", "sgstcgst", "cgst", "sgst") else None


def _number(kind, project_code, text):
    """(number, error): '1', '01' or the full 'CN/SIRO/01'."""
    text = _s(text)
    if "/" in text:
        head, _, tail = text.rpartition("/")
        if f"{head}/".upper() != numbers.prefix(kind, project_code).upper():
            return None, f"{text} is not a number of site {project_code}: there it starts with {numbers.prefix(kind, project_code)}"
        text = tail
    try:
        return numbers.parse(text), None
    except ValueError as e:
        return None, str(e)


def _date(text, name):
    """(date, error)"""
    d = _parse_date(text)
    if not d:
        return None, f"{name} '{text}' is not a date (use DD-MM-YYYY)"
    try:
        return parse_entry_date(d, name), None
    except ValueError as e:
        return None, str(e)


# ── invoices of the file ─────────────────────────────────────────

class _Invoices:
    """The invoices of one site named in the file. What a note takes is gone for the next ones."""

    def __init__(self, kind, site):
        self.kind, self.site = kind, site
        self.by_no, self.figures, self.used = {}, {}, {}
        self.theirs, self.elsewhere = {}, {}

    @classmethod
    def load(cls, kind, wanted, lock, sites):
        """{site: _Invoices} for {site: numbers}, all sites in the same few queries."""
        out = {code: cls(kind, code) for code in wanted}
        bills = find_in_sites(kind, wanted, lock)
        ids = [b.id for b in bills]
        _with_lines(kind, ids)
        all_figures, used = figures(kind, bills), used_on_ccs(kind, ids) if ids else {}
        for b in bills:
            site = out[b.project_code]
            site.by_no.setdefault(cls.key(invoice_no(kind, b)), []).append(b)
            site.figures[b.id], site.used[b.id] = all_figures[b.id], used.get(b.id, {})
        missing = {code: {_s(n).upper() for n in some if cls.key(n) not in out[code].by_no} for code, some in wanted.items()}
        every = {n for some in missing.values() for n in some}
        if not every:
            return out
        M = MODEL[kind]
        approved = M.workflow_status == "Approved"
        # the vendor's own bill number typed instead of ours: say which one is meant
        if kind == "purchase":
            for code, theirs, ours in db.session.query(M.project_code, M.vendor_bill_no, M.purchase_bill_no).filter(
                    M.project_code.in_([c for c in missing if missing[c]]), approved, db.func.upper(M.vendor_bill_no).in_(every)):
                out[code].theirs.setdefault(theirs.upper(), []).append(ours)
        # or the invoice is of another site of the user
        if len(sites) > 1:
            no = db.func.ltrim(db.func.upper(M.purchase_bill_no if kind == "purchase" else M.sale_bill_no), "0")
            for code, n in db.session.query(M.project_code, no).filter(
                    M.project_code.in_(list(sites)), approved, no.in_({cls.key(n) for n in every})).distinct():
                for site in out.values():
                    if site.site != code:
                        site.elsewhere.setdefault(n, []).append(code)
        return out

    @staticmethod
    def key(no):
        return _s(no).upper().lstrip("0")                 # Excel turns 001 into 1

    def find(self, no):
        found = self.by_no.get(self.key(no), [])
        found = [b for b in found if _s(invoice_no(self.kind, b)).upper() == no.upper()] or found
        if not found and no.upper() in self.theirs:
            raise ValueError(f"'{no}' is the vendor's own bill number. Enter our invoice number: {' or '.join(self.theirs[no.upper()][:3])}")
        if not found:
            other = sorted(self.elsewhere.get(self.key(no), []))
            raise ValueError(f"Invoice No '{no}' not found in site {self.site}" + (f". It is in {', '.join(other[:5])}" if other else ""))
        live = [b for b in found if b.workflow_status == "Approved"] or found
        if len(live) > 1:
            raise ValueError(f"Invoice No '{no}' fits {len(live)} invoices: " + ", ".join(invoice_no(self.kind, b) for b in live[:5]))
        return check_usable(self.kind, live[0])

    def accounts(self, bill):
        return accounts_of(self.kind, bill, used=self.used.setdefault(bill.id, {}))

    def take(self, bill, plan):
        f, used = self.figures[bill.id], self.used.setdefault(bill.id, {})
        f["_open"] -= plan["total"]
        f["_note_basic"] += plan["basic"]
        f["_note_gst"] += plan["gst"]
        for i in plan["items"]:
            code = i["ccCode"].upper()
            used[code] = used.get(code, ZERO) + i["basicAmount"]


def _about(kind, bill, f, own):
    """An invoice as the page shows it."""
    orders = orders_of(kind, bill)
    types, percent = gst_of(bill)
    return {
        "invoiceId": bill.id, "site": bill.project_code, "invoiceNo": f["invoiceNo"], "invoiceDate": fmt_date(f["_date"]), "partyName": f["partyName"],
        "partyInvoiceNo": (bill.vendor_bill_no or "") if kind == "purchase" else "",
        "orderNo": ", ".join(o["orderNo"] or "" for o in orders), "totalAmount": f["totalAmount"],
        "remaining": float(max(f["_open"], ZERO)), "nature": nature_of(kind, bill), "gstTypes": types,
        "gstRates": sorted({float(r) for c in own.values() for r in c["gstRates"]} or {float(percent if types else 0)}, reverse=True),
        "ccs": [{"ccCode": c["ccCode"], "ccName": c["ccName"], "remainingBasic": float(c["remainingBasic"])} for c in own.values()],
    }


def _start_rate(kind, reason_code, own, cc_code, bill):
    """GST % of a blank cell: as on the form, the invoice's rate for a correction, else 0."""
    types, percent = gst_of(bill)
    if not types or RULES[kind][reason_code][2] != RATE:
        return ZERO
    mine = own.get(cc_code.upper())
    rates = mine["gstRates"] if mine else [r for c in own.values() for r in c["gstRates"]]
    return max(rates, default=percent)


def _warnings(kind, bill, f, own, plan, mode):
    """Can be saved, but worth a second look (the same as on the form)."""
    out, (types, percent) = [], gst_of(bill)
    taxed = [i for i in plan["items"] if i["gstPercent"]]
    if taxed and not types:
        out.append("This invoice has no GST, but the note has")
    elif taxed:
        every = {r for c in own.values() for r in c["gstRates"]} or {percent}
        for rate, allowed in {(i["gstPercent"], tuple(sorted(set((own.get(i["ccCode"].upper()) or {}).get("gstRates", every)), reverse=True)))
                              for i in taxed}:
            if rate not in allowed:
                out.append(f"GST {float(rate):g}% is not the invoice's rate ({', '.join(f'{float(r):g}%' for r in allowed)})")
        if mode and set(MODES[mode]) != set(types):
            out.append(f"The invoice has {' + '.join(types)}, this note has {' + '.join(MODES[mode])}")
        if plan["gst"] > max(bill.gst_amount - f["_note_gst"], ZERO):
            out.append("GST is more than the GST left on the invoice")
        out += sorted({f"{i['reason']} normally has no GST" for i in taxed if RULES[kind][i["reasonCode"]][2] == NEVER})
    if plan["entryDate"] > today_ist():
        out.append("The date is in the future")
    return out


# ── the check ────────────────────────────────────────────────────

def _read_row(kind, r, reasons, ccs, bill, own):
    """One row: ({for read_line}, [errors]). Fills an empty CC and GST % the way the form does."""
    errors = []
    code = reasons.get(_plain(r["reason"]))
    if not r["reason"]:
        errors.append(_bad("reason", "Select the reason"))
    elif not code:
        errors.append(_bad("reason", f"Reason '{r['reason']}' is not in the list (see the Reasons sheet)"))
    elif code in NOT_A_NOTE[kind]:
        name, instead = NOT_A_NOTE[kind][code]
        errors.append(_bad("reason", f"{name} is not a {WORD[kind]}. {instead}"))
        code = None
    account = RULES[kind][code][1] if code else None

    basic, e = _parse_amount(r["basic"])
    if e or not basic:
        errors.append(_bad("basic", e or "Enter the basic amount"))
    percent, e = _parse_amount(r["gstPercent"].replace("%", ""))
    if e or percent > MAX_GST:
        errors.append(_bad("gstPercent", e or f"GST {float(percent):g}% is not a GST rate, the highest is {MAX_GST}%"))
    elif 0 < percent < 1 and percent not in SMALL_RATES:
        errors.append(_bad("gstPercent", f"GST is {float(percent):g}%. Did you mean {float(percent * 100):g}%? Enter {float(percent * 100):g}"))

    cc = r["ccCode"]
    if cc and cc.upper() not in ccs:
        errors.append(_bad("ccCode", f"CC code '{cc}' not found"))
    elif not cc and code and bill:
        if account != COST and len(own) == 1:
            cc = next(iter(own.values()))["ccCode"]
        else:
            errors.append(_bad("ccCode", "Select a cost CC" if account == COST or not own else
                               f"This invoice has {len(own)} CCs, enter which one: {', '.join(c['ccCode'] for c in own.values())}"))
    for key, most in LENGTH.items():
        if len(r[key]) > most:
            errors.append(_bad(key, f"Too long, at most {most} letters"))
    if not r["gstPercent"] and code and bill and cc:
        percent = _start_rate(kind, code, own, cc, bill)
    return {"reasonCode": code, "ccCode": cc, "description": r["description"], "basicAmount": basic or ZERO,
            "gstPercent": percent or ZERO}, errors


def _group(kind, rows, sites):
    """
    [{site, siteText, number, text, errors, rows}] in the order of the file. In a file Site and Note No make
    the note; rows from the page carry the `group` of their note, so two notes with one number are not joined.
    """
    codes = {c.upper(): c for c in sites}
    out, at, seen, last = [], {}, {}, None
    for n, r in enumerate(rows, start=1):
        r = r if isinstance(r, dict) else {}
        row = {"rowNo": r.get("rowNo") or n, "id": r.get("id"), **{k: _s(r.get(k)) for k in FIELDS}}
        # a further line of the note above may leave the site empty
        if not row["site"] and last and row["noteNo"] and row["noteNo"] == last["noteNo"]:
            row["site"] = last["site"]
        last = row
        site, errors, number = codes.get(row["site"].upper()), [], None
        if not row["site"]:
            errors.append(_bad("site", "Site is missing"))
        elif not site:
            errors.append(_bad("site", f"You can't create a {WORD[kind]} in site '{row['site']}'. Your sites: {', '.join(list(sites)[:12])}"))
        if not row["noteNo"]:
            errors.append(_bad("noteNo", "Note No is missing"))
        elif site:
            number, e = _number(kind, site, row["noteNo"])
            if e:
                errors.append(_bad("noteNo", e))
        where = site or row["site"].upper()
        key = ("page", r["group"]) if r.get("group") else ("file", where, number or row["noteNo"].upper() or f"row {n}")
        if key not in at:
            if number and seen.setdefault((site, number), key) != key:
                errors.append(_bad("noteNo", f"{numbers.full_number(kind, site, number)} is on two notes here. Give one of them another number"))
            at[key] = len(out)
            out.append({"site": site, "siteText": row["site"], "number": number, "text": row["noteNo"], "errors": errors, "rows": []})
        out[at[key]]["rows"].append(row)
    return out


def _limit_error(e):
    text = str(e)
    return _bad("date" if "date is before" in text else "gstType" if "GST type" in text or "account in CC" in text
                else "invoiceNo" if "is of" in text else "basic", text)


def _too_much(kind, bill, f, notes, some, alone):
    """Why the notes of one invoice do not fit together, or None. some: [(index, basic, total)]"""
    def say(what, taken, left, which):
        names = [f"{notes[i]['fullNo']} {amount:,.2f}" for i, amount in which]
        return (f"{len(which)} {WORD[kind]}s here take {taken:,.2f} {what} from invoice {f['invoiceNo']}, but only {left:,.2f} is left: "
                + ", ".join(names[:6]) + (f" and {len(names) - 6} more" if len(names) > 6 else "")
                + ". Lower or take out some of them: none of them is saved until they fit")

    basic, left = sum((b for _, b, _ in some), ZERO), max(d2(bill.basic_amount) - f["_note_basic"], ZERO)
    if basic > left:
        return say("basic", basic, left, [(i, b) for i, b, _ in some])
    total, left = sum((t for *_, t in some), ZERO), max(f["_open"], ZERO)
    if total > left + abs(d2(bill.round_off)) + PAISE * len(some):          # paise of rounding: plan_note settles them
        return say("with GST", total, left, [(i, t) for i, _, t in some])
    per_cc = {}
    for i, *_ in some:
        for line in alone[i]["items"] if i in alone else ():
            per_cc.setdefault(line["ccCode"].upper(), {}).setdefault(i, ZERO)
            per_cc[line["ccCode"].upper()][i] += line["basicAmount"]
    for code, by_note in per_cc.items():
        mine = alone[next(iter(by_note))]["own"].get(code)
        if mine and len(by_note) > 1 and sum(by_note.values()) > mine["remainingBasic"]:
            return say(f"basic on {code}", sum(by_note.values()), mine["remainingBasic"], list(by_note.items()))
    return None


def _together(kind, notes, alone, sharing, gst_account):
    """{index: plan} of the notes that are right and fit on their invoice together with all others on it."""
    plans = {}
    for bill, site, some in sharing.values():
        f = site.figures[bill.id]
        problem = _too_much(kind, bill, f, notes, some, alone) if len(some) > 1 else None
        made = {}
        for i, *_ in some if not problem else ():
            if i not in alone:
                continue
            a, before = alone[i], float(max(f["_open"], ZERO))
            try:
                plan = plan_note(kind, bill, f, a["items"], a["day"], a["mode"], None, gst_account)
            except ValueError as e:
                problem = str(e)
                break
            warnings = _warnings(kind, bill, f, a["own"], plan, a["mode"])
            site.take(bill, plan)
            made[i] = (plan, warnings, before, float(max(f["_open"], ZERO)))
        if problem:
            for i, *_ in some:
                notes[i]["errors"].append(_bad("basic", problem))
            continue
        for i, (plan, warnings, before, after) in made.items():
            a = alone[i]
            notes[i]["invoice"].update(remaining=before, after=after)
            notes[i].update(valid=True, warnings=warnings, basicAmount=float(plan["basic"]), gstAmount=float(plan["gst"]), totalAmount=float(plan["total"]),
                            gstShown=" + ".join(g["gstType"] for g in plan["gstRows"] if g["isSelected"]))
            plans[i] = {**plan, **{k: a[k] for k in ("site", "number", "refNo", "refDate", "remarks")}}
    return dict(sorted(plans.items()))


def check(kind, sites, rows, lock=False):
    """([notes as the page shows them], {index: plan of a good one}). sites: sites_of the user."""
    groups = _group(kind, rows, sites)
    wanted = {}
    for g in groups:
        if g["site"]:
            wanted.setdefault(g["site"], set()).update(r["invoiceNo"] for r in g["rows"] if r["invoiceNo"])
    invoices = _Invoices.load(kind, wanted, lock, sites)
    own_codes = {i.cc_code for site in invoices.values() for bills in site.by_no.values() for b in bills for i in b.items if i.cc_code}
    ccs = load_ccs({r["ccCode"] for g in groups for r in g["rows"]} | own_codes)
    reasons, gst_ccs = _reasons(kind), {}

    def gst_account(kind, gst_type):
        if gst_type not in gst_ccs:
            gst_ccs[gst_type] = _gst_account(kind, gst_type)
        return gst_ccs[gst_type]

    used = numbers.used_in(kind, wanted) if wanted else {}
    Note = numbers.NUMBERS[kind][0]
    ids = [used[g["site"]][g["number"]] for g in groups if g["number"] in used.get(g["site"], {})]
    taken = {n.id: n for n in Note.query.filter(Note.id.in_(ids))} if ids else {}
    highest = {code: max([*used.get(code, {}), *(g["number"] for g in groups if g["site"] == code and g["number"])], default=0) for code in wanted}

    notes, alone, sharing = [], {}, {}
    for index, g in enumerate(groups):
        site, number, lines, errors = g["site"], g["number"], g["rows"], g["errors"]
        bill, own, about, plan = None, {}, None, None
        if number in used.get(site, {}):
            errors.append(_bad("noteNo", numbers.taken_message(kind, site, taken[used[site][number]], [highest[site]])))
        head = {}
        for key, name in SHARED:
            values = list(dict.fromkeys(r[key] for r in lines if r[key]))
            head[key] = values[0] if values else ""
            same = {_mode(v) for v in values} if key == "gstType" else {_parse_date(v) or v for v in values} if key.lower().endswith("date") \
                else {_Invoices.key(v) for v in values} if key == "invoiceNo" else set(values)
            if len(same) > 1 and key != "remarks":                   # of several remarks the first is taken
                errors.append(_bad(key, f"All lines of a note must have the same {name}: {' / '.join(values[:3])}"))

        day = ref_day = None
        if not head["date"]:
            errors.append(_bad("date", "Date is required"))
        else:
            day, e = _date(head["date"], "Date")
            if e:
                errors.append(_bad("date", e))
        if head["refDate"]:
            ref_day, e = _date(head["refDate"], "Date of the other note")
            if e:
                errors.append(_bad("refDate", e))
        mode = _mode(head["gstType"])
        if mode is None:
            errors.append(_bad("gstType", f"GST Type '{head['gstType']}' must be IGST or CGST+SGST"))
        if len(lines) > MAX_LINES:
            errors.append(_bad("noteNo", f"A note can have at most {MAX_LINES} lines"))
        if not head["invoiceNo"]:
            errors.append(_bad("invoiceNo", "Invoice No is required"))
        elif site:
            try:
                bill = invoices[site].find(head["invoiceNo"])
                own = invoices[site].accounts(bill)
                about = _about(kind, bill, invoices[site].figures[bill.id], own)
            except ValueError as e:
                errors.append(_bad("invoiceNo", str(e)))

        nature, on_cc, items, shown, taxed = about["nature"] if about else None, {}, [], [], []
        for n, r in enumerate(lines, start=1):
            line, wrong = _read_row(kind, r, reasons, ccs, bill, own)
            if bill and not wrong:
                try:
                    items.append(read_line(kind, n, line, own, ccs, nature, on_cc))
                except LineError as e:
                    wrong.append(_bad(COLUMN.get(e.field, e.field), e.text))
            taxed.append((line["basicAmount"], line["gstPercent"]))
            cc = ccs.get(line["ccCode"].upper())
            # a cell that was wrong keeps what was typed, so that it can be put right
            shown.append({**r, "site": site or g["siteText"], "noteNo": g["text"], "reason": line["reasonCode"] or r["reason"], "ccCode": line["ccCode"],
                          "ccName": cc.cc_name if cc else None,
                          "basic": r["basic"] if wrong else float(line["basicAmount"]),
                          "gstPercent": r["gstPercent"] if wrong or not bill else float(line["gstPercent"]), "errors": wrong})
        if not errors and not any(r["errors"] for r in shown):
            try:                                               # on its own, as if it were the only one
                plan = plan_note(kind, bill, invoices[site].figures[bill.id], items, day, mode, None, gst_account)
                alone[index] = {"items": items, "day": day, "mode": mode, "own": own, "number": number, "site": site,
                                "refNo": head["refNo"] or None, "refDate": ref_day, "remarks": head["remarks"] or None}
            except ValueError as e:
                errors.append(_limit_error(e))
        # also a note with another mistake counts, or the invoice would be full once that is put right
        if bill and not {e["field"] for e in [*errors, *(e for r in shown for e in r["errors"])]} & {"site", "noteNo", "invoiceNo", "basic", "gstPercent"}:
            basic = sum((b for b, _ in taxed), ZERO)
            total = plan["total"] if plan else basic + sum((d2(b * p / 100) for b, p in taxed), ZERO)
            sharing.setdefault(bill.id, (bill, invoices[site], []))[2].append((index, basic, total))
        notes.append({
            "site": site or g["siteText"], "noteNo": g["text"], "fullNo": numbers.full_number(kind, site, number) if number else None,
            "date": _fmt(day) or head["date"], "invoiceNo": head["invoiceNo"], "gstType": mode if mode is not None else head["gstType"],
            "gstShown": "",
            "refNo": head["refNo"], "refDate": _fmt(ref_day) or head["refDate"], "remarks": head["remarks"], "invoice": about,
            "basicAmount": None, "gstAmount": None, "totalAmount": None,
            "valid": False, "errors": errors, "warnings": [], "rows": shown,
        })
    return notes, _together(kind, notes, alone, sharing, gst_account)


# ── the three calls ──────────────────────────────────────────────

def _sites(kind, user_id):
    """(sites_of, None) or (None, answer)"""
    sites = sites_of(kind, user_id)
    return (sites, None) if sites else (None, res(f"You are not authorized to create {WORD[kind]}s in any site", [], 403))


def _rows(kind, data):
    rows = data.get("rows")
    if not isinstance(rows, list) or not rows:
        raise ValueError("There are no rows to check")
    if len(rows) > MAX_ROWS:
        raise ValueError(f"{len(rows)} rows are too many, at most {MAX_ROWS} at once: split the file")
    return rows


def _not_too_many(kind, notes):
    if len(notes) > MAX_NOTES:
        raise ValueError(f"{len(notes)} {WORD[kind]}s are too many, at most {MAX_NOTES} at once: split the file")


def options(kind, user_id):
    """Of every site of the user at once, so that one file can be for all of them."""
    sites, stop = _sites(kind, user_id)
    if stop:
        return stop
    bills = active_invoices(kind, sites)
    _with_lines(kind, [b.id for b in bills])
    f = figures(kind, bills)
    bills = sorted((b for b in bills if f[b.id]["_open"] > 0), key=lambda b: (b.project_code, -b.id))
    used = used_on_ccs(kind, [b.id for b in bills]) if bills else {}
    ccs = (CCCode.query.options(joinedload(CCCode.group), joinedload(CCCode.pl_group))
           .filter(CCCode.status == "Active", CCCode.gst_account_type.is_(None)).order_by(CCCode.cc_code))
    fits = _in_profit_and_loss if kind == "purchase" else is_cost            # what a line may take beside the invoice's own CC
    taken = numbers.used_in(kind, sites)
    return res("Options fetched", {
        "sites": [{"code": code, **about, "prefix": numbers.prefix(kind, code), "next": numbers.next_number(kind, code, taken.get(code, {}))}
                  for code, about in sites.items()],
        "invoices": [_about(kind, b, f[b.id], accounts_of(kind, b, used=used.get(b.id, {}))) for b in bills],
        "reasons": [r for r in reason_rows(kind) if not r["instead"]],
        "ccs": [{"ccCode": c.cc_code, "ccName": c.cc_name} for c in ccs if not c.is_system and fits(c)],
    }, 200)


def validate(kind, data, user_id):
    sites, stop = _sites(kind, user_id)
    if stop:
        return stop
    try:
        notes, _ = check(kind, sites, _rows(kind, data))
        _not_too_many(kind, notes)
        return res("Checked", {"notes": notes}, 200)
    except ValueError as e:
        return res(str(e), [], 400)


def save(kind, data, user_id):
    sites, stop = _sites(kind, user_id)
    if stop:
        return stop
    try:
        notes, plans = check(kind, sites, _rows(kind, data), lock=True)
        _not_too_many(kind, notes)
        Note, field = numbers.NUMBERS[kind][:2]
        made = []
        for index, plan in plans.items():
            note = Note(**{f"{MODULE[kind]}_uuid": str(uuid.uuid4()), field: numbers.full_number(kind, plan["site"], plan["number"]),
                           f"{OTHER[kind]}_no": plan["refNo"], f"{OTHER[kind]}_date": plan["refDate"]},
                        project_code=plan["site"], remarks=plan["remarks"], workflow_status="Draft", current_level=0,
                        locked=False, created_by=user_id)
            note.items, note.gst_lines = put_plan(kind, note, plan)
            made.append((notes[index], note))
        db.session.add_all([n for _, n in made])
        db.session.flush()
        created = [{"id": n.id, "site": n.project_code, "fullNo": shown["fullNo"], "date": shown["date"], "invoiceNo": shown["invoice"]["invoiceNo"],
                    "partyName": shown["invoice"]["partyName"], "lineCount": len(shown["rows"]), "totalAmount": shown["totalAmount"],
                    "status": "Draft"} for shown, n in made]
        db.session.commit()
    except Exception as e:
        db.session.rollback()
        message, code = numbers.save_error(kind, e)
        return res(f"Nothing was saved. {message}", [], code)
    failed = [n for n in notes if not n["valid"]]
    name = WORD[kind] + ("" if len(created) == 1 else "s")
    return res(f"{len(created)} {name} saved as Draft" + (f", {len(failed)} need correction" if failed else ""),
               {"created": created, "failed": failed}, 200)
