from app.utils.date_utils import created_ts
from app.extensions import db
from datetime import datetime


# Linked status: is the gang leader interested in working with us. Where their gang is
# (mobilising / deployed) is worked out from Gang Mobilization, not stored here.
MEMBER_STATUSES = ("Interested", "Not interested")
# older values still accepted (bulk upload, old clients) and mapped on save
_LEGACY_STATUS = {"talking": "Interested", "inactive": "Not interested", "not-interested": "Not interested"}

# Communication status: where the talk with an active gang leader stands
COMM_STATUSES = ("Talk scheduled", "Yet to be confirmed", "Plan for site visit", "Plan for office discussion")


def linked_status(v):
    """'interested' / 'NOT INTERESTED' / old 'Talking' … → one of MEMBER_STATUSES; '' → None; unknown → ValueError."""
    s = " ".join(str(v or "").split()).lower()
    if not s:
        return None
    for st in MEMBER_STATUSES:
        if s == st.lower():
            return st
    if s in _LEGACY_STATUS:
        return _LEGACY_STATUS[s]
    raise ValueError(f"Linked status must be one of: {', '.join(MEMBER_STATUSES)}")


def comm_status(v):
    s = " ".join(str(v or "").split()).lower()
    if not s:
        return None
    for st in COMM_STATUSES:
        if s == st.lower():
            return st
    raise ValueError(f"Communication status must be one of: {', '.join(COMM_STATUSES)}")


def trade_case(v):
    """Trades are kept as typed but in one case: first letter capital, the rest small ("tile FIXER" → "Tile fixer")."""
    s = " ".join(str(v or "").split())[:100]
    return (s[:1].upper() + s[1:].lower()) or None


class GangMember(db.Model):
    """A Gang Tracker member. A member who leads a gang is its gang leader (labour_gangs.member_id)."""
    __tablename__ = "gang_members"

    id = db.Column(db.Integer, primary_key=True)

    name     = db.Column(db.String(200), nullable=False)
    skill    = db.Column(db.String(100), nullable=True)
    mobile   = db.Column(db.String(20), nullable=True)   # optional: names auto-registered from conversations may have no number yet
    whatsapp = db.Column(db.String(20), nullable=True)
    location = db.Column(db.String(200), nullable=True)
    status   = db.Column(db.String(30), default="Interested")  # linked status: Interested / Not interested (MEMBER_STATUSES)
    comm_status = db.Column(db.String(40), nullable=True)      # communication status (COMM_STATUSES)
    site     = db.Column(db.String(200), nullable=True)        # current site / project
    followup_date = db.Column(db.Date, nullable=True)
    notes    = db.Column(db.Text, nullable=True)
    # Active gang: this member's gang is ready to be used → listed on Active Gangs (gang created on the fly)
    gang_active = db.Column(db.Boolean, nullable=False, default=False, server_default=db.false())
    capacity    = db.Column(db.Integer, nullable=True)   # no. of people they can provide

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)
    created_by_user = db.relationship("User", backref="created_gang_members", lazy=True)

    logs = db.relationship("GangFollowupLog", backref="member", lazy=True,
                           cascade="all, delete-orphan", order_by="GangFollowupLog.log_date")

    def to_dict(self):
        last_log = self.logs[-1] if self.logs else None
        return {
            "id":           self.id,
            "name":         self.name,
            "skill":        self.skill,
            "mobile":       self.mobile,
            "whatsapp":     self.whatsapp,
            "location":     self.location,
            "status":       self.status,
            "commStatus":   self.comm_status,
            "site":         self.site,
            "followup":     self.followup_date.isoformat() if self.followup_date else None,
            "notes":        self.notes,
            "gangActive":   bool(self.gang_active),
            "capacity":     self.capacity,
            "log": [l.to_dict() for l in self.logs],
            "last_log":     last_log.to_dict() if last_log else None,
            "created_at":   self.created_at.isoformat() if self.created_at else None,
            "createdTs": created_ts(self.created_at),
        }

    def __repr__(self):
        return f"<GangMember {self.id} - {self.name}>"


class GangFollowupLog(db.Model):
    __tablename__ = "gang_followup_logs"

    id        = db.Column(db.Integer, primary_key=True)
    member_id = db.Column(db.Integer, db.ForeignKey("gang_members.id", ondelete="CASCADE"), nullable=False)
    log_date  = db.Column(db.Date, nullable=False, default=datetime.utcnow)
    note      = db.Column(db.Text, nullable=False)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)

    def to_dict(self):
        return {
            "id":       self.id,
            "date":     self.log_date.isoformat() if self.log_date else None,
            "note":     self.note,
        }


