from sqlalchemy import or_

from app.response import res
from app.models.approval_path import ApprovalPath
from app.modules.work_flow import get_approval_module

from app.models.indent_master import IndentMaster
from app.models.orderMaster import OrderMaster
from app.models.grnMaster import GrnMaster
from app.models.ginMaster import GinMaster
from app.models.srnMaster import SrnMaster
from app.models.dcMaster import DcMaster
from app.models.concrete_registry import ConcreteRegistry
from app.models.drawingRegister import DrawingRegister
from app.models.brrMaster import BrrMaster
from app.models.paymentRequest import PaymentRequestMaster
from app.models.bvsMaster import BvsMaster
from app.models.bssMaster import BssMaster
from app.models.machineryLogBook import LogBookEntry, MachineryLogBook
from app.models.enquiry_master import EnquiryMaster
from app.models.ORDER_projectwork import ProjectWorkOrderMaster


# ==========================================
# MODULE MAP
# model     : SQLAlchemy model class
# no_field  : document-number attribute name
# dc        : True for DeliveryChallan (dual project_code columns)
# approval  : approval path code, when it is not the key itself
# project   : project column, when it is not project_code
# ==========================================

MODULE_MAP = {

    "indent": {
        "model":    IndentMaster,
        "no_field": "indent_no",
    },

    "order": {
        "model":    OrderMaster,
        "no_field": "order_no",
    },

    "goods_received_note": {
        "model":    GrnMaster,
        "no_field": "grn_no",
    },

    "goods_issue_note": {
        "model":    GinMaster,
        "no_field": "gin_no",
    },

    "service_received_note": {
        "model":    SrnMaster,
        "no_field": "srn_no",
    },

    "delivery_challan": {
        "model":    DcMaster,
        "no_field": "dc_no",
        "dc":       True,
    },

    "concrete_registry": {
        "model":    ConcreteRegistry,
        "no_field": "batch_no",
        "approval": "concrete_register",      # the code its approval path is saved under
        "project":  "projectcode",
    },

    "drawing_register": {
        "model":    DrawingRegister,
        "no_field": "dr_no",
    },

    "bill_receive_register": {
        "model":    BrrMaster,
        "no_field": "brr_no",
    },

    # Payment Request — BRR-sourced and ADVANCE requests use this approval path
    "payment_request": {
        "model":    PaymentRequestMaster,
        "no_field": "pr_no",
        "filter":   lambda M: M.source_type.in_(("BRR", "ADVANCE")),
    },

    # Payment Request — journal-sourced requests: own approval path, and only
    # payment_request_journal permission holders may see them
    "payment_request_journal": {
        "model":    PaymentRequestMaster,
        "no_field": "pr_no",
        "filter":   lambda M: M.source_type == "JOURNAL",
        "visible":  lambda record, user_id: __import__(
            "app.modules.billing.payment_request.service", fromlist=["can_view_record"]
        ).can_view_record(record, user_id),
    },

    "billing_by_grn": {
        "model":    BvsMaster,
        "no_field": "bvs_no",
    },

    "billing_by_srn": {
        "model":    BssMaster,
        "no_field": "bss_no",
    },

    "log_sheet": {
        "model":    MachineryLogBook,
        "no_field": "log_book_no",
    },

    # same approval path as log_sheet (workflow_module_alias), own history
    "log_entry": {
        "model":    LogBookEntry,
        "no_field": "log_uid",
    },

    "enquiry": {
        "model":    EnquiryMaster,
        "no_field": "enquiry_no",
    },

    "pw_order": {
        "model":    ProjectWorkOrderMaster,
        "no_field": "order_no",
    },

}


# ==========================================
# PENDING RECORDS FOR A USER (shared lookup)
# Returns the records of `module_code` in `project_code` that are waiting
# on `user_id`'s approval. Raises ValueError for an unknown module.
# Used by /workflow/my-approvals and by approval pings in communication.
# ==========================================

def find_pending_records(module_code, project_code, user_id):

    entry = MODULE_MAP.get(module_code)

    if not entry:
        raise ValueError("Invalid module code")

    approval_code = get_approval_module(entry.get("approval", module_code))

    user_paths = (
        ApprovalPath.query
        .filter_by(
            project_code=project_code,
            module_code=approval_code,
            user_id=user_id,
            path_type="APPROVER"
        )
        .all()
    )

    if not user_paths:
        return []

    pending_statuses = [f"Pending_L{p.level_no}" for p in user_paths]

    Model    = entry["model"]
    no_field = entry["no_field"]

    if entry.get("dc", False):
        project_filter = or_(
            Model.to_project_code   == project_code,
            Model.from_project_code == project_code,
        )
    else:
        project_filter = (getattr(Model, entry.get("project", "project_code")) == project_code)

    query = Model.query.filter(project_filter, Model.workflow_status.in_(pending_statuses))

    # optional row filter (e.g. one table shared by two approval paths)
    if entry.get("filter"):
        query = query.filter(entry["filter"](Model))

    records = query.order_by(Model.id.desc()).all()

    # optional per-record visibility (e.g. restricted journal payment requests)
    visible = entry.get("visible")
    if visible:
        records = [r for r in records if visible(r, user_id)]

    return [
        {
            "id":             r.id,
            "recordNo":       getattr(r, no_field, None),
            "workflowStatus": r.workflow_status,
            "currentLevel":   r.current_level,
            "createdAt": (
                r.created_at.strftime("%Y-%m-%d %H:%M:%S")
                if r.created_at else None
            ),
        }
        for r in records
    ]


# ==========================================
# MY PENDING APPROVALS
# ==========================================

def get_my_pending_approvals(module_code, project_code, user_id):

    try:

        if not project_code:
            return res(
                "Project code missing from token",
                [],
                400
            )

        if module_code not in MODULE_MAP:
            return res(
                "Invalid module code",
                [],
                400
            )

        return res(
            "My pending approvals",
            find_pending_records(module_code, project_code, user_id),
            200
        )

    except Exception as e:

        return res(str(e), [], 500)
