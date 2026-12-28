
from app.utils.date_utils import created_ts
import uuid as _uuid
from collections import defaultdict
from datetime import datetime,date
from sqlalchemy.exc import SQLAlchemyError
from unicodedata import decimal

from app.extensions import db
from app.utils.pagination import paginate_query
from app.response import res
from app.models.project import Project
from app.models.category_group import CategoryMaster
from app.models.item import Item
from app.modules.work_flow import *

from app.models.indent_master import IndentMaster
from app.models.indent_item import IndentItem
from app.models.approval_path import *
from app.cloudinary_uploader import *
from app.models.cc_code import CCCode
from app.modules.master.asset_cc import fixed_asset_cc_condition
from app.models.category_group import GroupMaster
from app.models.unit import Unit
from sqlalchemy import func, case
from app.models.orderMaster import OrderMaster, OrderItem
from app.models.companies import Company
from app.models.asset import Asset
from app.models.user import User
from app.modules.communication import whatsapp_events as wa



# GENERATE INDENT NUMBER


def generate_indent_no():
    last = (
        db.session.query(IndentMaster.indent_no)
        .order_by(IndentMaster.id.desc())
        .with_for_update()   # row-level lock — blocks concurrent reads until commit
        .first()
    )

    if last:
        try:
            last_serial = int(last[0])
        except:
            last_serial = 350000
    else:
        last_serial = 350000

    next_serial = last_serial + 1

    # suffix width logic:
    # 350001–359999  → suffix width 4
    # 3500001–3599999 → suffix width 5 ... etc.
    return str(next_serial)



# CREATE INDENT


def create_indent(data,files=None, created_by=None):

    try:

        project = Project.query.filter_by(
            project_code=data.get("projectCode")
        ).first()

        if not project:
            return res("Invalid project code", [], 400)

        # ==========================================
        # VALIDATE CATEGORY
        # ==========================================

        category = CategoryMaster.query.filter_by(
            fixed_code=data.get("categoryCode")
        ).first()

        if not category:
            return res("Invalid category code", [], 400)


        # VALIDATE ITEMS


        items = data.get("items", [])

        if not items:
            return res("Indent items required", [], 400)

        xtem = generate_indent_no()
        new_uuid = str(_uuid.uuid4())
        supporting_file = None

        indent_file = files.get(
            "indentFile"
        )

        if not indent_file:
            return res(
                "Indent file is required",
                [],
                400
            )
        supporting_file = (

                upload_file_to_bunny(

                    file=
                    indent_file,

                    mainFolder=
                    "indent",

                    subFolder=
                    xtem
                    ,

                    fileName=
                    "support"

                )

            )
        # CREATE MASTER

        indent = IndentMaster(

            indent_no=xtem,
            indent_uuid=new_uuid,
            supporting_file=supporting_file,
            project_code=data.get(
                "projectCode"
            ),

            category_code=data.get(
                "categoryCode"
            ),

            indent_date=data.get("indentDate"),

            priority=data.get(
                "priority"
            ),

            required_within=data.get(
                "requiredWithin"
            ),

            indent_placed_by=data.get(
                "indentPlacedBy"
            ),

            site_reg_serial_no=data.get(
                "siteRegSerialNo"
            ),

            sale_order_no=data.get(
                "saleOrderNo"
            ),

            remarks=data.get(
                "remarks"
            ),

            order_status="Pending",

            # workflow

            workflow_status="Draft",

            current_level=0,

            locked=False,

            created_by=created_by
        )

        db.session.add(indent)
        db.session.flush()

        # ==========================================
        # CREATE ITEMS
        # ==========================================

        for row in items:

            is_asset = bool(row.get("isAsset", False))
            item_code_val = row.get("itemCode")
            qty = row.get("qty")

            if is_asset:
                # validate against assets table
                asset = Asset.query.filter_by(asset_code=item_code_val).first()

                if not asset:
                    db.session.rollback()
                    return res(
                        f"Invalid asset code : {item_code_val}",
                        [],
                        400
                    )

                if asset.category_code != data.get("categoryCode"):
                    db.session.rollback()
                    return res(
                        f"Asset {asset.asset_code} does not belong to category {data.get('categoryCode')}",
                        [],
                        400
                    )

                if not qty or float(qty) <= 0:
                    db.session.rollback()
                    return res(f"Invalid qty for asset {asset.asset_code}", [], 400)

                indent_item = IndentItem(
                    indent_id=indent.id,
                    is_asset=True,
                    asset_code=asset.asset_code,
                    item_code=None,
                    qty=qty,
                    location=row.get("location"),
                    note=row.get("note"),
                    created_by=created_by
                )

            else:
                # validate against items table
                item = Item.query.filter_by(item_code=item_code_val).first()

                if not item:
                    db.session.rollback()
                    return res(
                        f"Invalid item code : {item_code_val}",
                        [],
                        400
                    )

                if item.category_code != data.get("categoryCode"):
                    db.session.rollback()
                    return res(
                        f"Item {item.item_code} does not belong to category {data.get('categoryCode')}",
                        [],
                        400
                    )

                if not qty or float(qty) <= 0:
                    db.session.rollback()
                    return res(f"Invalid qty for item {item.item_code}", [], 400)

                indent_item = IndentItem(
                    indent_id=indent.id,
                    is_asset=False,
                    item_code=item.item_code,
                    asset_code=None,
                    qty=qty,
                    location=row.get("location"),
                    note=row.get("note"),
                    created_by=created_by
                )

            db.session.add(indent_item)

        # COMMIT


        db.session.commit()

        return res(
            "Indent created successfully",
            {
                "indentId": indent.id,
                "indentNo": indent.indent_no,
                "uuid": indent.indent_uuid
            },
            200
        )

    except SQLAlchemyError as e:

        db.session.rollback()

        return res(str(e), [], 500)

    except Exception as e:

        db.session.rollback()

        return res(str(e), [], 500)