# ── Conversations ────────────────────────────────────────────────────────────
# One conversation = one topic/agenda (optionally about a project) that may pass
# through several people: talk to A → A refers you to B → back to A in 3 days.
# Each step is an append-only GangThreadEntry, so the history reads like a
# commit graph (one lane per person, a branch line where someone is referred).

THREAD_STATUSES = ("Ongoing", "Scheduled", "Waiting", "Done", "Dropped")
CLOSED_STATUSES = ("Done", "Dropped")


def _mini(m):
    return {"id": m.id, "name": m.name, "skill": m.skill, "mobile": m.mobile} if m else None


class GangThread(db.Model):
    __tablename__ = "gang_threads"

    id      = db.Column(db.Integer, primary_key=True)
    topic   = db.Column(db.String(300), nullable=False)          # agenda — what this is about
    project = db.Column(db.String(200), nullable=True)           # free text; suggestions come from projects + past use
    status  = db.Column(db.String(20), nullable=False, default="Ongoing")

    started_with_id = db.Column(db.Integer, db.ForeignKey("gang_members.id", ondelete="SET NULL"), nullable=True)
    next_member_id  = db.Column(db.Integer, db.ForeignKey("gang_members.id", ondelete="SET NULL"), nullable=True)
    next_followup_date = db.Column(db.Date, nullable=True)
    next_action     = db.Column(db.String(300), nullable=True)

    closed_at  = db.Column(db.DateTime, nullable=True)
    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    started_with = db.relationship("GangMember", foreign_keys=[started_with_id], lazy="joined")
    next_member  = db.relationship("GangMember", foreign_keys=[next_member_id], lazy="joined")
    created_by_user = db.relationship("User", foreign_keys=[created_by], lazy=True)
    entries = db.relationship("GangThreadEntry", backref="thread", lazy="selectin", cascade="all, delete-orphan",
                              order_by="(GangThreadEntry.entry_date, GangThreadEntry.id)")

    def people(self):
        """Everyone involved, in order of first appearance (lane order for the graph)."""
        seen, out = set(), []
        for m in [self.started_with] + [x for e in self.entries for x in (e.member, e.referred_to, e.next_member)]:
            if m and m.id not in seen:
                seen.add(m.id)
                out.append(m)
        return out

    def to_dict(self, with_entries=False):
        last = self.entries[-1] if self.entries else None
        d = {
            "id": self.id,
            "topic": self.topic,
            "project": self.project,
            "status": self.status,
            "startedWith": _mini(self.started_with),
            "nextMember": _mini(self.next_member),
            "nextFollowup": self.next_followup_date.isoformat() if self.next_followup_date else None,
            "nextAction": self.next_action,
            "people": [_mini(m) for m in self.people()],
            "entryCount": len(self.entries),
            "lastEntry": last.to_dict() if last else None,
            "closedAt": self.closed_at.isoformat() if self.closed_at else None,
            "createdBy": self.created_by_user.username if self.created_by_user else None,
            "updatedTs": created_ts(self.updated_at),
            "createdTs": created_ts(self.created_at),
        }
        if with_entries:
            d["entries"] = [e.to_dict() for e in self.entries]
        return d


class GangThreadEntry(db.Model):
    __tablename__ = "gang_thread_entries"

    id         = db.Column(db.Integer, primary_key=True)
    thread_id  = db.Column(db.Integer, db.ForeignKey("gang_threads.id", ondelete="CASCADE"), nullable=False, index=True)
    entry_date = db.Column(db.Date, nullable=False)
    member_id  = db.Column(db.Integer, db.ForeignKey("gang_members.id", ondelete="SET NULL"), nullable=True)   # who we talked to
    note       = db.Column(db.Text, nullable=True)                                                              # what was discussed
    referred_to_id = db.Column(db.Integer, db.ForeignKey("gang_members.id", ondelete="SET NULL"), nullable=True)
    next_member_id = db.Column(db.Integer, db.ForeignKey("gang_members.id", ondelete="SET NULL"), nullable=True)
    next_followup_date = db.Column(db.Date, nullable=True)
    next_action  = db.Column(db.String(300), nullable=True)
    status_after = db.Column(db.String(20), nullable=True)      # thread status this step left it in

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    member      = db.relationship("GangMember", foreign_keys=[member_id], lazy="joined")
    referred_to = db.relationship("GangMember", foreign_keys=[referred_to_id], lazy="joined")
    next_member = db.relationship("GangMember", foreign_keys=[next_member_id], lazy="joined")
    created_by_user = db.relationship("User", foreign_keys=[created_by], lazy=True)

    def to_dict(self):
        return {
            "id": self.id,
            "date": self.entry_date.isoformat() if self.entry_date else None,
            "member": _mini(self.member),
            "note": self.note,
            "referredTo": _mini(self.referred_to),
            "nextMember": _mini(self.next_member),
            "nextFollowup": self.next_followup_date.isoformat() if self.next_followup_date else None,
            "nextAction": self.next_action,
            "statusAfter": self.status_after,
            "by": self.created_by_user.username if self.created_by_user else None,
            "createdTs": created_ts(self.created_at),
        }


