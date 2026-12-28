"""Asset disposal (scrap / sale / write-off) — P3, ASSET_MANAGEMENT_PLAN.md §11 "P3 design" Q4.

Draft → Submit → the project's am_depreciation_disposal path. On final approval:
  * quantity leaves the register: DISPOSAL, Slot(P, P, AVAILABLE|DAMAGED) → out
  * accounting at batch cost (no depreciation before P5), source_type
    "asset_disposal":  Dr disposal-loss CC (app setting)  /  Cr Asset Code CC
Sale proceeds are billed through the normal Sales Invoice — not posted here.
A disposal drafted from an approved loan write-off (source_incident_id) is
accounting-only: its lines have no from_bucket (the quantity left at the
incident). Reback after approval reverses both (UNAPPROVE_MODULES
"asset_disposal": posting + asset_undo).
"""
import uuid
from datetime import date, datetime
from decimal import Decimal

from sqlalchemy.orm import selectinload

from app.extensions import db
from app.models.asset import Asset
from app.models.assetMgmt import AssetBatch, AssetDisposal, AssetDisposalLine, AssetLedger
from app.models.issueTracker import AppSetting
from app.models.user import User
from app.response import res

from .common import LOCK_DISPOSAL_NO, AssetError, d, f, iso, next_no, parse_date, parse_money, parse_qty, ts, usernames
from .doc_flow import EDITABLE, Flow
from .held import allocate_held, get_asset
from .positions import Slot, move, reverse_rows

MODULE = "am_depreciation_disposal"
SOURCE_TYPE = "asset_disposal"
SETTING_KEY = "asset_disposal_loss_cc"
TYPES = ("SCRAP", "SALE", "WRITE_OFF")


# ── setting: which ledger takes the loss ─────────────────────────────────────

def loss_cc():
    """(cc_id, cc_code) of the disposal-loss ledger, or (None, None) if not set."""
    from app.modules.finance.accounting.stock_posting_rules import _resolve_cc_id
    row = AppSetting.query.get(SETTING_KEY)
    code = (row.value or {}).get("ccCode") if row and isinstance(row.value, dict) else None
    if not code:
        return None, None
    return _resolve_cc_id(code)


def get_settings():
    cc_id, code = loss_cc()
    name = None
    if cc_id:
        from app.models.cc_code import CCCode
        cc = CCCode.query.get(cc_id)
        name = getattr(cc, "cc_name", None)
    return res("Asset settings", {"disposalLossCc": code, "disposalLossCcName": name}, 200)


def save_settings(data, user_id, is_admin):
    if not is_admin:
        raise AssetError("Only an administrator can change this setting", 403)
    code = (data.get("disposalLossCc") or "").strip()
    from app.modules.finance.accounting.stock_posting_rules import _resolve_cc_id
    if code and _resolve_cc_id(code)[0] is None:
        raise AssetError(f"CC code {code} not found")
    row = AppSetting.query.get(SETTING_KEY) or AppSetting(key=SETTING_KEY)
    row.value, row.updated_by = ({"ccCode": code} if code else None), user_id
    db.session.add(row)
    db.session.commit()
    return get_settings()


# ── helpers ─────────────────────────────────────────────────────────────────

def _get(did, lock=False):
    q = AssetDisposal.query.filter_by(id=did)
    if lock:
        q = q.populate_existing().with_for_update()
    x = q.first()
    if not x:
        raise AssetError("Disposal not found", 404)
    return x


def _username(user_id):
    u = User.query.get(user_id) if user_id else None
    return u.username if u else None


def _header(x, data):
    t = (data.get("disposalType") or x.disposal_type or "").upper()
    if t not in TYPES:
        raise AssetError("disposalType must be SCRAP, SALE or WRITE_OFF")
    x.disposal_type = t
    if data.get("disposalDate"):
        x.disposal_date = parse_date(data.get("disposalDate"), "disposalDate")
    if "reason" in data:
        x.reason = (data.get("reason") or "").strip() or None
    if "buyerName" in data:
        x.buyer_name = (data.get("buyerName") or "").strip()[:200] or None
    if "expectedProceeds" in data:
        x.expected_proceeds = parse_money(data.get("expectedProceeds"), "expectedProceeds")
    if not x.reason:
        raise AssetError("Give the reason for the disposal")