# INDENT LIST


def get_indent_list(filters=None):

    try:

        query = IndentMaster.query

        if filters:

            if filters.get("projectCode"):
                query = query.filter(
                    IndentMaster.project_code ==
                    filters.get("projectCode")
                )

            if filters.get("status"):
                query = query.filter(
                    IndentMaster.workflow_status ==
                    filters.get("status")
                )

            if filters.get("categoryCode"):
                query = query.filter(
                    IndentMaster.category_code ==
                    filters.get("categoryCode")
                )

        indents = paginate_query(query.order_by(IndentMaster.id.desc()))[0]

        # ── batch: booked qty per indent item (excludes rejected orders) ──
        indent_ids = [row.id for row in indents]
        booking_map = defaultdict(list)

        if indent_ids:
            booked_rows = (
                db.session.query(
                    IndentItem.indent_id,
                    IndentItem.qty.label("indent_qty"),
                    func.coalesce(
                        func.sum(
                            case(
                                (OrderMaster.workflow_status.notin_(("Rejected", "Cancelled")),
                                 OrderItem.qty),
                                else_=0
                            )
                        ),
                        0
                    ).label("booked_qty")
                )
                .filter(IndentItem.indent_id.in_(indent_ids))
                .outerjoin(
                    OrderItem,
                    OrderItem.indent_item_id == IndentItem.id
                )
                .outerjoin(
                    OrderMaster,
                    OrderMaster.id == OrderItem.order_id
                )
                .group_by(
                    IndentItem.indent_id,
                    IndentItem.id,
                    IndentItem.qty
                )
                .all()
            )

            for r in booked_rows:
                booking_map[r.indent_id].append({
                    "indent_qty": float(r.indent_qty),
                    "booked_qty": float(r.booked_qty)
                })

        def compute_order_status(indent_id):
            items = booking_map.get(indent_id, [])
            if not items:
                return "Pending"
            if all(i["booked_qty"] >= i["indent_qty"] for i in items):
                return "Completed"
            if any(i["booked_qty"] > 0 for i in items):
                return "Ongoing"
            return "Pending"

        data = []

        for row in indents:

            data.append({

                "id": row.id,

                "indentNo": row.indent_no,

                "projectCode": row.project_code,

                "categoryCode": row.category_code,

                "indentCategoryName": row.category.category_name,

                "priority": row.priority,

                "indentStatus": row.workflow_status,

                "orderStatus": compute_order_status(row.id),
                "indentDate" : row.indent_date,
                "placedBy" : row.creator.username if row.creator else None,
                "createdAt": row.created_at.strftime(
                    "%Y-%m-%d %H:%M:%S"
                ) if row.created_at else None,
                "createdTs": created_ts(row.created_at),
            })

        return res(
            "Indent list fetched successfully",
            data,
            200
        )

    except Exception as e:

        return res(str(e), [], 500)


# =========================================================
# GET SINGLE INDENT
# =========================================================

def get_indent_details(indent_id):

    try:

        indent = IndentMaster.query.get(indent_id)

        if not indent:
            return res("Indent not found", [], 404)

        item_rows = []

        for row in indent.indent_items:

            if row.is_asset:
                item_code  = row.asset_code
                item_name  = row.asset.asset_name if row.asset else None
                unit       = row.asset.unit.short_name if row.asset and row.asset.unit else None
            else:
                item_code  = row.item_code
                item_name  = row.item.item_name if row.item else None
                unit       = row.item.unit.short_name if row.item and row.item.unit else None

            item_rows.append({

                "id": row.id,

                "itemCode": item_code,

                "itemName": item_name,

                "qty": float(row.qty),

                "location": row.location,

                "note": row.note,

                "unit": unit,

                "isAsset": row.is_asset
            })

        response = {

            "id": indent.id,

            "indentNo": indent.indent_no,
            "uuid": indent.indent_uuid,
            "projectCode": indent.project_code,

            "categoryCode": indent.category_code,
            "indentDate": str(indent.indent_date) if indent.indent_date else None,
            "priority": indent.priority,
            "siteRegSerialNo":indent.site_reg_serial_no,
            "saleOrderNo":indent.sale_order_no,
            "requiredWithin": str(indent.required_within)
            if indent.required_within else None,

            "indentPlacedBy": indent.indent_placed_by,

            "remarks": indent.remarks,

            "indentStatus": indent.workflow_status,

            "items": item_rows,
            "currentLevel": indent.current_level,
            "indentFile":indent.supporting_file,
            "locked": indent.locked,
            "submittedAt":
                str(indent.submitted_at)
                if indent.submitted_at
                else None,
            "finalApprovedAt":
                str(indent.final_approved_at)
                if indent.final_approved_at
                else None,
            "rejectedAt":
                str(indent.rejected_at)
                if indent.rejected_at
                else None,
        }

        return res(
            "Indent details fetched successfully",
            response,
            200
        )

    except Exception as e:

        return res(str(e), [], 500)

