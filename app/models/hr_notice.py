from app.extensions import db
from app.models.recruitment import today_ist

KINDS = ("Circular", "Notice")
# Draft → Published → Withdrawn


class HrNotice(db.Model):
    """A circular or notice from HR: popup + dashboard, and optionally WhatsApp and the website."""
    __tablename__ = "hr_notices"

    id = db.Column(db.Integer, primary_key=True)
    kind = db.Column(db.String(20), nullable=False, index=True)
    ref_no = db.Column(db.String(40), unique=True, nullable=False)
    title = db.Column(db.String(200), nullable=False)
    body = db.Column(db.Text, nullable=False)
    status = db.Column(db.String(20), nullable=False, default="Draft", index=True)
    audience = db.Column(db.String(20), nullable=False, default="all")   # all | selected
    show_until = db.Column(db.Date)              # last day of the popup
    on_website = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    send_whatsapp = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    created_by = db.Column(db.String(100))
    raised_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"))
    created_at = db.Column(db.DateTime, server_default=db.func.now())
    published_by = db.Column(db.String(100))
    published_at = db.Column(db.DateTime)
    withdrawn_at = db.Column(db.DateTime)

    recipients = db.relationship("HrNoticeRecipient", backref="notice", lazy=True, cascade="all, delete-orphan")
    reads = db.relationship("HrNoticeRead", backref="notice", lazy=True, cascade="all, delete-orphan")

    @property
    def popup_on(self):
        return self.status == "Published" and (not self.show_until or self.show_until >= today_ist())


class HrNoticeRecipient(db.Model):
    """Who it was sent to. For "all" the list is filled when it is published."""
    __tablename__ = "hr_notice_recipients"
    __table_args__ = (db.UniqueConstraint("notice_id", "employee_id", name="uq_hr_notice_recipient"),)

    id = db.Column(db.Integer, primary_key=True)
    notice_id = db.Column(db.Integer, db.ForeignKey("hr_notices.id", ondelete="CASCADE"), nullable=False, index=True)
    employee_id = db.Column(db.Integer, db.ForeignKey("employees.id", ondelete="CASCADE"), nullable=False, index=True)
    phone = db.Column(db.String(20))             # number used for WhatsApp

    employee = db.relationship("Employee")


class HrNoticeRead(db.Model):
    __tablename__ = "hr_notice_reads"
    __table_args__ = (db.UniqueConstraint("notice_id", "user_id", name="uq_hr_notice_read"),)

    id = db.Column(db.Integer, primary_key=True)
    notice_id = db.Column(db.Integer, db.ForeignKey("hr_notices.id", ondelete="CASCADE"), nullable=False, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="CASCADE"), nullable=False, index=True)
    read_at = db.Column(db.DateTime, server_default=db.func.now())
