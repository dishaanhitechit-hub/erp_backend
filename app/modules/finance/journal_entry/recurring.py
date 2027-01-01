"""
Monthly recurring Journal Vouchers.

A voucher saved with "Recurring" ticked is the *template*. Every month, on its
recurring day (clamped to the month's last day — 31 → 30 Nov, 28/29 Feb), the
scheduler copies the template's lines into a new voucher:

    * same project, lines and amounts, saved as **Draft** (never submitted),
    * entry date = that month's recurring date,
    * recurring_source_id → template, recurring_period = "YYYY-MM".

The user then edits amount / date if needed and submits it for approval as
usual. (source, period) is unique, so a month is never created twice, however
many workers run the job. Copies are not recurring themselves.

The template's own month counts as its first run: copies start the month after
its entry date. Generation stops when recurring is switched off, after the
optional end date, or once the template is Rejected / Inactive.
"""
import calendar
import logging
import uuid as _uuid
from datetime import date, datetime
from zoneinfo import ZoneInfo

from sqlalchemy.exc import IntegrityError

from app.utils.date_utils import today_ist
from app.extensions import db
from app.models.journalEntry import JournalEntryLine, JournalEntryMaster
from app.response import res
from app.utils.date_utils import parse_date

log = logging.getLogger(__name__)

RECURRING_MODES = ("new_voucher",)


def today_local():
    """Today in the business time zone (IST), not the server's."""
    return datetime.now(ZoneInfo("Asia/Kolkata")).date()


def _month_date(year, month, day):
    return date(year, month, min(int(day), calendar.monthrange(year, month)[1]))


def _next_month(year, month):
    return (year + 1, 1) if month == 12 else (year, month + 1)


def _period(d):
    return d.strftime("%Y-%m")


def parse_recurring_fields(data, entry_mode, entry_date):
    """
    Read isRecurring / recurringDay / recurringEndDate from a create/edit payload.
    Returns (is_recurring, day, end_date) or raises ValueError with a message
    for the user.
    """
    is_rec = bool(data.get("isRecurring"))
    if not is_rec:
        return False, None, None
    if entry_mode not in RECURRING_MODES:
        raise ValueError("Recurring is only available for New Voucher mode")
    day = data.get("recurringDay")
    if day in (None, ""):
        day = (entry_date or today_ist()).day
    try:
        day = int(day)
    except (TypeError, ValueError):
        raise ValueError("Recurring day must be a number between 1 and 31")
    if not 1 <= day <= 31:
        raise ValueError("Recurring day must be between 1 and 31")
    end_date = parse_date(data.get("recurringEndDate"), "recurringEndDate") if data.get("recurringEndDate") else None
    if end_date and entry_date and end_date < entry_date:
        raise ValueError("Recurring end date cannot be before the entry date")
    return True, day, end_date


def next_due_date(template, today=None):
    """The date of the next copy still to be created, or None when it has stopped."""
    if not template.is_recurring or not template.recurring_day:
        return None
    if template.workflow_status == "Rejected" or (template.status or "Active") != "Active":
        return None
    today = today or today_local()
    y, m = _next_month(template.entry_date.year, template.entry_date.month)
    # skip months already created (or before today's month)
    done = {
        p for (p,) in db.session.query(JournalEntryMaster.recurring_period)
        .filter(JournalEntryMaster.recurring_source_id == template.id).all()
    }
    while True:
        due = _month_date(y, m, template.recurring_day)
        if template.recurring_end_date and due > template.recurring_end_date:
            return None
        if _period(due) not in done and (y, m) >= (today.year, today.month):
            return due
        y, m = _next_month(y, m)
        if y > today.year + 5:
            return None


# ══════════════════════════════════════════════════════════════════
# SCHEDULED JOB
# ══════════════════════════════════════════════════════════════════

def _copy_template(template, due):
    copy = JournalEntryMaster(
        voucher_no          = None,  # set below, after the lock
        journal_uuid        = str(_uuid.uuid4()),
        entry_date          = due,
        project_code        = template.project_code,
        entry_mode          = template.entry_mode or "new_voucher",
        remarks             = template.remarks,
        total_debit         = template.total_debit,
        total_credit        = template.total_credit,
        workflow_status     = "Draft",
        status              = "Active",
        current_level       = 0,
        locked              = False,
        created_by          = template.created_by,
        is_recurring        = False,
        recurring_source_id = template.id,
        recurring_period    = _period(due),
    )
    from app.modules.finance.journal_entry.service import _generate_voucher_no
    copy.voucher_no = _generate_voucher_no(copy.entry_mode)
    db.session.add(copy)
    db.session.flush()
    for ln in template.lines:
        db.session.add(JournalEntryLine(
            journal_id    = copy.id,
            sl_no         = ln.sl_no,
            account_type  = ln.account_type,
            dr_cr         = ln.dr_cr,
            cc_id         = ln.cc_id,
            vendor_id     = ln.vendor_id,
            customer_ref  = ln.customer_ref,
            debit_amount  = ln.debit_amount,
            credit_amount = ln.credit_amount,
        ))
    return copy


