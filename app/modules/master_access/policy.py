"""What a master may NOT do while inside another user's account.

Everything else works exactly as for that user (and is written to master_session_actions).
A new approval / payment API must match a rule here; tests/test_master_access.py lists every
write route and fails when one that looks like an approval is not covered.
"""
import re

APPROVAL = "Approvals"
PAYMENT = "Payments"
LOGIN = "Password, signature and login changes"
PERSONAL = "Personal acceptances"
CALL = "Calls and meetings"

# first match wins; only for POST / PUT / PATCH / DELETE
_BLOCKED = [(re.compile(rx), why) for rx, why in (
    # money
    (r"^/billing/payment-request(/|$)", PAYMENT),
    (r"^/finance/(bill-payment|payment-voucher|advance-adjustment|bank-api|bank-statement|contra-entry)(/|$)", PAYMENT),
    (r"^/finance/fund-head/(transfer|adjustment)(/|$)", PAYMENT),
    (r"^/master/bank-cash(/|$)", PAYMENT),
    (r"^/hr/payroll(/|$)", PAYMENT),
    (r"^/hr/exit/\d+/paid$", PAYMENT),
    # approvals and other decisions that need this person's own judgement
    (r"/(approve|reject|reback|decide|decline|send-back|certify|finalize|bulk-action)(/|$)", APPROVAL),
    (r"^/workflow/reback-requests/\d+/accept$", APPROVAL),
    (r"^/hr/kra/sheets/\d+/action$", APPROVAL),
    # logins: own (auth) and other people's (when inside a super admin or HR login)
    (r"^/auth(?!/consent)(/|$)", LOGIN),
    (r"^/setting/(create-user|user|user-employee-sync)(/|$)", LOGIN),
    (r"^/hr/employee/\d+/login$", LOGIN),
    (r"^/setting/hr-access(/|$)", LOGIN),
    (r"^/drive-bridge/connect(/|$)", LOGIN),
    (r"^/auth/consent(/|$)", PERSONAL),
    (r"^/hr/letters/\d+/respond$", PERSONAL),
    (r"^/comm/calls(/|$)", CALL),
    (r"^/comm/meetings/\d+/(join|leave|end|rsvp)$", CALL),
)]

# writes that only look something up
_LOOKUPS = re.compile(r"^/(project/enter/[^/]+|workflow/bulk-action/eligible)$")

# Things the page does by itself. Answered "ok" without doing them, so the real user is not
# shown online, gets no phone notifications here, and keeps their own unread marks.
_QUIET = re.compile(
    r"^/comm/(heartbeat|devices(/remove)?|conversations/\d+/typing|messages/\d+/read|"
    r"notifications/(\d+/read|read-all)|pings/(\d+/read|read-all)|announcements/\d+/read)$"
    r"|^/mis/tasks/alerts/read$|^/hr/notices/\d+/read$"
)

# the only things a master may call before entering someone
_MASTER_OWN = re.compile(r"^/(master-access(/|$)|auth/logout$|auth/me$|auth/user-file/)")


def is_lookup(path):
    return bool(_LOOKUPS.match(path))


def is_quiet(path):
    return bool(_QUIET.match(path))


def blocked_reason(path):
    """Why this write is refused while inside someone's account, or None."""
    if is_lookup(path) or path in ("/auth/logout", "/master-access/leave"):
        return None
    for rx, why in _BLOCKED:
        if rx.search(path):
            return why
    return None


def master_may_call(path):
    return bool(_MASTER_OWN.match(path))
