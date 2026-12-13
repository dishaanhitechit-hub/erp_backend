"""Approval workflow shared by the asset documents (Loan Return, Loan Incident).

Same steps and history as every ERP document (app.modules.work_flow): submit →
Pending_Ln … → Approved, reback / reject with comments. Which project's path
approves is the document's business: `path_project(doc)` (Loan Return → the
borrower, Loan Incident → the lender). `on_final(doc, user_id)` runs in the
same transaction as the final approval; an AssetError rolls everything back.
"""
from datetime import datetime

from app.extensions import db
from app.modules.work_flow import (
    create_history, get_approval_steps, get_first_approver, get_gap_level, get_history,
    get_my_approval_status, get_next_approver, is_current_approver,
)
from app.response import res

from .common import AssetError

EDITABLE = ("Draft", "Reback")


class Flow:
    def __init__(self, module, path_project, on_final, check=None, label="Document"):
        self.module, self.path_project, self.on_final = module, path_project, on_final
        self.check, self.label = check, label

    def _history(self, doc, level, action, user_id, comments=None):
        create_history(project_code=self.path_project(doc), module_code=self.module, record_id=doc.id,
                       level_no=level, action=action, action_by=user_id, comments=comments)

    def _final(self, doc, user_id):
        doc.workflow_status, doc.locked = "Approved", True
        doc.approved_by, doc.final_approved_at = user_id, datetime.utcnow()
        db.session.flush()
        self.on_final(doc, user_id)

    def submit(self, doc, user_id):
        if doc.workflow_status not in EDITABLE:
            raise AssetError("Already submitted")
        if self.check:
            self.check(doc)
        if doc.workflow_status == "Reback":
            doc.current_level = 0
        first = get_first_approver(self.path_project(doc), self.module)
        now = datetime.utcnow()
        doc.submitted_at, doc.submitted_by, doc.updated_by, doc.locked = now, user_id, user_id, True
        if first:
            doc.workflow_status, doc.current_level = f"Pending_L{first.level_no}", first.level_no
        self._history(doc, doc.current_level, "SUBMIT", user_id)
        if not first:
            self._final(doc, user_id)
        db.session.commit()
        return res("Submitted" if first else "Approved (no approver set for this project)",
                   {"id": doc.id, "workflowStatus": doc.workflow_status}, 200)

    def _pending_approver(self, doc, user_id):
        if not (doc.workflow_status or "").startswith("Pending"):
            raise AssetError("Not pending approval")
        if not is_current_approver(self.path_project(doc), self.module, doc.current_level, user_id):
            raise AssetError("You are not the current approver", 403)

    def approve(self, doc, user_id, comments=None):
        self._pending_approver(doc, user_id)
        proj = self.path_project(doc)
        gap = get_gap_level(proj, self.module, doc.current_level)
        if gap:
            raise AssetError(f"L{gap} is not assigned. Please assign it before approving.")
        nxt = get_next_approver(proj, self.module, doc.current_level)
        self._history(doc, doc.current_level, "APPROVE" if nxt else "FINAL_APPROVE", user_id, comments)
        if nxt:
            doc.current_level, doc.workflow_status = nxt.level_no, f"Pending_L{nxt.level_no}"
        else:
            if self.check:
                self.check(doc)
            self._final(doc, user_id)
        doc.updated_by = user_id
        db.session.commit()
        return res("Approved", {"id": doc.id, "workflowStatus": doc.workflow_status,
                                "currentLevel": doc.current_level}, 200)

    def reback(self, doc, user_id, comments=None):
        self._pending_approver(doc, user_id)
        if not comments:
            raise AssetError("Comments required to send back")
        doc.workflow_status, doc.locked = "Reback", False
        doc.correction_sent_at, doc.updated_by = datetime.utcnow(), user_id
        self._history(doc, doc.current_level, "REBACK", user_id, comments)
        db.session.commit()
        return res("Sent back for correction", {"id": doc.id, "workflowStatus": doc.workflow_status}, 200)

    def reject(self, doc, user_id, comments=None, on_reject=None):
        self._pending_approver(doc, user_id)
        if not comments:
            raise AssetError("Comments required to reject")
        doc.workflow_status, doc.locked, doc.status = "Rejected", True, "Inactive"
        doc.rejected_at, doc.rejected_by, doc.updated_by = datetime.utcnow(), user_id, user_id
        self._history(doc, doc.current_level, "REJECT", user_id, comments)
        if on_reject:
            on_reject(doc, user_id)
        db.session.commit()
        return res("Rejected", {"id": doc.id, "workflowStatus": doc.workflow_status}, 200)

    def history(self, doc):
        rows = get_history(self.module, doc.id)
        return res("History fetched", {
            "workflowStatus": doc.workflow_status,
            "currentLevel": doc.current_level,
            "approvalSteps": get_approval_steps(self.path_project(doc), self.module, doc, rows),
            "history": [{
                "id": r.id, "action": r.action, "level": r.level_no, "comments": r.comments,
                "actionBy": r.user.username if r.user else None,
                "createdAt": r.created_at.strftime("%Y-%m-%d %H:%M:%S") if r.created_at else None,
            } for r in rows],
        }, 200)

    def my_status(self, doc, user_id):
        return res("Approval status",
                   get_my_approval_status(self.path_project(doc), self.module, doc, user_id), 200)