def get_items_by_category(category_code, asset_filter="exclude"):
    # asset_filter: "only" | "exclude" | "all"
    try:
        query = (
            db.session.query(
                Item.id,
                Item.item_code,
                Item.item_name,
                Item.item_description,
                Item.gst_percentage,
                Unit.short_name.label("unit_name"),
                CCCode.cc_code.label("cc_code")
            )
            .outerjoin(CCCode, CCCode.id == Item.cc_code_id)
            .outerjoin(GroupMaster, GroupMaster.id == CCCode.group_id)
            .outerjoin(Unit, Unit.id == Item.unit_id)
            .filter(Item.status == "Active")
        )

        if category_code:
            query = query.filter(Item.category_code == category_code)

        if asset_filter == "only":
            query = query.filter(CCCode.id.isnot(None), fixed_asset_cc_condition())
        elif asset_filter == "exclude":
            query = query.filter(
                (CCCode.id == None) | ~fixed_asset_cc_condition()
            )
        # "all" -> no group_name filter at all, so both assets and materials come through

        rows = query.all()

        result = []

        for row in rows:

            result.append({
                "id": row.id,

                "itemCode": row.item_code,

                "itemDisplayCode": (
                    f"{row.cc_code}{row.item_code}"
                    if row.cc_code else None
                ),

                "itemName": row.item_name,

                "description": row.item_description,

                "unit": row.unit_name,

                "gst": (
                    float(row.gst_percentage)
                    if row.gst_percentage else 0
                ),
                "isAsset": False
            })

        # When asset_filter == "all" and category is MAT_001,
        # also pull from the Asset table and concat into result
        if asset_filter == "all" and category_code == "MAT_001":
            asset_rows = (
                db.session.query(
                    Asset.id,
                    Asset.asset_code,
                    Asset.asset_name,
                    Asset.asset_description,
                    Asset.gst_percentage,
                    Unit.short_name.label("unit_name"),
                    CCCode.cc_code.label("cc_code")
                )
                .outerjoin(CCCode, CCCode.id == Asset.cc_code_id)
                .outerjoin(Unit, Unit.id == Asset.unit_id)
                .filter(Asset.status == "Active")
                .filter(Asset.category_code == "MAT_001")
                .all()
            )

            for row in asset_rows:
                result.append({
                    "id": row.id,
                    "itemCode": row.asset_code,
                    "itemDisplayCode": (
                        f"{row.cc_code}{row.asset_code}"
                        if row.cc_code else None
                    ),
                    "itemName": row.asset_name,
                    "description": row.asset_description,
                    "unit": row.unit_name,
                    "gst": (
                        float(row.gst_percentage)
                        if row.gst_percentage else 0
                    ),
                    "isAsset": True
                })

        return res(
            "Items fetched successfully",
            result,
            200
        )

    except Exception as e:

        return res(str(e), [], 500)

