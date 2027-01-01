"""
A journal made on an invoice (TDS, retention, hold, client deduction …).

  Sale invoice      Dr TDSC / RTND / AHFR …   Cr client        → the client owes less on the invoice
  Purchase invoice  Dr vendor                  Cr TDSP / PHFR … → less is payable on the invoice
  Giving a hold back is the opposite entry on the same invoice: it is due again.

What the journal does to the invoice is the net of its PARTY lines (the vendor / client of that
invoice). While it is a draft or pending it already keeps the amount, so a payment, note or other
journal can not use it too; one that puts an amount back counts only once approved.
"""
from collections import defaultdict
from decimal import Decimal

from sqlalchemy import func
from sqlalchemy.orm import joinedload

from app.extensions import db
from app.models.cc_code import CCCode
from app.models.journalEntry import JournalEntryLine, JournalEntryMaster
from app.models.ogSaleOrder import OgSaleOrderMaster
from app.models.purchaseBill import PurchaseBillMaster
from app.models.saleBill import SaleBillMaster
from app.models.vendor import Vendor
from app.modules.master import journal_adjust

DEAD = ("Rejected", "Cancelled")
ZERO = Decimal("0.00")
REF = {"purchase": "purchase_bill", "sale": "sale_bill"}         # kind → journal_entry_master.ref_bill_type
KIND = {v: k for k, v in REF.items()}
LABEL = {"purchase": "purchase invoice", "sale": "sale invoice"}


def d2(v):
    return Decimal(str(v or 0)).quantize(Decimal("0.01"))


def _sign(kind):
    """+1 on the side that lowers the invoice: Dr for a vendor, Cr for a client."""
    amount = JournalEntryLine.debit_amount - JournalEntryLine.credit_amount
    return amount if kind == "purchase" else -amount


def _linked(kind, bill_ids, exclude_id, *columns):
    JE, L = JournalEntryMaster, JournalEntryLine
    q = (db.session.query(JE.ref_bill_id, JE.id, JE.workflow_status, *columns)
         .join(L, L.journal_id == JE.id)
         .filter(JE.ref_bill_type == REF[kind], JE.ref_bill_id.in_(list(bill_ids)),
                 JE.workflow_status.notin_(DEAD)))
    return q.filter(JE.id != exclude_id) if exclude_id else q


def journal_cuts(kind, bill_ids, exclude_id=None):
    """{invoice id: amount journals take off it}."""
    done, waiting = journal_split(kind, bill_ids, exclude_id)
    return {i: done.get(i, ZERO) + waiting.get(i, ZERO) for i in {*done, *waiting}}


def journal_split(kind, bill_ids, exclude_id=None):
    """journal_cuts in two: ({invoice id: approved}, {invoice id: not approved yet})."""
    done, waiting = defaultdict(lambda: ZERO), defaultdict(lambda: ZERO)
    for bill_id, _, status, net in journal_nets(kind, bill_ids, exclude_id):
        if status == "Approved":
            done[bill_id] += net
        elif net > 0:
            waiting[bill_id] += net
    return dict(done), dict(waiting)


def journal_nets(kind, bill_ids, exclude_id=None):
    """[(invoice id, journal id, status, amount it takes off the invoice)]"""
    ids = {int(i) for i in bill_ids if i}
    if not ids:
        return []
    q = _linked(kind, ids, exclude_id, func.sum(_sign(kind)))
    if kind == "purchase":
        q = (q.join(PurchaseBillMaster, PurchaseBillMaster.id == JournalEntryMaster.ref_bill_id)
             .filter(JournalEntryLine.vendor_id == PurchaseBillMaster.vendor_id))
    else:
        q = (q.join(SaleBillMaster, SaleBillMaster.id == JournalEntryMaster.ref_bill_id)
             .join(OgSaleOrderMaster, OgSaleOrderMaster.id == SaleBillMaster.sale_order_id)
             .filter(JournalEntryLine.vendor_id == OgSaleOrderMaster.debtor_id))
    return [(b, j, s, d2(net)) for b, j, s, net in q.group_by(
        JournalEntryMaster.ref_bill_id, JournalEntryMaster.id, JournalEntryMaster.workflow_status)]


def journal_effect(kind, je, party_id):
    """What one loaded journal does to its invoice (+ = takes off)."""
    net = sum((d2(l.debit_amount) - d2(l.credit_amount) for l in je.lines if l.vendor_id == party_id), ZERO)
    return net if kind == "purchase" else -net