def _apply_lines(x, rows):
    """Replace the lines. Quantity is checked now and again (under lock) at approval."""
    if x.source_incident_id:
        raise AssetError("Lines of a disposal made from a loan write-off cannot be changed")
    rows = [r for r in rows if r.get("assetCode")]
    if not rows:
        raise AssetError("Add at least one asset")
    for old in list(x.lines):
        db.session.delete(old)
    db.session.flush()
    for i, row in enumerate(rows, 1):
        asset = get_asset(row.get("assetCode"))
        bucket = (row.get("fromBucket") or "AVAILABLE").upper()
        if bucket not in ("AVAILABLE", "DAMAGED"):
            raise AssetError("fromBucket must be AVAILABLE or DAMAGED")
        unit_ids = row.get("unitIds") or []
        q = Decimal(len(unit_ids)) if unit_ids else parse_qty(row.get("qty"), f"Line {i} qty")
        for batch, _owner, qty, units in allocate_held(asset, x.project_code, q, bucket, row.get("batchId"),
                                                      unit_ids, own_only=True):
            for u in (units or [None]):
                db.session.add(AssetDisposalLine(
                    disposal_id=x.id, asset_code=asset.asset_code, batch_id=batch.id, unit_id=u,
                    from_bucket=bucket, qty=Decimal(1) if u else qty, unit_cost=batch.unit_cost,
                    remarks=(row.get("remarks") or "")[:500] or None))
    db.session.flush()
    db.session.refresh(x)


def _check(x):
    if not x.lines:
        raise AssetError("Add at least one asset")
    if loss_cc()[0] is None:
        raise AssetError("The disposal-loss ledger is not set — ask Finance / an administrator to set it "
                         "under Asset Disposal → Settings")


def _on_final(x, user_id):
    total = Decimal(0)
    for ln in x.lines:
        batch = AssetBatch.query.get(ln.batch_id)
        if ln.from_bucket:          # quantity leaves the register now
            move(batch, ln.qty, txn_type="DISPOSAL", ref_type="DISPOSAL", ref_id=x.id, ref_line_id=ln.id,
                 ref_no=x.disposal_no, src=Slot(x.project_code, x.project_code, ln.from_bucket), dst=None,
                 unit_ids=[ln.unit_id] if ln.unit_id else None, txn_date=x.disposal_date, user_id=user_id,
                 approved_by=user_id, require_tagged=False,
                 remarks=f"{x.disposal_type.replace('_', '-').title()}: {x.reason or ''}"[:1000])
        ln.unit_cost = batch.unit_cost
        ln.amount = (d(ln.qty) * d(batch.unit_cost)).quantize(Decimal("0.01"))
        total += ln.amount
    x.total_value = total
    db.session.flush()
    from app.modules.finance.accounting.posting_engine import PostingError, post_document
    try:
        post_document(SOURCE_TYPE, x.id, user_id)
    except PostingError as e:
        raise AssetError(f"Accounting: {e}")


def _on_reject(x, user_id):
    pass


flow = Flow(MODULE, lambda x: x.project_code, _on_final, check=_check, label="Asset Disposal")


# ── accounting rule (registered in posting_rules._POSTING_RULES) ─────────────

def posting_lines(disposal_id):
    from app.modules.finance.accounting.stock_posting_rules import _asset_cc, _header as hdr, _line
    x = AssetDisposal.query.get(disposal_id)
    if not x or x.workflow_status != "Approved":
        return None, []
    loss_id, loss_code = loss_cc()
    if loss_id is None:
        from app.modules.finance.accounting.posting_engine import PostingError
        raise PostingError("Disposal-loss ledger (asset setting) is not set")
    lines, total = [], Decimal(0)
    for ln in x.lines:
        amt = d(ln.amount)
        if amt <= 0:
            continue
        cc_id, cc_code = _asset_cc(ln.asset_code)
        what = ln.unit.unit_tag if ln.unit else (ln.batch.batch_no if ln.batch else "")
        lines.append(_line(cc_id, cc_code, "Cr", amt, x.project_code,
                           f"{x.disposal_type.replace('_', ' ').title()} {ln.asset_code} {what} qty={d(ln.qty):g}",
                           ln.id))
        total += amt
    if total <= 0:
        return None, []
    lines.append(_line(loss_id, loss_code, "Dr", total, x.project_code,
                       f"Loss on disposal of assets: {x.disposal_no}"))
    h = hdr(x.disposal_date, x.disposal_no, x.project_code)
    h["remarks"] = f"Asset {x.disposal_type.replace('_', ' ').lower()}: {x.reason or ''}"[:500]
    return h, lines