# ── Mobilization ─────────────────────────────────────────────────────────────
# One row = one gang planned for a project site: how many workers were asked
# for, how many have reported, and when. The dashboard works out shortfall,
# fill %, overdue and per-site totals from these rows.

MOBILIZATION_STATUSES = ("Mobilized", "Partially Mobilized", "In Transit", "Pending", "Delayed")


def auto_mobilization_status(planned, actual, planned_date, today=None):
    """Status from the numbers: full → Mobilized, some → Partially, none and late → Delayed, else Pending."""
    planned, actual = int(planned or 0), int(actual or 0)
    if planned and actual >= planned:
        return "Mobilized"
    if actual > 0:
        return "Partially Mobilized"
    if planned_date and planned_date < (today or datetime.utcnow().date()):
        return "Delayed"
    return "Pending"


GANG_STATUSES = ("Active", "Inactive")


class LabourGang(db.Model):
    """Gang master: one labour gang under its leader. Separate from Gang Tracker contacts,
    so a leader here need not be a contact there. Typing a new leader name on a
    mobilization creates the gang on the fly."""
    __tablename__ = "labour_gangs"

    id           = db.Column(db.Integer, primary_key=True)
    code         = db.Column(db.String(40), nullable=True, unique=True)   # G-001 if left blank
    leader_name  = db.Column(db.String(200), nullable=False, index=True)
    member_id    = db.Column(db.Integer, db.ForeignKey("gang_members.id", ondelete="SET NULL"), nullable=True, index=True)  # leader as a Gang Tracker member
    leader_phone = db.Column(db.String(20), nullable=True)
    trade        = db.Column(db.String(100), nullable=True)
    contractor   = db.Column(db.String(200), nullable=True)
    origin_state = db.Column(db.String(100), nullable=True)
    strength     = db.Column(db.Integer, nullable=True)                    # usual headcount
    status       = db.Column(db.String(20), nullable=False, default="Active")
    remarks      = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    created_by_user = db.relationship("User", foreign_keys=[created_by], lazy=True)
    member = db.relationship("GangMember", foreign_keys=[member_id], lazy="joined")

    @property
    def display_code(self):
        return self.code or f"G-{self.id:03d}"

    def mini(self):
        return {"id": self.id, "code": self.display_code, "leaderName": self.leader_name, "memberId": self.member_id,
                "leaderPhone": self.leader_phone, "trade": self.trade, "contractor": self.contractor,
                "originState": self.origin_state}

    def to_dict(self, stats=None):
        st = stats or {}
        return {
            **self.mini(),
            "gangCode": self.code,
            "strength": self.strength,
            "status": self.status,
            "remarks": self.remarks,
            "memberActive": bool(self.member and self.member.gang_active),
            "mobilizations": st.get("count", 0),
            "sites": st.get("sites", []),
            "planned": st.get("planned", 0),
            "deployed": st.get("deployed", 0),
            "createdBy": self.created_by_user.username if self.created_by_user else None,
            "updatedTs": created_ts(self.updated_at),
            "createdTs": created_ts(self.created_at),
        }


