"""Who may delete a document: EDIT permission for its page, in the project it belongs to.

The pages and project field are the ones that protect editing (app/middleware/project_guard.py),
so the two can't drift apart. Super admin may delete everything. The role is read from the
database, because project tokens don't carry it.

Documents posted to accounts are not covered here: they are cancelled with a reversal, which has
its own rule (admin or final approver, see accounting/reversal_service.py).
"""
from app.extensions import db
from app.middleware.project_guard import RULES, _user_has_edit
from app.models.project import Project
from app.models.project_role import ProjectUserRole
from app.models.role import Role
from app.models.user import User

# module code -> its entry in project_guard.RULES
GUARD_PREFIX = {
    "INDENT": "/resource/indent", "ENQUIRY": "/resource/enquiry", "ORDER": "/resource/order",
    "PW_ORDER": "/resource/pw-order", "GRN": "/resource/grn", "SRN": "/resource/srn", "GIN": "/resource/gin",
    "DC": "/resource/dc", "DLR": "/resource/dlr", "BVS": "/resource/bvs", "BSS": "/resource/bss",
    "BATCHING_PLANT": "/resource/batching",
    "TR": "/logistics/transit-request", "LB": "/logistics/bill-register",
    "BRR": "/billing/brr", "BRB": "/billing/brb", "PAYMENT_REQUEST": "/billing/payment-request",
    "BRG": "/billing/brb", "BRS": "/billing/brb",      # the older form of the same bill
    "PURCHASE_BILL": "/finance/purchase-bill", "BILL_PAYMENT": "/finance/bill-payment",
    "ADVANCE_ADJUSTMENT": "/finance/advance-adjustment", "PAYMENT_VOUCHER": "/finance/payment-voucher",
    "SALE_BILL": "/finance/sale-bill", "SALE_RECEIPT": "/finance/sale-receipt",
    "SALE_RECEIPT_BILLING": "/finance/sale-receipt-billing", "CONTRA_ENTRY": "/finance/contra-entry",
    "CREDIT_NOTE": "/finance/credit-note", "DEBIT_NOTE": "/finance/debit-note",
    "JOURNAL_ENTRY": "/finance/journal-entry", "JOURNAL_VOUCHER": "/finance/journal-entry/journal-voucher",
    "PETTY_CASH_BUDGET": "/finance/petty-cash/budget", "PETTY_CASH_VOUCHER": "/finance/petty-cash/docket-voucher",
    "OG_SALE_ORDER": "/project-mgmt/og-sale-order", "BILLING": "/project-mgmt/billing",
    "UNCERTAIN_ALLOCATION": "/project-mgmt/uncertain-allocation",
    "BBS_REGISTER": "/project-mgmt/register/bbs-register",
    "DRAWING_REGISTER": "/project-mgmt/register/drawing-register",
    "HINDRANCE_REGISTER": "/project-mgmt/register/hindrance-register",
    "CONCRETE_REGISTRY": "/project-mgmt/register/concrete-registry",
}

NO_PERMISSION = "You need edit permission for this page in project {} to delete this document"


def role_of(user_id):
    return db.session.query(Role.name).join(User, User.global_role_id == Role.id).filter(User.id == user_id).scalar()


def may_delete(module_code, record, user_id):
    rule = RULES.get(GUARD_PREFIX.get(module_code))
    if not rule or not user_id:
        return False                    # a new module without a rule is refused, never open to all
    pages, _, project_field = rule
    project_code = getattr(record, project_field, None)
    if project_code and _user_has_edit(project_code, user_id, pages):
        return True
    return role_of(user_id) == "super_admin"


def problem(module_code, record, user_id):
    """None, or the message to show."""
    if may_delete(module_code, record, user_id):
        return None
    rule = RULES.get(GUARD_PREFIX.get(module_code))
    return NO_PERMISSION.format((getattr(record, rule[2], None) if rule else None) or "-")


def visible(query, model, user_id):
    """Only the requests of the user's own projects, or raised by them. Admins see all."""
    if role_of(user_id) in ("admin", "super_admin"):
        return query
    mine = (db.session.query(Project.project_code)
            .join(ProjectUserRole, ProjectUserRole.project_id == Project.id)
            .filter(ProjectUserRole.user_id == user_id))
    return query.filter(db.or_(model.requested_by == user_id, model.project_code.in_(mine)))