# ── document ────────────────────────────────────────────────────────────────

def _new(project, user_id, disposal_date=None, data=None, **kw):
    x = AssetDisposal(
        disposal_no=next_no(AssetDisposal, "disposal_no", "AD-", LOCK_DISPOSAL_NO, width=5),
        disposal_uuid=str(uuid.uuid4()), project_code=project, disposal_date=disposal_date or date.today(),
        workflow_status="Draft", current_level=0, locked=False, created_by=user_id,
        created_at=datetime.utcnow(), updated_at=datetime.utcnow(), **kw)
    if data is not None:
        _header(x, data)
    db.session.add(x)
    db.session.flush()
    return x


def create(data, user_id):
    project = (data.get("projectCode") or "").strip()
    if not project:
        raise AssetError("projectCode required")
    x = _new(project, user_id, parse_date(data.get("disposalDate"), "disposalDate"), data=data)
    _apply_lines(x, data.get("lines") or [])
    db.session.commit()
    return res("Disposal created", {"id": x.id, "disposalNo": x.disposal_no, "uuid": x.disposal_uuid}, 201)


def edit(did, data, user_id):
    x = _get(did, lock=True)
    if x.workflow_status not in EDITABLE:
        raise AssetError("Only a Draft or sent-back disposal can be edited")
    _header(x, data)
    if "lines" in data and not x.source_incident_id:
        _apply_lines(x, data.get("lines") or [])
    x.updated_by, x.updated_at = user_id, datetime.utcnow()
    if x.workflow_status == "Reback":
        x.correction_sent_at = None
    db.session.commit()
    return res("Disposal updated", {"id": x.id}, 200)


def delete(did, user_id):
    x = _get(did, lock=True)
    if x.workflow_status not in EDITABLE:
        raise AssetError("Only a Draft or sent-back disposal can be deleted")
    x.workflow_status, x.status, x.updated_by = "Cancelled", "Inactive", user_id
    db.session.commit()
    return res("Disposal cancelled", {"id": x.id}, 200)


def draft_from_incident(inc, user_id):
    """Approved loan write-off (P2) → Draft disposal at the lender, accounting only."""
    ll = inc.loan_line
    if AssetDisposal.query.filter(AssetDisposal.source_incident_id == inc.id,
                                  AssetDisposal.workflow_status != "Cancelled").first():
        return None
    x = _new(inc.lender_project_code, user_id, inc.incident_date, disposal_type="WRITE_OFF",
             source_incident_id=inc.id,
             reason=f"Lost on loan {inc.loan.loan_no} at {inc.borrower_project_code} "
                    f"(incident {inc.incident_no}): {inc.remarks or ''}"[:2000])
    db.session.add(AssetDisposalLine(disposal_id=x.id, asset_code=ll.asset_code, batch_id=ll.batch_id,
                                     unit_id=inc.unit_id, from_bucket=None, qty=inc.qty,
                                     unit_cost=ll.batch.unit_cost if ll.batch else None,
                                     remarks="Already written off at the incident — accounting only"))
    db.session.flush()
    return x


def incident_blocker(inc):
    """Undoing a loan write-off: its disposal must not be approved / pending."""
    x = AssetDisposal.query.filter(AssetDisposal.source_incident_id == inc.id,
                                   AssetDisposal.workflow_status.notin_(("Cancelled", "Rejected"))).first()
    if x and x.workflow_status not in EDITABLE:
        return f"Asset Disposal {x.disposal_no} ({x.workflow_status}) — reback it first"
    return None


def cancel_incident_draft(inc, user_id):
    for x in AssetDisposal.query.filter(AssetDisposal.source_incident_id == inc.id,
                                        AssetDisposal.workflow_status.in_(EDITABLE)).all():
        x.workflow_status, x.status, x.updated_by = "Cancelled", "Inactive", user_id


# workflow/unapprove.py hook (reback after approval). The posting reversal is
# done by unapprove itself ("posting": "asset_disposal").
def undo_disposal(record, user_id=None, remarks=None):
    rows = AssetLedger.query.filter_by(ref_type="DISPOSAL", ref_id=record.id,
                                       is_reversal=False, is_reversed=False).all()
    reverse_rows(rows, user_id, remarks or f"Reback of {record.disposal_no}")
    record.total_value = None