def held_by_cc(kind, bill_id, exclude_id=None):
    """{cc id: amount journals hold on this CC for the invoice} — what can still be given back."""
    return held_on(kind, [bill_id], exclude_id).get(bill_id, {})


def held_on(kind, bill_ids, exclude_id=None):
    """held_by_cc of many invoices: {invoice id: {cc id: amount}}"""
    out = {}
    if not bill_ids:
        return out
    q = (_linked(kind, bill_ids, exclude_id, JournalEntryLine.cc_id, func.sum(_sign(kind)))
         .filter(JournalEntryLine.cc_id.isnot(None))
         .group_by(JournalEntryMaster.ref_bill_id, JournalEntryMaster.id, JournalEntryMaster.workflow_status,
                   JournalEntryLine.cc_id))
    for bill_id, _, status, cc_id, net in q:
        put = -d2(net)                                           # the CC stands on the other side of the party
        if put < 0 or status == "Approved":
            held = out.setdefault(bill_id, {})
            held[cc_id] = held.get(cc_id, ZERO) + put
    return out


def paid_through_invoice():
    """SQL condition on a journal Cr line: this vendor is paid through the invoice the journal is made
    on (a hold given back), not through the journal — else the same money could be paid twice."""
    JE, L, P = JournalEntryMaster, JournalEntryLine, PurchaseBillMaster
    J = db.aliased(JE)
    on_purchase = (db.session.query(J.id).join(P, P.id == J.ref_bill_id)
                   .filter(J.id == L.journal_id, J.ref_bill_type == REF["purchase"], P.vendor_id == L.vendor_id).exists())
    client = db.session.query(Vendor.id).filter(Vendor.id == L.vendor_id, Vendor.is_debtor.is_(True)).exists()
    return db.or_(on_purchase, client)


def is_paid_through_invoice(je, line):
    """paid_through_invoice() for one loaded line."""
    if line.vendor and line.vendor.is_debtor:
        return True
    if je.ref_bill_type != REF["purchase"] or not je.ref_bill_id:
        return False
    bill = PurchaseBillMaster.query.get(je.ref_bill_id)
    return bool(bill and bill.vendor_id == line.vendor_id)


# ── saving a journal ─────────────────────────────────────────────

def check_link(ref_type, ref_id, project_code, entry_mode, entry_date, lines, exclude_id=None, recurring=False):
    """
    Why these lines can't be saved on this invoice → ValueError. lines: [{drCr, ccId, vendorId,
    debitAmount, creditAmount}]. Locks the invoice, so two people can not use the same balance.
    """
    from .balance import figures, lock_invoice
    vendor_ids = {int(l["vendorId"]) for l in lines if l.get("vendorId")}
    clients = {v.id: v.ledger_name for v in Vendor.query.filter(Vendor.id.in_(vendor_ids), Vendor.is_debtor.is_(True))} \
        if vendor_ids else {}
    if not ref_id:
        check_no_client(clients)
        return None
    kind = KIND.get(ref_type)
    if not kind:
        raise ValueError("A journal can be made on a sale invoice or a purchase invoice")
    if entry_mode == "bulk_docket":
        raise ValueError("A bulk docket journal can't be made on an invoice")
    if recurring:
        raise ValueError("A journal made on an invoice can't be recurring")
    bill = lock_invoice(kind, ref_id, project_code)
    f = figures(kind, [bill], exclude_journal=exclude_id)[bill.id]
    check_lines_on(kind, f, entry_date, lines, clients, load_ccs(l.get("ccId") for l in lines),
                   lambda: (held_by_cc(kind, bill.id, exclude_id),
                            journal_cuts(kind, [bill.id], exclude_id).get(bill.id, ZERO)))
    return bill


def check_no_client(clients):
    """A client ({id: name}) can stand in a journal only on his own sale invoice."""
    if clients:
        raise ValueError(f"{next(iter(clients.values()))} is a client: select the sale invoice this journal is for")


def _off(kind, line):
    """What a line puts on the side that lowers the invoice (Dr vendor / Cr client)."""
    net = d2(line.get("debitAmount")) - d2(line.get("creditAmount"))
    return net if kind == "purchase" else -net


def given_back(kind, lines):
    """{cc id: amount these lines take back out of the CC}"""
    out = defaultdict(lambda: ZERO)
    for l in lines:
        if l.get("ccId"):
            out[int(l["ccId"])] += _off(kind, l)
    return {k: v for k, v in out.items() if v > 0}