def update_indent(indent_id, data, files=None, updated_by=None):

    try:

        indent = IndentMaster.query.get(indent_id)

        if not indent:
            return res("Indent not found", [], 404)

        # ==========================================
        # ALLOW ONLY DRAFT EDIT
        # ==========================================

        if indent.locked:
            return res("Indent cannot be edited", [], 400)

        # ==========================================
        # REMARKS REQUIRED
        # ==========================================

        remarks = data.get("remarks")

        if not remarks:
            return res("Remarks required", [], 400)

        indent.remarks = remarks

        # ==========================================
        # CATEGORY CHANGE OPTIONAL
        # ==========================================

        if "categoryCode" in data:

            category = CategoryMaster.query.filter_by(fixed_code=data.get("categoryCode")).first()

            if not category:
                return res("Invalid category code", [], 400)

            indent.category_code = data.get("categoryCode")

        category_code = indent.category_code

        # ==========================================
        # UPDATE OPTIONAL FIELDS
        # ==========================================

        if "priority" in data:
            indent.priority = data["priority"]

        if "requiredWithin" in data:
            indent.required_within = data["requiredWithin"]

        if "indentPlacedBy" in data:
            indent.indent_placed_by = data["indentPlacedBy"]

        if "siteRegSerialNo" in data:
            indent.site_reg_serial_no = data["siteRegSerialNo"]

        if "saleOrderNo" in data:
            indent.sale_order_no = data["saleOrderNo"]

        # ==========================================
        # UPDATE FILE OPTIONAL
        # ==========================================

        indent_file = files.get("indentFile") if files else None

        if indent_file:
            if indent.supporting_file:
                delete_file_from_storage(indent.supporting_file)
            indent.supporting_file = upload_file_to_bunny(
                file=indent_file,
                mainFolder="indent",
                subFolder=indent.indent_no,
                fileName=f"support_{int(__import__('time').time())}",
            )
        elif data.get("clearIndentFile") == "true":
            delete_file_from_storage(indent.supporting_file)
            indent.supporting_file = None
        # ==========================================
        # UPDATE ITEMS ONLY IF SENT
        # ==========================================

        items = data.get("items")

        if items is not None:

            IndentItem.query.filter_by(indent_id=indent.id).delete()

            for row in items:

                is_asset = bool(row.get("isAsset", False))
                item_code_val = row.get("itemCode")
                qty = row.get("qty")

                if is_asset:
                    asset = Asset.query.filter_by(asset_code=item_code_val).first()

                    if not asset:
                        db.session.rollback()
                        return res(f"Invalid asset code: {item_code_val}", [], 400)

                    if asset.category_code != category_code:
                        db.session.rollback()
                        return res(f"Asset {asset.asset_code} does not belong to category {category_code}", [], 400)

                    if not qty or float(qty) <= 0:
                        return res(f"Invalid qty for asset {asset.asset_code}", [], 400)

                    indent_item = IndentItem(
                        indent_id=indent.id,
                        is_asset=True,
                        asset_code=asset.asset_code,
                        item_code=None,
                        qty=qty,
                        location=row.get("location"),
                        note=row.get("note"),
                        created_by=updated_by
                    )

                else:
                    item = Item.query.filter_by(item_code=item_code_val).first()

                    if not item:
                        db.session.rollback()
                        return res(f"Invalid item code: {item_code_val}", [], 400)

                    if item.category_code != category_code:
                        db.session.rollback()
                        return res(f"Item {item.item_code} does not belong to category {category_code}", [], 400)

                    if not qty or float(qty) <= 0:
                        return res(f"Invalid qty for item {item.item_code}", [], 400)

                    indent_item = IndentItem(
                        indent_id=indent.id,
                        is_asset=False,
                        item_code=item.item_code,
                        asset_code=None,
                        qty=qty,
                        location=row.get("location"),
                        note=row.get("note"),
                        created_by=updated_by
                    )

                db.session.add(indent_item)

        # ==========================================

        if indent.workflow_status == "Reback":
            indent.correction_sent_at = None

        indent.updated_by = updated_by
        indent.updated_at = datetime.utcnow()

        db.session.commit()

        return res("Indent updated successfully", {
            "indentId": indent.id,
            "indentNo": indent.indent_no,
            "indentFile": indent.supporting_file
        }, 200)

    except SQLAlchemyError as e:

        db.session.rollback()
        return res(str(e), [], 500)

    except Exception as e:

        db.session.rollback()
        return res(str(e), [], 500)

# SUBMIT INDENT


def submit_indent(
        indent_id,
        submitted_by=None
):

    try:

        indent = IndentMaster.query.get(
            indent_id
        )

        if not indent:
            return res(
                "Indent not found",
                [],
                404
            )

        # ==========================================
        # ALREADY SUBMITTED
        # ==========================================

        if indent.workflow_status not in [
            "Draft",
            "Reback"
        ]:

            return res(
                "Indent already submitted",
                [],
                400
            )

        # ==========================================
        # VALIDATE ITEMS EXIST
        # ==========================================

        if not indent.indent_items:

            return res(
                "Indent has no items",
                [],
                400
            )

        # ==========================================
        # RESTART AFTER REBACK
        # ==========================================

        if indent.workflow_status == "Reback":

            indent.current_level = 0

        # ==========================================
        # FIND FIRST APPROVER
        # ==========================================

        first_level = get_first_approver(

            indent.project_code,

            "indent"
        )

        # ==========================================
        # NO APPROVER
        # AUTO APPROVE
        # ==========================================

        if not first_level:

            indent.workflow_status = (
                "Approved"
            )

            indent.locked = True

            indent.approved_by = (
                submitted_by
            )

            indent.submitted_at = (
                datetime.utcnow() )

            indent.final_approved_at = (
                datetime.utcnow()
            )

        else:

            # ======================================
            # START APPROVAL FLOW
            # ======================================

            indent.workflow_status = (
                f"Pending_L"
                f"{first_level.level_no}"
            )

            indent.current_level = (
                first_level.level_no
            )

            indent.locked = True

            indent.submitted_at = (
                datetime.utcnow()
            )


        # HISTORY
        #

        create_history(

            project_code=
            indent.project_code,

            module_code=
            "indent",

            record_id=
            indent.id,

            level_no=
            indent.current_level,

            action=
            "SUBMIT",

            action_by=
            submitted_by
        )

        indent.updated_by = (
            submitted_by
        )
        indent.submitted_by = (submitted_by)

        indent.updated_at = (
            datetime.utcnow()
        )

        db.session.commit()

        try:
            submitter = User.query.get(submitted_by)
            submitter_name = submitter.username if submitter else str(submitted_by)
            if first_level:
                wa.on_submit(
                    module_code="indent",
                    doc_no=indent.indent_no,
                    uuid=str(indent.indent_uuid),
                    project_code=indent.project_code,
                    submitter_name=submitter_name,
                    approver_user=first_level.user,
                    current_level=first_level.level_no,
                    record_id=indent.id,
                )
        except Exception:
            pass

        return res(
            "Indent submitted successfully",
            {
                "indentId":
                    indent.id,

                "indentNo":
                    indent.indent_no,

                "workflowStatus":
                    indent.workflow_status
            },
            200
        )

    except SQLAlchemyError as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )

    except Exception as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )

# =========================================================
# DELETE DRAFT INDENT
# =========================================================

def delete_indent(indent_id):

    try:

        indent = IndentMaster.query.get(indent_id)

        if not indent:
            return res("Indent not found", [], 404)

        # ==========================================
        # ALLOW ONLY DRAFT DELETE
        # ==========================================

        if indent.locked:
            return res(
                "Only editable indent can be deleted",
                [],
                400
            )

        # ==========================================
        # DELETE ITEMS
        # ==========================================

        IndentItem.query.filter_by(
            indent_id=indent.id
        ).delete()

        # ==========================================
        # DELETE MASTER
        # ==========================================

        db.session.delete(indent)

        db.session.commit()

        from app.modules.delete_manager.service import auto_complete_check
        auto_complete_check("INDENT", indent_id)

        return res(
            "Indent deleted successfully",
            [],
            200
        )

    except SQLAlchemyError as e:

        db.session.rollback()

        return res(str(e), [], 500)

    except Exception as e:

        db.session.rollback()

        return res(str(e), [], 500)



def approve_indent(
        indent_id,
        approved_by=None,
        comments=None
):

    try:

        indent = IndentMaster.query.get(
            indent_id
        )

        if not indent:

            return res(
                "Indent not found",
                [],
                404
            )

        # ==========================================
        # ONLY PENDING CAN APPROVE
        # ==========================================

        if not indent.workflow_status.startswith(
            "Pending"
        ):

            return res(
                "Indent not pending",
                [],
                400
            )

        # ==========================================
        # CHECK CURRENT APPROVER
        # ==========================================

        allowed = is_current_approver(

            indent.project_code,

            "indent",

            indent.current_level,

            approved_by
        )
        print(
            "project:",
            indent.project_code
        )

        print(
            "module:",
            "indent"
        )

        print(
            "level:",
            indent.current_level,
            type(
                indent.current_level
            )
        )

        print(
            "approved_by:",
            approved_by,
            type(
                approved_by
            )
        )
        if not allowed:

            return res(
                "You are not current approver",
                [],
                403
            )

        gap = get_gap_level(indent.project_code, "indent", indent.current_level)
        if gap:
            return res(f"L{gap} is not assigned. Please assign it before approving.", [], 400)

        # ==========================================
        # FIND NEXT LEVEL
        # ==========================================

        next_level = get_next_approver(

            indent.project_code,

            "indent",

            indent.current_level
        )

        # ==========================================
        # NEXT LEVEL EXISTS
        # ==========================================

        if next_level:

            create_history(

                project_code=
                indent.project_code,

                module_code=
                "indent",

                record_id=
                indent.id,

                level_no=
                indent.current_level,

                action=
                "APPROVE",

                action_by=
                approved_by,

                comments=
                comments
            )

            indent.current_level = (
                next_level.level_no
            )

            indent.workflow_status = (

                f"Pending_L"
                f"{next_level.level_no}"

            )

        else:

            # ======================================
            # FINAL APPROVE
            # ======================================

            create_history(

                project_code=
                indent.project_code,

                module_code=
                "indent",

                record_id=
                indent.id,

                level_no=
                indent.current_level,

                action=
                "FINAL_APPROVE",

                action_by=
                approved_by,

                comments=
                comments
            )

            indent.workflow_status = (
                "Approved"
            )

            indent.locked = True

            indent.approved_by = (
                approved_by
            )

            indent.final_approved_at = (
                datetime.utcnow()
            )

        indent.updated_by = (
            approved_by
        )

        indent.updated_at = (
            datetime.utcnow()
        )

        db.session.commit()

        try:
            approver_user = User.query.get(approved_by)
            approver_name = approver_user.username if approver_user else str(approved_by)
            prev_level = indent.current_level if not next_level else (indent.current_level - 1 if next_level else indent.current_level)
            if next_level:
                wa.on_approve(
                    module_code="indent",
                    doc_no=indent.indent_no,
                    uuid=str(indent.indent_uuid),
                    project_code=indent.project_code,
                    approver_name=approver_name,
                    prev_level=indent.current_level,
                    next_approver_user=next_level.user,
                    next_level=next_level.level_no,
                    record_id=indent.id,
                )
            else:
                creator_user = User.query.get(indent.created_by)
                wa.on_final_approve(
                    module_code="indent",
                    doc_no=indent.indent_no,
                    uuid=str(indent.indent_uuid),
                    project_code=indent.project_code,
                    approver_name=approver_name,
                    creator_user=creator_user,
                    record_id=indent.id,
                )
        except Exception:
            pass

        return res(

            "Indent approved successfully",

            {

                "indentId":
                indent.id,

                "workflowStatus":
                indent.workflow_status,

                "currentLevel":
                indent.current_level

            },

            200
        )

    except SQLAlchemyError as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )

    except Exception as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )


def reback_indent(
        indent_id,
        reback_by=None,
        comments=None
):

    try:

        indent = IndentMaster.query.get(
            indent_id
        )

        if not indent:

            return res(
                "Indent not found",
                [],
                404
            )

        # ==========================================
        # ONLY PENDING
        # ==========================================

        if not indent.workflow_status.startswith(
            "Pending"
        ):

            return res(
                "Indent not pending",
                [],
                400
            )

        # ==========================================
        # COMMENT REQUIRED
        # ==========================================

        if not comments:

            return res(
                "Comments required",
                [],
                400
            )

        # ==========================================
        # CURRENT APPROVER CHECK
        # ==========================================

        allowed = is_current_approver(

            indent.project_code,

            "indent",

            indent.current_level,

            reback_by
        )

        if not allowed:

            return res(
                "You are not current approver",
                [],
                403
            )

        # ==========================================
        # UPDATE STATUS
        # ==========================================

        indent.workflow_status = (
            "Reback"
        )

        indent.locked = False

        indent.correction_sent_at = (
            datetime.utcnow()
        )

        indent.updated_by = (
            reback_by
        )

        indent.updated_at = (
            datetime.utcnow()
        )

        # ==========================================
        # HISTORY
        # ==========================================

        create_history(

            project_code=
            indent.project_code,

            module_code=
            "indent",

            record_id=
            indent.id,

            level_no=
            indent.current_level,

            action=
            "REBACK",

            action_by=
            reback_by,

            comments=
            comments
        )

        db.session.commit()

        try:
            reback_user = User.query.get(reback_by)
            reback_name = reback_user.username if reback_user else str(reback_by)
            creator_user = User.query.get(indent.created_by)
            wa.on_reback(
                module_code="indent",
                doc_no=indent.indent_no,
                uuid=str(indent.indent_uuid),
                project_code=indent.project_code,
                approver_name=reback_name,
                creator_user=creator_user,
                comments=comments,
                record_id=indent.id,
            )
        except Exception:
            pass

        return res(

            "Indent sent for correction",

            {

                "indentId":
                indent.id,

                "workflowStatus":
                indent.workflow_status

            },

            200
        )

    except SQLAlchemyError as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )

    except Exception as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )


def reject_indent(
        indent_id,
        rejected_by=None,
        comments=None
):

    try:

        indent = IndentMaster.query.get(
            indent_id
        )

        if not indent:

            return res(
                "Indent not found",
                [],
                404
            )

        # ==========================================
        # ONLY PENDING
        # ==========================================

        if not indent.workflow_status.startswith(
            "Pending"
        ):

            return res(
                "Indent not pending",
                [],
                400
            )

        # ==========================================
        # COMMENT REQUIRED
        # ==========================================

        if not comments:

            return res(
                "Comments required",
                [],
                400
            )

        # ==========================================
        # CURRENT APPROVER CHECK
        # ==========================================

        allowed = is_current_approver(

            indent.project_code,

            "indent",

            indent.current_level,

            rejected_by
        )

        if not allowed:

            return res(
                "You are not current approver",
                [],
                403
            )

        # ==========================================
        # REJECT
        # ==========================================

        indent.workflow_status = (
            "Rejected"
        )

        indent.locked = True

        indent.rejected_at = (
            datetime.utcnow()
        )

        indent.rejected_by = (
            rejected_by
        )

        indent.status = (
            "Inactive"
        )

        indent.updated_by = (
            rejected_by
        )

        indent.updated_at = (
            datetime.utcnow()
        )

        # ==========================================
        # HISTORY
        # ==========================================

        create_history(

            project_code=
            indent.project_code,

            module_code=
            "indent",

            record_id=
            indent.id,

            level_no=
            indent.current_level,

            action=
            "REJECT",

            action_by=
            rejected_by,

            comments=
            comments
        )

        db.session.add(
            indent
        )

        db.session.commit()

        try:
            rejected_user = User.query.get(rejected_by)
            rejected_name = rejected_user.username if rejected_user else str(rejected_by)
            creator_user = User.query.get(indent.created_by)
            wa.on_reject(
                module_code="indent",
                doc_no=indent.indent_no,
                uuid=str(indent.indent_uuid),
                project_code=indent.project_code,
                approver_name=rejected_name,
                creator_user=creator_user,
                comments=comments,
                record_id=indent.id,
            )
        except Exception:
            pass

        return res(

            "Indent rejected successfully",

            {

                "indentId":
                indent.id,

                "workflowStatus":
                indent.workflow_status

            },

            200
        )

    except SQLAlchemyError as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )

    except Exception as e:

        db.session.rollback()

        return res(
            str(e),
            [],
            500
        )


def get_indent_history(
        indent_id
):

    try:

        indent = IndentMaster.query.get(
            indent_id
        )

        if not indent:

            return res(
                "Indent not found",
                [],
                404
            )

        rows = get_history(

            "indent",

            indent.id
        )

        data=[]

        for row in rows:

            data.append({

                "id":
                row.id,

                "action":
                row.action,

                "level":
                row.level_no,

                "comments":
                row.comments,

                "actionBy":
                (
                    row.user.username
                    if row.user
                    else None
                ),

                "createdAt":
                row.created_at.strftime(
                    "%Y-%m-%d %H:%M:%S"
                )
                if row.created_at
                else None
            })

        steps = get_approval_steps(
            indent.project_code,
            "indent",
            indent,
            rows
        )

        return res(

            "Indent history fetched successfully",

            {
                "workflowStatus": indent.workflow_status,
                "currentLevel":   indent.current_level,
                "approvalSteps":  steps,
                "history":        data,
            },

            200
        )

    except Exception as e:

        return res(
            str(e),
            [],
            500
        )