# ── read ─────────────────────────────────────────────────────────────────────

def _asset_names(codes):
    return dict(db.session.query(Asset.asset_code, Asset.asset_name).filter(Asset.asset_code.in_(codes)).all()) \
        if codes else {}


def out_many(q, full=True):
    """out() of every disposal of the query, with everything the rows share read once."""
    line = selectinload(AssetDisposal.lines)
    rows = q.options(selectinload(AssetDisposal.incident), line.selectinload(AssetDisposalLine.batch),
                     line.selectinload(AssetDisposalLine.unit)).all()
    shared = {"assets": _asset_names({ln.asset_code for x in rows for ln in x.lines}),
              "users": usernames(x.created_by for x in rows), "vouchers": {}}
    if full and rows:
        from app.modules.finance.accounting.posting_engine import active_voucher_nos
        shared["vouchers"] = active_voucher_nos(SOURCE_TYPE, [x.id for x in rows])
    return [out(x, full, shared) for x in rows]


def out(x, full=True, shared=None):
    """shared: what out_many has read for the whole list."""
    codes = {ln.asset_code for ln in x.lines}
    names = shared["assets"] if shared else _asset_names(codes)
    est = sum((d(ln.qty) * d(ln.batch.unit_cost if ln.batch else 0) for ln in x.lines), Decimal(0))
    o = {
        "id": x.id, "uuid": x.disposal_uuid, "disposalNo": x.disposal_no, "projectCode": x.project_code,
        "disposalDate": iso(x.disposal_date), "disposalType": x.disposal_type, "reason": x.reason,
        "buyerName": x.buyer_name, "expectedProceeds": f(x.expected_proceeds),
        "sourceIncidentId": x.source_incident_id,
        "sourceIncidentNo": x.incident.incident_no if x.incident else None,
        "totalValue": f(x.total_value), "bookValue": f(x.total_value if x.total_value is not None else est),
        "assets": ", ".join(f"{k} {names.get(k) or ''}".strip() for k in sorted(codes)),
        "totalQty": f(sum((d(ln.qty) for ln in x.lines), Decimal(0))), "lineCount": len(x.lines),
        "workflowStatus": x.workflow_status, "status": x.status, "currentLevel": x.current_level,
        "locked": bool(x.locked), "createdBy": shared["users"].get(x.created_by) if shared else _username(x.created_by),
        "createdTs": x.created_at.isoformat() + "Z" if x.created_at else None,
        "submittedAt": ts(x.submitted_at), "finalApprovedAt": ts(x.final_approved_at),
    }
    if full:
        o["lines"] = [{
            "id": ln.id, "assetCode": ln.asset_code, "assetName": names.get(ln.asset_code),
            "batchId": ln.batch_id, "batchNo": ln.batch.batch_no if ln.batch else None,
            "unitId": ln.unit_id, "unitTag": ln.unit.unit_tag if ln.unit else None,
            "serialNo": ln.unit.serial_no if ln.unit else None, "fromBucket": ln.from_bucket,
            "qty": f(ln.qty), "unitCost": f(ln.unit_cost if ln.unit_cost is not None
                                            else (ln.batch.unit_cost if ln.batch else None)),
            "amount": f(ln.amount if ln.amount is not None
                        else d(ln.qty) * d(ln.batch.unit_cost if ln.batch else 0)),
            "remarks": ln.remarks,
        } for ln in x.lines]
        if shared:
            o["voucherNo"] = shared["vouchers"].get(x.id)
        else:
            from app.modules.finance.accounting.posting_engine import active_posting
            p = active_posting(SOURCE_TYPE, x.id)
            o["voucherNo"] = p.voucher_no if p else None
    return o


def get(did):
    return res("Asset disposal", out(_get(did)), 200)


def get_by_uuid(u):
    x = AssetDisposal.query.filter_by(disposal_uuid=u).first()
    if not x:
        raise AssetError("Disposal not found", 404)
    return res("Asset disposal", out(x), 200)


def list_(args):
    q = AssetDisposal.query
    if args.get("projectCode"):
        q = q.filter(AssetDisposal.project_code == args["projectCode"])
    if args.get("status"):
        q = q.filter(AssetDisposal.workflow_status.in_(args["status"].split(",")))
    return res("Asset disposals", out_many(q.order_by(AssetDisposal.id.desc()), full=False), 200)
