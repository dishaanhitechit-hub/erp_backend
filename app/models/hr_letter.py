import json
import uuid

from app.extensions import db
from app.utils.date_utils import created_ts_db

# Letter types and their reference-number prefixes: OL/2026-27/0001
LETTER_TYPES = {
    "offer": ("OL", "Offer Letter"),
    "appointment": ("AL", "Appointment Letter"),
    "relieving": ("RL", "Relieving Letter"),
    "experience": ("EL", "Experience Letter"),
}

# Draft → Issued → Accepted / Declined. Draft or Issued → Cancelled.
# Relieving / experience letters stop at Issued.
LETTER_STATUSES = ["Draft", "Issued", "Accepted", "Declined", "Cancelled"]


class HrLetter(db.Model):
    __tablename__ = "hr_letters"

    id = db.Column(db.Integer, primary_key=True)
    letter_type = db.Column(db.String(20), nullable=False, index=True)
    ref_no = db.Column(db.String(40), unique=True)
    candidate_id = db.Column(db.Integer, db.ForeignKey("candidates.id"), index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id"), index=True)
    letter_date = db.Column(db.Date)
    status = db.Column(db.String(20), default="Draft", nullable=False)
    details = db.Column(db.Text)  # JSON: position, ctc, joining date, terms …
    print_uuid = db.Column(db.String(36), unique=True, default=lambda: str(uuid.uuid4()))
    issued_at = db.Column(db.DateTime)
    issued_by = db.Column(db.String(100))
    responded_at = db.Column(db.DateTime)
    response_remarks = db.Column(db.Text)
    created_by = db.Column(db.String(100))
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    updated_at = db.Column(db.DateTime, server_default=db.func.now(), onupdate=db.func.now())

    candidate = db.relationship("Candidate", backref=db.backref("letters", lazy=True))
    employee = db.relationship("Employee", backref=db.backref("letters", lazy=True))

    @property
    def details_dict(self):
        try:
            return json.loads(self.details) if self.details else {}
        except (TypeError, ValueError):
            return {}

    def person_name(self):
        d = self.details_dict
        if d.get("name"):
            return d["name"]
        if self.employee:
            return self.employee.full_name
        if self.candidate:
            return self.candidate.name
        return None

    def to_dict(self):
        d = self.details_dict
        return {
            "id": self.id,
            "letter_type": self.letter_type,
            "letter_label": LETTER_TYPES.get(self.letter_type, ("", self.letter_type))[1],
            "ref_no": self.ref_no,
            "candidate_id": self.candidate_id,
            "employee_id": self.employee_id,
            "emp_code": self.employee.emp_code if self.employee else None,
            "name": self.person_name(),
            "position": d.get("position"),
            "department": d.get("department"),
            "date_of_joining": d.get("date_of_joining"),
            "ctc_annual": d.get("ctc_annual"),
            "valid_till": d.get("valid_till"),
            "letter_date": str(self.letter_date) if self.letter_date else None,
            "status": self.status,
            "details": d,
            "print_uuid": self.print_uuid,
            "issued_at": created_ts_db(self.issued_at),
            "issued_by": self.issued_by,
            "responded_at": created_ts_db(self.responded_at),
            "response_remarks": self.response_remarks,
            "created_by": self.created_by,
            "createdTs": created_ts_db(self.created_at),
            "candidate_stage": self.candidate.stage if self.candidate else None,
        }