def generate_due_recurring(today=None):
    """
    Create this month's Draft copy for every recurring template whose day has
    come. Safe to run many times a day: a month already created is skipped.
    Only the current month is created — missed earlier months are not back-filled.
    Returns the number of vouchers created.
    """
    today = today or today_local()
    period = _period(today)
    templates = (
        JournalEntryMaster.query
        .filter(
            JournalEntryMaster.is_recurring.is_(True),
            JournalEntryMaster.recurring_day.isnot(None),
            JournalEntryMaster.entry_mode.in_(RECURRING_MODES),
            JournalEntryMaster.workflow_status != "Rejected",
            db.or_(JournalEntryMaster.status.is_(None), JournalEntryMaster.status == "Active"),
        )
        .order_by(JournalEntryMaster.id)
        .all()
    )
    created = 0
    for t in templates:
        due = _month_date(today.year, today.month, t.recurring_day)
        if due > today or _period(t.entry_date) >= period:
            continue
        if t.recurring_end_date and due > t.recurring_end_date:
            continue
        exists = db.session.query(JournalEntryMaster.id).filter_by(
            recurring_source_id=t.id, recurring_period=period).first()
        if exists:
            continue
        try:
            copy = _copy_template(t, due)
            db.session.commit()
            created += 1
            log.info("Recurring JV %s created from %s for %s", copy.voucher_no, t.voucher_no, period)
        except IntegrityError:
            db.session.rollback()  # another process created it first
        except Exception:
            db.session.rollback()
            log.exception("Recurring JV from %s for %s failed", t.voucher_no, period)
    return created


# ══════════════════════════════════════════════════════════════════
# API: runs popup + settings
# ══════════════════════════════════════════════════════════════════

def _fmt(d):
    return d.strftime("%Y-%m-%d") if d else None


def get_recurring_runs(entry_id):
    """For a template or one of its copies: the template and every copy made from it."""
    try:
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)
        if entry.recurring_source_id:
            template = entry.recurring_source
        else:
            template = entry
            has_copies = db.session.query(JournalEntryMaster.id).filter_by(
                recurring_source_id=entry.id).first()
            if not entry.is_recurring and not has_copies:
                return res("This voucher is not recurring", [], 400)

        copies = (
            JournalEntryMaster.query
            .filter(JournalEntryMaster.recurring_source_id == template.id)
            .order_by(JournalEntryMaster.entry_date.asc(), JournalEntryMaster.id.asc())
            .all()
        )
        runs = [{
            "id":             c.id,
            "voucherNo":      c.voucher_no,
            "period":         c.recurring_period,
            "entryDate":      _fmt(c.entry_date),
            "amount":         float(c.total_debit or 0),
            "workflowStatus": c.workflow_status,
            "edited":         float(c.total_debit or 0) != float(template.total_debit or 0),
        } for c in copies]

        nxt = next_due_date(template)
        return res("Recurring runs fetched", {
            "template": {
                "id":               template.id,
                "voucherNo":        template.voucher_no,
                "entryDate":        _fmt(template.entry_date),
                "amount":           float(template.total_debit or 0),
                "workflowStatus":   template.workflow_status,
                "isRecurring":      bool(template.is_recurring),
                "recurringDay":     template.recurring_day,
                "recurringEndDate": _fmt(template.recurring_end_date),
                "nextDueDate":      _fmt(nxt),
            },
            "count": len(runs),
            "runs":  runs,
        }, 200)
    except Exception as e:
        return res(str(e), [], 500)


def update_recurring_settings(entry_id, data, user_id):
    """
    Switch recurring on/off or change day / end date on a template — allowed in
    any status (an Approved template can still be stopped). Copies already
    created are not touched.
    """
    try:
        from app.modules.work_flow import is_creator
        entry = JournalEntryMaster.query.get(entry_id)
        if not entry:
            return res("Journal entry not found", [], 404)
        if entry.recurring_source_id:
            return res("This voucher was created by a recurring rule; change the source voucher instead", [], 400)
        if not is_creator(entry.project_code, "journal", user_id):
            return res("You are not authorized to change this journal entry", [], 403)
        if entry.ref_bill_id and data.get("isRecurring"):
            return res("A journal made on an invoice can't be recurring", [], 400)
        try:
            is_rec, day, end_date = parse_recurring_fields(data, entry.entry_mode or "new_voucher", entry.entry_date)
        except ValueError as ve:
            return res(str(ve), [], 400)
        entry.is_recurring       = is_rec
        entry.recurring_day      = day
        entry.recurring_end_date = end_date
        entry.updated_by         = user_id
        entry.updated_at         = datetime.utcnow()
        db.session.commit()
        return res("Recurring settings saved", {
            "id":               entry.id,
            "isRecurring":      is_rec,
            "recurringDay":     day,
            "recurringEndDate": _fmt(end_date),
            "nextDueDate":      _fmt(next_due_date(entry)),
        }, 200)
    except Exception as e:
        db.session.rollback()
        return res(str(e), [], 500)
