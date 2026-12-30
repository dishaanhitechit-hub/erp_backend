"""
CC-wise basic / GST of one BRB (vendor bill check) — the rows a Purchase Bill is
made from. Used by BRR Billing and Purchase Bill, so both always show the same.

Every billed line counts:
  * an item line goes to its item's CC (the same CC its GRN was charged to);
  * an Asset Code line goes to the asset's Fixed-Asset CC;
  * a service line (SRN) goes to its item's CC.
"""
from decimal import Decimal


def cc_summary(brb_id, billing_type, strict=False):
    """[{ccCode, ccName, basicAmount, gstAmount}] with Decimal amounts.
    strict: a service item without a CC raises ValueError (it could not be booked)."""
    from app.models.brbMaster import BrbItem
    from app.models.cc_code import CCCode
    from app.modules.finance.accounting.stock_posting_rules import _build_item_cc_map, _item_cc

    rows = BrbItem.query.filter_by(brb_id=brb_id).order_by(BrbItem.id).all()
    lines = []                                  # (item code, asset code, basic, gst)
    for b in rows:
        if billing_type == "GRN":
            gi = b.grn_item
            oi = gi.order_item if gi else None
            asset = next((x.asset_code for x in (gi, oi) if x is not None and x.is_asset and x.asset_code), None)
            code = (gi.item_code if gi else None) or (oi.item_code if oi else None)
        else:
            si = b.srn_item
            oi = si.pw_order_item if si else None
            asset, code = None, (oi.item_code if oi else None)
        lines.append((code, asset, Decimal(str(b.amount or 0)), Decimal(str(b.gst_amount or 0))))

    cc_map = _build_item_cc_map({l[0] for l in lines}, {l[1] for l in lines})
    totals = {}
    for code, asset, basic, gst in lines:
        if billing_type == "GRN":
            cc_id, cc_code = _item_cc(code, cc_map, asset_code=asset)     # same fallback as the GRN posting
        else:
            cc_id, cc_code = cc_map.get(code) or (None, None)
            if cc_id is None:
                if strict:
                    raise ValueError(f"Item {code or '(blank)'} has no CC code — set it in the Item master")
                continue
        t = totals.setdefault(cc_code, {"ccId": cc_id, "basic": Decimal("0"), "gst": Decimal("0")})
        t["basic"] += basic
        t["gst"] += gst
    names = dict(CCCode.query.with_entities(CCCode.cc_code, CCCode.cc_name)
                 .filter(CCCode.cc_code.in_(list(totals))).all()) if totals else {}
    return [{"ccCode": k, "ccName": names.get(k), "basicAmount": t["basic"], "gstAmount": t["gst"]}
            for k, t in totals.items()]