def load_ccs(ids):
    """{id: CC} with its group and sub group, for check_lines_on()."""
    ids = {int(i) for i in ids if i}
    return {c.id: c for c in CCCode.query.options(joinedload(CCCode.group), joinedload(CCCode.sub_group))
            .filter(CCCode.id.in_(ids))} if ids else {}


def _check_cc(kind, cc, held):
    """Only accounts marked for this kind of invoice (CC / Sub Group / Group Master, 'Journal Adjust'):
    TDS, retention, hold … A CC that holds an amount can always give it back, also after the mark is gone."""
    use = journal_adjust.effective(cc)
    if use in ("both", "sales" if kind == "sale" else "purchase") or held.get(cc.id, ZERO) > 0:
        return
    raise ValueError(f"{cc.cc_code} {cc.cc_name or ''}".strip() + f" can't be used in a journal on a {LABEL[kind]}. For a change of price, "
                     f"quantity or work make a {'credit' if kind == 'sale' else 'debit'} note. An account for TDS, hold or deduction "
                     "needs 'Journal Adjust' in CC Master")


def check_lines_on(kind, f, entry_date, lines, clients, ccs, held_and_cut):
    """
    The rules for lines on one invoice, with its figures() and the CCs of the lines ({id: CC}) already
    loaded; returns what they take off it.
    held_and_cut() → ({cc id: held}, amount journals took off), asked only when something is given back.
    """
    party, name, no = f["partyId"], f["partyName"], f["invoiceNo"]
    if not party:
        raise ValueError(f"{LABEL[kind].capitalize()} {no} has no party")
    if entry_date < f["_date"]:
        raise ValueError(f"The journal date is before {LABEL[kind]} {no} ({f['_date']:%d-%m-%Y})")
    other = [n for i, n in clients.items() if i != party]
    if other:
        raise ValueError(f"{other[0]} is not the client of invoice {no}")
    mine = [l for l in lines if l.get("vendorId") and int(l["vendorId"]) == party]
    net = sum((_off(kind, l) for l in mine), ZERO)
    if not mine or net == 0:
        raise ValueError(f"Invoice {no} is selected, but no line changes what is due on it: add {name} "
                         f"on the {'Dr' if kind == 'purchase' else 'Cr'} side")
    if net > f["_open"]:
        raise ValueError(f"{net:,.2f} is more than the {max(f['_open'], ZERO):,.2f} remaining on invoice {no}")
    held, cut = held_and_cut() if net < 0 else ({}, ZERO)
    for l in lines:
        if l.get("ccId"):
            _check_cc(kind, ccs[int(l["ccId"])], held)
    if net < 0:
        for cc_id, amount in given_back(kind, lines).items():
            there = max(held.get(cc_id, ZERO), ZERO)
            if amount > there:
                raise ValueError(f"Only {there:,.2f} is held on {ccs[cc_id].cc_code} "
                                 f"for invoice {no}; {amount:,.2f} can't be given back")
        if -net > max(cut, ZERO):
            raise ValueError(f"More is given back than journals took off invoice {no}")
    return net


def check_saved(entry):
    return check_link(entry.ref_bill_type, entry.ref_bill_id, entry.project_code, entry.entry_mode, entry.entry_date,
                      [{"ccId": l.cc_id, "vendorId": l.vendor_id, "debitAmount": l.debit_amount,
                        "creditAmount": l.credit_amount} for l in entry.lines], entry.id, bool(entry.is_recurring))


def journal_blockers(journal_id):
    """Delete / send-back check of an approved journal: what it did on the invoice must not be used already."""
    je = JournalEntryMaster.query.get(journal_id)
    kind = KIND.get(je.ref_bill_type) if je else None
    if not kind or not je.ref_bill_id or je.workflow_status != "Approved":
        return []
    from .balance import figures, get_invoice
    bill = get_invoice(kind, je.ref_bill_id)
    if not bill:
        return []
    now = figures(kind, [bill])[bill.id]
    gone = journal_cuts(kind, [bill.id]).get(bill.id, ZERO) - journal_cuts(kind, [bill.id], je.id).get(bill.id, ZERO)
    if gone < 0 and now["_open"] + gone < 0:
        why = f"{now['invoiceNo']} (the amount given back is already paid or used)"
    elif any(v < 0 for v in held_by_cc(kind, bill.id, je.id).values()):
        why = f"{now['invoiceNo']} (the hold was given back by a later journal)"
    else:
        return []
    return [{"doc_no": why, "module_code": "SALE_BILL" if kind == "sale" else "PURCHASE_BILL", "record_id": bill.id,
             "label": "Invoice"}]