class GangMobilization(db.Model):
    __tablename__ = "gang_mobilizations"

    id         = db.Column(db.Integer, primary_key=True)
    gang_code  = db.Column(db.String(40), nullable=True, index=True)       # e.g. G-014; auto if blank
    leader_id  = db.Column(db.Integer, db.ForeignKey("gang_members.id", ondelete="SET NULL"), nullable=True, index=True)  # legacy, before labour_gangs
    gang_id    = db.Column(db.Integer, db.ForeignKey("labour_gangs.id", ondelete="RESTRICT"), nullable=True, index=True)
    thread_id  = db.Column(db.Integer, db.ForeignKey("gang_threads.id", ondelete="SET NULL"), nullable=True, index=True)  # conversation it came from
    skill      = db.Column(db.String(100), nullable=True, index=True)  # skill this requirement line is for (falls back to the gang's trade)
    requirement_id = db.Column(db.Integer, db.ForeignKey("mob_requirements.id", ondelete="RESTRICT"), nullable=True, index=True)  # requirement this gang fills
    trade      = db.Column(db.String(100), nullable=True)
    contractor = db.Column(db.String(200), nullable=True)                  # labour contractor
    site       = db.Column(db.String(200), nullable=True, index=True)      # project / site (free text, like threads)
    origin_state = db.Column(db.String(100), nullable=True)
    planned    = db.Column(db.Integer, nullable=False, default=0)          # planned manpower
    actual     = db.Column(db.Integer, nullable=False, default=0)          # deployed on site
    planned_report_date = db.Column(db.Date, nullable=True)
    actual_report_date  = db.Column(db.Date, nullable=True)
    status     = db.Column(db.String(30), nullable=False, default="Pending")
    remarks    = db.Column(db.Text, nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    leader = db.relationship("GangMember", foreign_keys=[leader_id], lazy="joined")
    gang   = db.relationship("LabourGang", foreign_keys=[gang_id], lazy="joined")
    thread = db.relationship("GangThread", foreign_keys=[thread_id], lazy="joined")
    history = db.relationship("GangMobilizationHistory", backref="mobilization", lazy=True,
                              cascade="all, delete-orphan", order_by="GangMobilizationHistory.id.desc()")
    created_by_user = db.relationship("User", foreign_keys=[created_by], lazy=True)

    @property
    def code(self):
        if self.gang:
            return self.gang.display_code
        return self.gang_code or f"G-{self.id:03d}"

    def to_dict(self):
        g = self.gang
        return {
            "id": self.id,
            "gangId": self.code,
            "gangCode": g.code if g else self.gang_code,
            "gang": g.mini() if g else None,
            "gangLeader": g.leader_name if g else (self.leader.name if self.leader else None),
            "leaderPhone": g.leader_phone if g else None,
            "trade": g.trade if g else self.trade,
            "skill": self.skill or (g.trade if g else self.trade),
            "contractor": g.contractor if g else self.contractor,
            "site": self.site,
            "originState": g.origin_state if g else self.origin_state,
            "planned": self.planned or 0,
            "actual": self.actual or 0,
            "plannedReportDate": self.planned_report_date.isoformat() if self.planned_report_date else None,
            "actualReportDate": self.actual_report_date.isoformat() if self.actual_report_date else None,
            "status": self.status,
            "remarks": self.remarks,
            "thread": {"id": self.thread.id, "topic": self.thread.topic} if self.thread else None,
            "requirementId": self.requirement_id,
            "requirementCode": f"R-{self.requirement_id:03d}" if self.requirement_id else None,
            "createdBy": self.created_by_user.username if self.created_by_user else None,
            "updatedTs": created_ts(self.updated_at),
            "createdTs": created_ts(self.created_at),
        }


class MobRequirementSet(db.Model):
    """A central requirement: one site, a required-by date, and many skill lines
    (mob_requirements). Many gangs fill it; it shows one overall status."""
    __tablename__ = "mob_requirement_sets"

    id          = db.Column(db.Integer, primary_key=True)
    site        = db.Column(db.String(200), nullable=False, index=True)
    required_by = db.Column(db.Date, nullable=True)
    remarks     = db.Column(db.Text, nullable=True)
    thread_id   = db.Column(db.Integer, db.ForeignKey("gang_threads.id", ondelete="SET NULL"), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    created_by_user = db.relationship("User", foreign_keys=[created_by], lazy=True)
    thread = db.relationship("GangThread", foreign_keys=[thread_id], lazy="joined")
    lines = db.relationship("MobRequirement", backref="req_set", lazy=True, cascade="all, delete-orphan",
                            order_by="MobRequirement.id")
    history = db.relationship("MobRequirementHistory", backref="req_set", lazy=True, cascade="all, delete-orphan",
                              order_by="MobRequirementHistory.id.desc()",
                              primaryjoin="MobRequirementSet.id == MobRequirementHistory.set_id")

    @property
    def code(self):
        return f"R-{self.id:03d}"

    def to_dict(self, alloc=None):
        """`alloc`: requirement_service.allocate() — per skill line, what gangs at this site cover."""
        alloc = alloc or {}
        lines = [l.to_dict(alloc.get(l.id)) for l in self.lines]
        tot = lambda k: sum(l[k] for l in lines)
        required, assigned, deployed = tot("required"), tot("assigned"), tot("deployed")
        if lines and all(l["state"] == "Fulfilled" for l in lines):
            state = "Fulfilled"
        elif lines and all(l["unassigned"] == 0 for l in lines):
            state = "Gangs assigned"
        elif assigned:
            state = "Partly assigned"
        else:
            state = "Open"
        gangs = {}
        for l in lines:
            for g in l["gangs"]:
                cur = gangs.setdefault(g["gangId"], {"gangId": g["gangId"], "gangLeader": g["gangLeader"], "planned": 0, "actual": 0})
                cur["planned"] += g["planned"]; cur["actual"] += g["actual"]
        return {
            "id": self.id,
            "code": self.code,
            "site": self.site,
            "requiredBy": self.required_by.isoformat() if self.required_by else None,
            "remarks": self.remarks,
            "thread": {"id": self.thread.id, "topic": self.thread.topic} if self.thread else None,
            "lines": lines,
            "skills": [l["skill"] for l in lines],
            "required": required, "assigned": assigned, "deployed": deployed,
            "unassigned": tot("unassigned"), "short": tot("short"), "pending": max(assigned - deployed, 0),
            "state": state,
            "gangs": list(gangs.values()),
            "createdBy": self.created_by_user.username if self.created_by_user else None,
            "createdTs": created_ts(self.created_at),
        }


class MobRequirement(db.Model):
    """One skill line of a requirement set: a skill and how many workers. Gangs at the same
    site in the same skill count towards it (requirement_service.allocate)."""
    __tablename__ = "mob_requirements"

    id          = db.Column(db.Integer, primary_key=True)
    set_id      = db.Column(db.Integer, db.ForeignKey("mob_requirement_sets.id", ondelete="CASCADE"), nullable=True, index=True)
    site        = db.Column(db.String(200), nullable=False, index=True)
    skill       = db.Column(db.String(100), nullable=False, index=True)
    required    = db.Column(db.Integer, nullable=False, default=0)   # manpower needed
    required_by = db.Column(db.Date, nullable=True)                  # when they are needed on site
    remarks     = db.Column(db.Text, nullable=True)
    thread_id   = db.Column(db.Integer, db.ForeignKey("gang_threads.id", ondelete="SET NULL"), nullable=True)

    created_at = db.Column(db.DateTime, default=datetime.utcnow)
    updated_at = db.Column(db.DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)
    created_by = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    created_by_user = db.relationship("User", foreign_keys=[created_by], lazy=True)
    thread = db.relationship("GangThread", foreign_keys=[thread_id], lazy="joined")
    gangs = db.relationship("GangMobilization", backref="requirement", lazy=True,
                            foreign_keys="GangMobilization.requirement_id")
    history = db.relationship("MobRequirementHistory", backref="requirement", lazy=True,
                              cascade="all, delete-orphan", order_by="MobRequirementHistory.id.desc()",
                              primaryjoin="MobRequirement.id == MobRequirementHistory.requirement_id")

    @property
    def code(self):
        return f"R-{self.id:03d}"

    def fulfilment(self, alloc=None):
        """How far gangs fill this requirement. `alloc` comes from requirement_service.allocate():
        gangs at the same site in the same skill, shared out to requirements earliest-date first."""
        a = alloc or {"assigned": 0, "deployed": 0, "gangs": []}
        req = self.required or 0
        assigned, deployed = a["assigned"], a["deployed"]
        if req and deployed >= req:
            state = "Fulfilled"
        elif req and assigned >= req:
            state = "Gangs assigned"
        elif assigned:
            state = "Partly assigned"
        else:
            state = "Open"
        return {"assigned": assigned, "deployed": deployed, "unassigned": max(req - assigned, 0),
                "short": max(req - deployed, 0), "pending": max(assigned - deployed, 0),
                "state": state, "gangs": a["gangs"]}

    def to_dict(self, alloc=None):
        return {
            "id": self.id,
            "code": self.code,
            "site": self.site,
            "skill": self.skill,
            "required": self.required or 0,
            "requiredBy": self.required_by.isoformat() if self.required_by else None,
            "remarks": self.remarks,
            "thread": {"id": self.thread.id, "topic": self.thread.topic} if self.thread else None,
            **self.fulfilment(alloc),
            "setId": self.set_id,
            "createdBy": self.created_by_user.username if self.created_by_user else None,
            "createdTs": created_ts(self.created_at),
        }


class MobRequirementHistory(db.Model):
    """One change to a requirement (more workers, a new date…), with who, when and why."""
    __tablename__ = "mob_requirement_history"

    id             = db.Column(db.Integer, primary_key=True)
    requirement_id = db.Column(db.Integer, db.ForeignKey("mob_requirements.id", ondelete="CASCADE"), nullable=True, index=True)  # older per-line history
    set_id         = db.Column(db.Integer, db.ForeignKey("mob_requirement_sets.id", ondelete="CASCADE"), nullable=True, index=True)
    action         = db.Column(db.String(20), nullable=False, default="updated")
    changes        = db.Column(db.JSON, nullable=True)
    note           = db.Column(db.Text, nullable=True)
    changed_at     = db.Column(db.DateTime, default=datetime.utcnow)
    changed_by     = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    changed_by_user = db.relationship("User", foreign_keys=[changed_by], lazy=True)

    def to_dict(self):
        return {"id": self.id, "action": self.action, "changes": self.changes or {}, "note": self.note,
                "by": self.changed_by_user.username if self.changed_by_user else None,
                "ts": created_ts(self.changed_at)}


class GangMobilizationHistory(db.Model):
    """One change to a requirement: the requirement moves over time (more workers asked for,
    a new reporting date…), so every save keeps what changed, by whom and why."""
    __tablename__ = "gang_mobilization_history"

    id               = db.Column(db.Integer, primary_key=True)
    mobilization_id  = db.Column(db.Integer, db.ForeignKey("gang_mobilizations.id", ondelete="CASCADE"), nullable=False, index=True)
    action           = db.Column(db.String(20), nullable=False, default="updated")   # created / updated
    changes          = db.Column(db.JSON, nullable=True)                             # {field: [old, new]}
    note             = db.Column(db.Text, nullable=True)                             # reason for the change
    changed_at       = db.Column(db.DateTime, default=datetime.utcnow)
    changed_by       = db.Column(db.Integer, db.ForeignKey("users.id", ondelete="SET NULL"), nullable=True)

    changed_by_user = db.relationship("User", foreign_keys=[changed_by], lazy=True)

    def to_dict(self):
        return {
            "id": self.id,
            "action": self.action,
            "changes": self.changes or {},
            "note": self.note,
            "by": self.changed_by_user.username if self.changed_by_user else None,
            "ts": created_ts(self.changed_at),
        }


# ── one spelling per trade ────────────────────────────────────────────────────
# The trade chips the Gang Tracker form always shows; their spelling wins over anything typed.
FIXED_TRADES = ("Electrician", "Plumber", "Welder", "Mason", "Carpenter", "Painter",
                "Helper", "Supervisor", "Driver", "Fitter", "Scaffolder")


def trade_key(v):
    """Same-trade key: case, spaces/punctuation, doubled letters and a plural 's' do not count,
    so "Unskil" / "UNSKILL" / "un-skills" are one trade, but "Painter" and "Pointer" are not."""
    import re
    s = re.sub(r"[^0-9a-z]", "", str(v or "").lower())
    s = re.sub(r"(.)\1+", r"\1", s)
    if len(s) > 3 and s.endswith("s"):
        s = s[:-1]
    return s


def known_trades():
    """Every trade spelling in use: the fixed list, gang leaders, gangs, requirements, mobilizations."""
    seen = list(FIXED_TRADES)
    for col in (GangMember.skill, LabourGang.trade, MobRequirement.skill, GangMobilization.skill):
        seen += [r[0] for r in db.session.query(col).filter(col.isnot(None)).distinct()]
    return seen


def canonical_trade(v, known=None):
    """The spelling to save for a typed trade: an existing trade with the same key if there is one
    (fixed list first), else the typed text with the first letter capital (trade_case)."""
    t = trade_case(v)
    if not t:
        return None
    k = trade_key(t)
    for s in (known if known is not None else known_trades()):
        if s and trade_key(s) == k:
            return trade_case(s) if s not in FIXED_TRADES else s
    return t