# =========================================================
# GET FULL INDENT DETAILS BY UUID
# =========================================================

def _company_info():
    c = Company.query.first()
    if not c:
        return None
    return {
        "companyName":       c.company_name,
        "registeredAddress": c.registered_address,
        "corporateAddress":  c.corporate_address,
        "pan":               c.pan,
        "gstn":              c.gstn,
        "gstnType":          c.gstn_type,
        "state":             c.state,
        "stateCode":         c.state_code,
        "contactPerson":     c.contact_person,
        "contactNumber":     c.contact_number,
        "email":             c.email,
    }


def get_indent_by_uuid(indent_uuid):
    """
    Returns complete indent details identified by its UUID.
    All foreign keys are resolved to human-readable names.
    Items are grouped by item_code with qty totalled.
    GST breakup is calculated per GST slab.
    History contains full action trail with user names.
    """
    try:

        indent = IndentMaster.query.filter_by(
            indent_uuid=indent_uuid
        ).first()

        if not indent:
            return res("Invalid UUID.Try Again ", [], 404)

        # --------------------------------------------------
        # PROJECT  (resolve FK → human fields)
        # --------------------------------------------------
        project = indent.project
        project_info = None
        if project:
            project_info = {
                "projectCode":            project.project_code,
                "projectName":            project.project_name,
                "clientName":             project.client_name,
                # "projectDetails":         project.project_details,
                # "registeredAddress":      project.registered_address,
                # "billingAddress":         project.billing_address,
                # "shippingAddress":        project.shipping_address,
                # "state":                  project.state,
                # "stateCode":              project.state_code,
                # "gstn":                   project.gstn,
                # "projectManager":         project.project_manager,
                # "commercialManager":      project.commercial_manager,
                # "projMgmtContact":        project.proj_mgmt_contact_number,
                # "projMgmtEmail":          project.proj_mgmt_email_id,
                # "commMgmtContact":        project.comm_mgmt_contact_number,
                # "commMgmtEmail":          project.comm_mgmt_email_id,
                # "initialOrderValue":      project.initial_order_value,
                # "revisedOrderValue":      project.revised_order_value,
                # "scheduleDate":           str(project.schedule_date) if project.schedule_date else None,
                # "scheduleCompletionDate": str(project.schedule_completion_date) if project.schedule_completion_date else None,
                # "originalStartDate":      str(project.original_start_date) if project.original_start_date else None,
                # "extendedCompleteDate":   str(project.extended_complete_date) if project.extended_complete_date else None,
                # "projectStatus":          project.status,
            }

        # --------------------------------------------------
        # CATEGORY  (resolve FK → human fields)
        # --------------------------------------------------
        category = indent.category
        category_info = None
        if category:
            category_info = {
                "categoryCode": category.fixed_code,
                "categoryName": category.category_name,
            }

        # --------------------------------------------------
        # USERS  (resolve all user FKs → names)
        # --------------------------------------------------
        def _username(user_obj):
            return user_obj.username if user_obj else None

        creator_name   = _username(indent.creator)
        approver_name  = _username(indent.approver)
        rejector_name  = _username(indent.rejector)
        submitter_name = _username(indent.submitted_user)

        # --------------------------------------------------
        # ITEMS  (group by item_code, sum qty)
        # --------------------------------------------------
        # key = item_code → accumulate qty, carry item meta
        grouped = defaultdict(lambda: {
            "itemCode":        None,
            "itemName":        None,
            "itemDescription": None,
            "hsnSac":          None,
            "unit":            None,
            "gstPercentage":   0.0,
            "totalQty":        0.0,
            "itemStatus":      None,
            "location":        None,
            "note":            None,
            "lineIds":         []
        })

        for row in indent.indent_items:
            code  = row.asset_code if row.is_asset else row.item_code
            entry = grouped[code]

            entry["itemCode"]  = code
            entry["lineIds"].append(row.id)

            if row.is_asset and row.asset:
                ast = row.asset
                entry["itemName"]        = ast.asset_name
                entry["itemDescription"] = ast.asset_description
                entry["hsnSac"]          = ast.hsn_sac
                entry["gstPercentage"]   = (
                    float(ast.gst_percentage)
                    if ast.gst_percentage is not None
                    else 0.0
                )
                if ast.unit:
                    entry["unit"] = ast.unit.short_name
            elif not row.is_asset and row.item:
                itm = row.item
                entry["itemName"]        = itm.item_name
                entry["itemDescription"] = itm.item_description
                entry["hsnSac"]          = itm.hsn_sac
                entry["gstPercentage"]   = (
                    float(itm.gst_percentage)
                    if itm.gst_percentage is not None
                    else 0.0
                )
                if itm.unit:
                    entry["unit"] = itm.unit.short_name

            entry["totalQty"]   += float(row.qty)
            entry["itemStatus"]  = row.item_status
            entry["location"]    = row.location or entry["location"]
            entry["note"]        = row.note or entry["note"]

        items_list = list(grouped.values())

        # --------------------------------------------------
        # GST BREAKUP  (group items by GST slab)
        # qty-based only — no price in indent stage
        # --------------------------------------------------
        gst_slab_map = defaultdict(lambda: {
            "gstPercentage": 0.0,
            "itemCount":     0,
            "totalQty":      0.0,
            "hsnList":       []
        })

        for itm_row in items_list:
            slab_key = str(itm_row["gstPercentage"])
            slab = gst_slab_map[slab_key]
            slab["gstPercentage"] = itm_row["gstPercentage"]
            slab["itemCount"]    += 1
            slab["totalQty"]     += itm_row["totalQty"]
            hsn = itm_row.get("hsnSac")
            if hsn and hsn not in slab["hsnList"]:
                slab["hsnList"].append(hsn)

        gst_breakup = sorted(
            list(gst_slab_map.values()),
            key=lambda x: x["gstPercentage"]
        )

        # Summary totals
        total_items_count = len(items_list)
        total_qty_all     = sum(i["totalQty"] for i in items_list)

        # --------------------------------------------------
        # HISTORY  (full action trail)
        # --------------------------------------------------
        history_rows = get_history("indent", indent.id)
        history_list = []
        for h in history_rows:
            history_list.append({
                "historyId":  h.id,
                "action":     h.action,
                "level":      h.level_no,
                "comments":   h.comments,
                "actionBy":   h.user.username if h.user else None,
                "actionAt":   h.created_at.strftime("%Y-%m-%d %H:%M:%S") if h.created_at else None,
            })

        # --------------------------------------------------
        # COMPOSE FULL RESPONSE
        # --------------------------------------------------
        response = {

            # ── Identity ──────────────────────────────────
            "id":          indent.id,
            "uuid":        indent.indent_uuid,
            "indentNo":    indent.indent_no,

            # ── Company ───────────────────────────────────
            "company":     _company_info(),

            # ── Project (full details, FK resolved) ───────
            "project":     project_info,

            # ── Category (FK resolved) ────────────────────
            "category":    category_info,

            # ── Indent basic fields ───────────────────────
            "indentDate":        str(indent.indent_date) if indent.indent_date else None,
            # "priority":          indent.priority,
            "requiredWithin":    str(indent.required_within) if indent.required_within else None,
            "indentPlacedBy":    indent.indent_placed_by,
            "siteRegSerialNo":   indent.site_reg_serial_no,
            "saleOrderNo":       indent.sale_order_no,
            "remarks":           indent.remarks,
            # "supportingFile":    indent.supporting_file,

            # ── Status flags ─────────────────────────────
            "workflowStatus":    indent.workflow_status,
            "orderStatus":       indent.order_status,
            "recordStatus":      indent.status,
            "currentLevel":      indent.current_level,
            # "locked":            indent.locked,

            # ── People (all FKs resolved to names) ───────
            "createdBy":         creator_name,
            "approvedBy":        approver_name,
            "rejectedBy":        rejector_name,
            "submittedBy":       submitter_name,

            # ── Workflow timestamps ───────────────────────
            "createdAt":         indent.created_at.strftime("%Y-%m-%d %H:%M:%S") if indent.created_at else None,
            "updatedAt":         indent.updated_at.strftime("%Y-%m-%d %H:%M:%S") if indent.updated_at else None,
            "submittedAt":       indent.submitted_at.strftime("%Y-%m-%d %H:%M:%S") if indent.submitted_at else None,
            "finalApprovedAt":   indent.final_approved_at.strftime("%Y-%m-%d %H:%M:%S") if indent.final_approved_at else None,
            "rejectedAt":        indent.rejected_at.strftime("%Y-%m-%d %H:%M:%S") if indent.rejected_at else None,
            "correctionSentAt":  indent.correction_sent_at.strftime("%Y-%m-%d %H:%M:%S") if indent.correction_sent_at else None,

            # ── Items (grouped + totalled per item_code) ──
            "items":             items_list,

            # ── Totals summary ────────────────────────────
            # "summary": {
            #     "totalUniqueItems": total_items_count,
            #     "totalQtyAllItems": round(total_qty_all, 2),
            #     "note": "No unit price recorded at indent stage — monetary totals not applicable"
            # },

            # ── GST breakup (by slab, qty-based) ─────────
            # "gstBreakup":        gst_breakup,

            # ── Full workflow history ─────────────────────
            # "history":           history_list,
        }

        return res(
            "Indent details fetched successfully",
            response,
            200
        )

    except Exception as e:
        return res(str(e), [], 500)

def get_indent_my_approval_status(indent_id, user_id):
    try:
        indent = IndentMaster.query.get(indent_id)
        if not indent:
            return res("Indent not found", [], 404)
        data = get_my_approval_status(indent.project_code, "indent", indent, user_id)
        return res("Approval status", data, 200)
    except Exception as e:
        return res(str(e), [], 500)
