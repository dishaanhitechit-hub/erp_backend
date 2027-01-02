# modules/vendor/service.py
# Service layer for Vendor Master
from app.modules.finance.invoices.notes import is_cost
from app.utils.date_utils import created_ts
import os
import uuid
import json
from flask import g
# from pandas.io.pytables import Term

from app.response import res
from app.utils.pagination import paginate_query
from app.models.vendor import Vendor, VendorProject
from app.modules.master import journal_adjust
from app.models.item import Item
from app.models.asset import *
from app.models.cc_code import *
from app.models.unit import *
from app.models.category_group import *
from app.models.term_conditions import *
from app.extensions import db
from app.cloudinary_uploader import *
from app.modules.helper import get_category_by_head_under,get_cc_code_list
from app.modules.master.asset_cc import fixed_asset_cc_condition
from app.modules.master.supplier_service import sync_vendor_to_suppliers, auto_create_or_link_supplier
from app.modules.master.sub_group_service import sub_group_path_fields
from app.utils.audit_utils import audit_fields as _audit, read_audit_users
from app.utils.cache_registry import cached_list
from sqlalchemy.orm import joinedload, noload, selectinload



# Vendor Code generators
def generate_ledger_code(is_debtor=False):
    if is_debtor:
        last = Vendor.query.filter(Vendor.is_debtor == True).order_by(Vendor.id.desc()).first()
        if not last:
            return "270001"
        try:
            last_num = int(last.ledger_code)
        except:
            last_num = 270000
        return str(max(last_num + 1, 270001))
    else:
        last = Vendor.query.filter(Vendor.is_debtor.isnot(True)).order_by(Vendor.id.desc()).first()
        if not last:
            return "260001"
        try:
            last_num = int(last.ledger_code)
        except:
            last_num = 260000
        return str(max(last_num + 1, 260001))

def generate_item_code():
    last_item = Item.query.order_by(
        Item.id.desc()
    ).first()

    if not last_item:
        return "001"

    try:
        last_number = int(last_item.item_code)
    except:
        last_number = 0

    new_number = last_number + 1

    return f"{new_number:03d}"

def generate_asset_code():
    last_asset = Asset.query.order_by(
        Asset.id.desc()
    ).first()

    if not last_asset:
        return "001"

    try:
        last_number = int(last_asset.asset_code)
    except:
        last_number = 0

    new_number = last_number + 1

    return f"{new_number:03d}"

# CREATE VENDOR
def create_vendor(request):
    data = request.form
    files = request.files

    is_debtor = data.get("isDebtor", "false").lower() == "true"

    vendor = Vendor(
        ledger_code=generate_ledger_code(is_debtor=is_debtor),
        is_debtor=is_debtor,
        ledger_name=data.get("ledgerName"),
        registered_address=data.get("registeredAddress"),
        corporate_address=data.get("corporateAddress"),

        category_code=data.get("categoryId"),

        pan=data.get("pan"),
        gstin=data.get("gstin"),
        state_code=data.get("stateCode"),
        state_name=data.get("stateName"),

        primary_contact_person=data.get("primaryContactPerson"),
        primary_contact_number=data.get("primaryContactNumber"),
        designation=data.get("designation"),
        whatsapp_number=data.get("whatsappNumber"),
        email=data.get("email"),

        bank_account_number=data.get("bankAccountNumber"),
        bank_name=data.get("bankName"),
        branch_name=data.get("branchName"),
        ifsc_code=data.get("ifscCode"),

        supplier_types=(
            request.form.getlist("supplierTypes[]") or
            request.form.getlist("supplierTypes") or
            json.loads(data.get("supplierTypes", "[]") or "[]")
        ),
        nature_of_service=(
            request.form.getlist("natureOfService[]") or
            request.form.getlist("natureOfService") or
            json.loads(data.get("natureOfService", "[]") or "[]")
        ),
        service_description=data.get("serviceDescription"),
    )

    if hasattr(g, "current_user"):
        vendor.created_by = g.current_user.get("id")
    else:
        vendor.created_by = None



    tradeFile = files.get("tradeLicenceFile")
    vendor.trade_licence_file = upload_file_to_bunny(
        file=tradeFile,
        mainFolder="ledger",
        subFolder=vendor.ledger_code,
        fileName="trade_licence"
    )

    panFile = files.get("panFile")
    vendor.pan_file = upload_file_to_bunny(
        file=panFile,
        mainFolder="ledger",
        subFolder=vendor.ledger_code,
        fileName="pan"
    )

    gstnFile = files.get("gstnFile")
    vendor.gstn_file = upload_file_to_bunny(
        file=gstnFile,
        mainFolder="ledger",
        subFolder=vendor.ledger_code,
        fileName="gstn"
    )

    bankFile = files.get("bankDetailsFile")
    vendor.bank_details_file = upload_file_to_bunny(
        file=bankFile,
        mainFolder="ledger",
        subFolder=vendor.ledger_code,
        fileName="bank_details"
    )

    db.session.add(vendor)
    db.session.flush()

    if not is_debtor:
        existing_supplier_id = data.get("supplierId")
        auto_create_or_link_supplier(vendor, int(existing_supplier_id) if existing_supplier_id else None)

    # Link projects
    project_ids = (
        request.form.getlist("projectIds[]") or
        request.form.getlist("projectIds") or
        json.loads(data.get("projectIds", "[]") or "[]")
    )
    for pid in project_ids:
        try:
            db.session.add(VendorProject(vendor_id=vendor.id, project_id=int(pid)))
        except (ValueError, TypeError):
            pass

    db.session.commit()

    data = [{
        "ledgerId": vendor.id,
        "ledgerCode": vendor.ledger_code,
        "ledgerName": vendor.ledger_name,

        "tradeLicenceUrl": vendor.trade_licence_file,


        "panUrl":
            vendor.pan_file,


        "gstnUrl":
            vendor.gstn_file,


        "bankDetailsUrl":
            vendor.bank_details_file

    }]

    return res("ledger  created successfully", data, 201)


def get_all_vendors(ledger_type=None):
    is_debtor = ledger_type == "debtor"
    opts = [
        joinedload(Vendor.vendor_category),
        joinedload(Vendor.linked_supplier),
    ]
    if is_debtor:
        opts.append(selectinload(Vendor.projects).joinedload(VendorProject.project))
    else:
        opts.append(noload(Vendor.projects))

    q = Vendor.query.options(*opts)
    if is_debtor:
        q = q.filter(Vendor.is_debtor == True)
    elif ledger_type == "creditor":
        q = q.filter(Vendor.is_debtor.isnot(True))
    vendors = paginate_query(q.order_by(Vendor.id.desc()))[0]

    data = [
        {
            "ledgerId":    v.id,
            "createdTs": created_ts(getattr(v, "created_at", None)),
            "ledgerCode":  v.ledger_code,
            "ledgerName":  v.ledger_name,
            "isDebtor":    bool(v.is_debtor),
            "gstin":       v.gstin or "",
            "categoryName": (v.vendor_category.category_name if v.vendor_category else None),
            "whatsappNumber": v.whatsapp_number,
            "supplierTypes":  v.supplier_types or [],
            "supplierCode":   v.linked_supplier.supplier_code if v.linked_supplier else None,
            "siteCodes":        ", ".join(
                lnk.project.project_code
                for lnk in v.projects
                if lnk.project and lnk.project.project_code
            ) if is_debtor else None,
            "corporateAddress": v.corporate_address,
            "status":           v.status,
        }
        for v in vendors
    ]

    return res("ledger list fetched successfully", data, 200)


def get_vendor_by_id(ledgerId):
    vendor = (
        Vendor.query
        .options(
            joinedload(Vendor.vendor_category),
            joinedload(Vendor.linked_supplier),
            joinedload(Vendor.projects).joinedload(VendorProject.project),
        )
        .get(ledgerId)
    )

    if not vendor:
        return res("ledger  not found", [], 404)

    data = [{
        "ledgerId": vendor.id,
        "ledgerCode": vendor.ledger_code,
        "ledgerName": vendor.ledger_name,
        "isDebtor": bool(vendor.is_debtor),
        "registeredAddress": vendor.registered_address,
        "corporateAddress": vendor.corporate_address,

        "categoryName": (
            vendor.vendor_category.category_name
            if vendor.vendor_category else None
        ),
        "categoryId": vendor.category_code,
        "pan": vendor.pan,
        "gstin": vendor.gstin,
        "stateCode": vendor.state_code,
        "stateName": vendor.state_name,

        "primaryContactPerson": vendor.primary_contact_person,
        "primaryContactNumber": vendor.primary_contact_number,
        "designation": vendor.designation,
        "whatsappNumber": vendor.whatsapp_number,

        "bankAccountNumber": vendor.bank_account_number,
        "bankName": vendor.bank_name,
        "branchName": vendor.branch_name,
        "ifscCode": vendor.ifsc_code,

        "tradeLicenceFile": vendor.trade_licence_file,
        "panFile": vendor.pan_file,
        "gstnFile": vendor.gstn_file,
        "bankDetailsFile": vendor.bank_details_file,

        "email": vendor.email,
        "supplierId": vendor.supplier_id,
        "supplierTypes": vendor.supplier_types or [],
        "natureOfService": vendor.nature_of_service or [],
        "serviceDescription": vendor.service_description,

        "status": vendor.status,
        "projects": [
            {"id": lnk.project.id, "projectCode": lnk.project.project_code, "projectName": lnk.project.project_name}
            for lnk in vendor.projects
        ],
        **_audit(vendor),
    }]

    return res("ledger  fetched successfully", data, 200)

# UPDATE VENDOR


def update_vendor(vendorId, request):
    """
    Update vendor with file update support
    """

    data = request.form
    files = request.files

    vendor = Vendor.query.get(vendorId)

    if not vendor:
        return res("ledger  not found", [], 404)

    vendor.ledger_name = data.get("ledgerName", vendor.ledger_name)
    vendor.registered_address = data.get("registeredAddress", vendor.registered_address)
    vendor.corporate_address = data.get("corporateAddress", vendor.corporate_address)
    vendor.category_code = data.get("categoryId", vendor.category_code)

    vendor.pan = data.get("pan", vendor.pan)
    vendor.gstin = data.get("gstin", vendor.gstin)
    vendor.state_code = data.get("stateCode", vendor.state_code)
    vendor.state_name = data.get("stateName", vendor.state_name)

    vendor.primary_contact_person = data.get("primaryContactPerson", vendor.primary_contact_person)
    vendor.primary_contact_number = data.get("primaryContactNumber", vendor.primary_contact_number)
    vendor.designation = data.get("designation", vendor.designation)
    vendor.whatsapp_number = data.get("whatsappNumber", vendor.whatsapp_number)

    vendor.bank_account_number = data.get("bankAccountNumber", vendor.bank_account_number)
    vendor.bank_name = data.get("bankName", vendor.bank_name)
    vendor.branch_name = data.get("branchName", vendor.branch_name)
    vendor.ifsc_code = data.get("ifscCode", vendor.ifsc_code)

    vendor.email = data.get("email", vendor.email)

    supplier_types_list = (
        request.form.getlist("supplierTypes[]") or
        request.form.getlist("supplierTypes")
    )
    if supplier_types_list:
        vendor.supplier_types = supplier_types_list
    elif "supplierTypes" in data:
        vendor.supplier_types = json.loads(data.get("supplierTypes") or "[]")
    nature_of_service_list = (
        request.form.getlist("natureOfService[]") or
        request.form.getlist("natureOfService")
    )
    if nature_of_service_list:
        vendor.nature_of_service = nature_of_service_list
    elif "natureOfService" in data:
        vendor.nature_of_service = json.loads(data.get("natureOfService") or "[]")
    vendor.service_description = data.get("serviceDescription", vendor.service_description)

    # --------------------------------------
    # File Update
    # --------------------------------------

    tradeFile = files.get("tradeLicenceFile")
    if tradeFile:
        vendor.trade_licence_file = upload_file_to_bunny(
        file=tradeFile,
        mainFolder="ledger",
        subFolder=vendor.ledger_code,
        fileName="trade_licence"
    )

    panFile = files.get("panFile")
    if panFile:
        vendor.pan_file = upload_file_to_bunny(
        file=panFile,
        mainFolder="ledger",
        subFolder=vendor.ledger_code,
        fileName="pan"
    )

    gstnFile = files.get("gstnFile")
    if gstnFile:
        vendor.gstn_file = upload_file_to_bunny(
        file=gstnFile,
        mainFolder="ledger",
        subFolder=vendor.ledger_code,
        fileName="gstn"
    )

    bankFile = files.get("bankDetailsFile")
    if bankFile:
        vendor.bank_details_file = upload_file_to_bunny(
        file=bankFile,
        mainFolder="ledger",
        subFolder=vendor.ledger_code,
        fileName="bank_details"
    )

    if not vendor.is_debtor:
        sync_vendor_to_suppliers(vendor)
        auto_create_or_link_supplier(vendor)

    # Update project links if provided
    if "projectIds[]" in data or "projectIds" in data:
        project_ids = (
            request.form.getlist("projectIds[]") or
            request.form.getlist("projectIds") or
            json.loads(data.get("projectIds", "[]") or "[]")
        )
        VendorProject.query.filter_by(vendor_id=vendor.id).delete()
        for pid in project_ids:
            try:
                db.session.add(VendorProject(vendor_id=vendor.id, project_id=int(pid)))
            except (ValueError, TypeError):
                pass

    db.session.commit()

    return res(
        "ledger updated successfully",
        [{
            "ledgerId": vendor.id,
            "ledgerCode": vendor.ledger_code,
            "ledgerName": vendor.ledger_name,
            "tradeLicenceFile": vendor.trade_licence_file,
            "panFile": vendor.pan_file,
            "gstnFile": vendor.gstn_file,
            "bankDetailsFile": vendor.bank_details_file

        }],
        200
    )

# ==========================================
# DELETE VENDOR
# ==========================================




def delete_vendor(vendorId):
    vendor = Vendor.query.get(vendorId)

    if not vendor:
        return res("Vendor not found", [], 404)

    db.session.delete(vendor)
    db.session.commit()

    return res("Vendor deleted successfully", [], 200)


def create_item(data):

    # Normal Create Item Flow


    _item_code = generate_item_code()
    _cc        = CCCode.query.get(data.get("ccCodeId"))

    item = Item(
        item_code=_item_code,
        category_code=data.get("itemCategoryId"),
        cc_code_id=data.get("ccCodeId"),
        item_name=data.get("itemName"),
        item_description=data.get("itemDescription"),
        unit_id=data.get("unit"),
        hsn_sac=data.get("hsnSac"),
        gst_percentage=data.get("gstPercentage"),
        item_display_code=f"{_cc.cc_code}{_item_code}" if _cc else _item_code,
    )

    if hasattr(g, "current_user"):
        item.created_by = g.current_user.get("id")
    else:
        item.created_by = None

    try:
        db.session.add(item)
        db.session.commit()
        db.session.refresh(item)
        return res(
            "Item created successfully",
            [{
                "itemId": item.id,
                "itemCode": item.item_code,
                "itemName": item.item_name,
                "ccCodeId": item.cc_code_id,
                "itemDisplayCode": (
                    f"{item.cc_code.cc_code}{item.item_code}"
                    if item.cc_code else None
                )
            }],
            201
        )

    except Exception:
        db.session.rollback()
        return res("Failed to create item", [], 500)


def get_all_items():
    # same for every logged-in user → cached (app/utils/cache_registry.py)
    data = cached_list("master:item", {}, _load_item_rows)
    return res("Item list fetched successfully", data, 200)


def _load_item_rows():
    items = Item.query.order_by(Item.id.desc()).all()

    data = []

    for item in items:
        data.append({
            "itemId": item.id,
            "createdTs": created_ts(getattr(item, "created_at", None)),
            "itemCode": item.item_code,
            "itemName": item.item_name,
            "itemDescription": item.item_description,
            "itemCategoryId": item.category_code,
            "ccName": (
                item.cc_code.cc_name
                if item.cc_code else None
            ),


            "status": item.status,
            "hsnSac": item.hsn_sac,
            "gstPercentage": item.gst_percentage,
            "itemCategoryName": item.category.category_name,
            "itemDisplayCode": f"{item.cc_code.cc_code}{item.item_code}" if item.cc_code else None
        })

    return data


def get_item_by_id(itemId):
    item = Item.query.get(itemId)

    if not item:
        return res("Item not found", [], 404)

    data = [{
        "itemId": item.id,
        "itemCode": item.item_code,
        "itemName": item.item_name,
        "itemDescription": item.item_description,
        "unit": item.unit_id,
        "ccName": (
            item.cc_code.cc_name
            if item.cc_code else None
        ),
        "itemCategoryId": item.category_code,
        "ccCodeId": item.cc_code_id,
        "hsnSac": item.hsn_sac,
        "gstPercentage": item.gst_percentage,
        "itemCategoryName": item.category.category_name,
        "itemDisplayCode": f"{item.cc_code.cc_code}{item.item_code}" if item.cc_code else None,
        **_audit(item),
    }]

    return res("Item fetched successfully", data, 200)


def update_item(itemId, data):


    item = Item.query.get(itemId)

    if not item:
        return res("Item not found", [], 404)

    item.category_code = data.get("itemCategoryId", item.category_code)
    item.cc_code_id = data.get("ccCodeId", item.cc_code_id)
    item.item_name = data.get("itemName", item.item_name)
    item.item_description = data.get("itemDescription", item.item_description)
    item.unit_id = data.get("unit", item.unit_id)
    item.hsn_sac = data.get("hsnSac", item.hsn_sac)
    item.gst_percentage = data.get("gstPercentage", item.gst_percentage)

    _cc = CCCode.query.get(item.cc_code_id)
    item.item_display_code = f"{_cc.cc_code}{item.item_code}" if _cc else item.item_code

    db.session.commit()

    return res(
        "Item updated successfully",
        [{
            "itemId": item.id,
            "itemCode": item.item_code,
            "itemName": item.item_name,
            "itemDisplayCode": f"{item.cc_code.cc_code}{item.item_code}" if item.cc_code else None
        }],
        200
    )


def delete_item(itemId):
    item = Item.query.get(itemId)

    if not item:
        return res("Item not found", [], 404)

    db.session.delete(item)
    db.session.commit()

    return res("Item deleted successfully", [], 200)


def _check_sub_group(sub_group_id, group_id):
    """Return (sub_group, error_message). Sub group is optional."""
    if not sub_group_id:
        return None, None
    sub = SubGroupMaster.query.get(sub_group_id)
    if not sub:
        return None, "Sub Group not found"
    if group_id and int(sub.group_id) != int(group_id):
        return None, "Sub Group does not belong to the selected Group"
    return sub, None


def _sub_group_fields(cc):
    # id, name, code, full path and each level of the chosen sub group
    return sub_group_path_fields(cc.sub_group)


PL_HEAD = "Profit & Loss"


def _pl_fields(cc):
    """Profit & Loss link of a CC code (all keys present, None when not linked)."""
    sub = {k.replace("ccSubGroup", "plSubGroup"): v for k, v in sub_group_path_fields(cc.pl_sub_group).items()}
    return {
        "plLinked": bool(cc.pl_linked),
        "plGroupId": cc.pl_group_id,
        "plGroupName": cc.pl_group.group_name if cc.pl_group else None,
        **sub,
    }


def _resolve_pl_link(data, current=None):
    """
    Read plLinked / plGroupId / plSubGroupId from the request.
    Returns ((linked, pl_group_id, pl_sub_group_id), error).
    On update, missing keys keep the current values.
    """
    if current is not None and not any(k in data for k in ("plLinked", "plGroupId", "plSubGroupId")):
        return (bool(current.pl_linked), current.pl_group_id, current.pl_sub_group_id), None

    linked = bool(data.get("plLinked"))
    if not linked:
        return (False, None, None), None

    pl_group_id = data.get("plGroupId")
    if not pl_group_id:
        return None, "Select the Profit & Loss group"
    pl_group = GroupMaster.query.get(pl_group_id)
    if not pl_group:
        return None, "Profit & Loss group not found"
    if pl_group.head_under != PL_HEAD:
        return None, f"'{pl_group.group_name}' is not a Profit & Loss group"

    sub, err = _check_sub_group(data.get("plSubGroupId"), pl_group.id)
    if err:
        return None, "Profit & Loss sub group does not belong to the selected Profit & Loss group" if "belong" in err else err
    return (True, pl_group.id, sub.id if sub else None), None


def _main_group_error(group):
    """Every CC code sits in a Balance Sheet group."""
    if group is None:
        return "Group not found"
    if group.head_under == PL_HEAD:
        return f"'{group.group_name}' is a Profit & Loss group. Choose a Balance Sheet group; link Profit & Loss separately."
    return None


def _cc_row(cc):
    """Shared response dict for a CC code record."""
    return {
        "ccId": cc.id,
        "createdTs": created_ts(getattr(cc, "created_at", None)),
        "ccCode": cc.cc_code,
        "ccName": cc.cc_name,
        "ccGroupId": cc.group_id,
        "ccGroupName": cc.group.group_name if cc.group else None,
        "ccCategoryId": cc.category_code,
        "ccCategoryName": cc.category.category_name if cc.category else None,
        "headUnder": cc.group.head_under if cc.group else None,
        "isNonLedger": cc.is_non_ledger,
        "isSystem": bool(cc.is_system),
        "gstAccountType": cc.gst_account_type,
        "adjustWith": cc.adjust_with,                       # its own setting
        "journalAdjust": journal_adjust.effective(cc),      # what applies, also from its group
        **_sub_group_fields(cc),
        **_pl_fields(cc),
        "isCost": is_cost(cc),                              # an expense account of the P&L
        **_audit(cc),
    }


def create_cc_code(data, createdBy=None):
    existing = CCCode.query.filter_by(
        cc_code=data.get("ccCode")
    ).first()

    if existing:
        return res("CC Code already exists", [], 400)

    sub, err = _check_sub_group(data.get("subGroupId"), data.get("groupId"))
    if err:
        return res(err, [], 400)

    group = GroupMaster.query.get(data.get("groupId"))
    err = _main_group_error(group)
    if err:
        return res(err, [], 400)
    head_under = group.head_under
    is_non_ledger = None
    if head_under == "Balance Sheet":
        raw = data.get("isNonLedger")
        is_non_ledger = bool(raw) if raw is not None else False

    pl, err = _resolve_pl_link(data)
    if err:
        return res(err, [], 400)

    ccCode = CCCode(
        cc_code=data.get("ccCode"),
        cc_name=data.get("ccName"),
        group_id=data.get("groupId"),
        category_code=data.get("categoryId"),
        sub_group_id=sub.id if sub else None,
        # head_under=head_under,
        is_non_ledger=is_non_ledger,
        gst_account_type=data.get("gstAccountType") or None,
        adjust_with=journal_adjust.clean(data.get("adjustWith")),
        pl_linked=pl[0],
        pl_group_id=pl[1],
        pl_sub_group_id=pl[2],
        created_by=createdBy
    )
    try:
        db.session.add(ccCode)
        db.session.commit()
        return res("CC Code created successfully", [_cc_row(ccCode)], 201)
    except Exception as e:
        db.session.rollback()
        from app.error_handlers import error_message
        return res(error_message(e), [], 500)

def get_all_cc_codes(data):
    # same for every logged-in user → cached, except free-text search
    # (one-off keys while typing would only fill the cache)
    if (data.get("search") or "").strip():
        rows = _load_cc_code_rows(data)
    else:
        rows = cached_list("master:cc_code", data, lambda: _load_cc_code_rows(data))
    return res(
        "CC Code list fetched successfully",
        rows,
        200
    )


def _load_cc_code_rows(data):

    categoryCode = data.get("categoryId")
    search = data.get("search", "").strip()
    key = data.get("key")
    groupId = data.get("groupId")
    subGroupId = data.get("subGroupId")

    query = CCCode.query

    if str(data.get("includeSystem", "")).lower() not in ("true", "1", "yes"):
        query = query.filter(CCCode.is_system.isnot(True))

    # optional group / sub group filters
    if groupId:
        query = query.filter(CCCode.group_id == groupId)
    if subGroupId:
        query = query.filter(CCCode.sub_group_id == subGroupId)

    # Profit & Loss link filters
    if data.get("plGroupId"):
        query = query.filter(CCCode.pl_group_id == data.get("plGroupId"))
    if data.get("plSubGroupId"):
        query = query.filter(CCCode.pl_sub_group_id == data.get("plSubGroupId"))
    if str(data.get("plLinked", "")).lower() in ("true", "1", "yes"):
        query = query.filter(CCCode.pl_linked.is_(True))

    # -------------------------
    # category filter (always)
    # -------------------------

    if categoryCode:
        query = query.filter(
            CCCode.category_code == categoryCode
        )

    # -------------------------
    # extra filter
    # -------------------------

    if key == "asset":

        # group or sub group (any level) named "Fixed Asset(s)"
        query = query.filter(fixed_asset_cc_condition())


    elif key == "item":
        # When a categoryId is already supplied the category scopes the result;
        # no additional group filter is needed and the old hardcoded group-name
        # list excluded valid groups (Project Overhead, Employee Overhead, etc.)
        if not categoryCode:
            query = (
                query
                .join(GroupMaster, CCCode.group_id == GroupMaster.id)
                .filter(
                    GroupMaster.group_name.in_([
                        "Direct Expenses",
                        "Indirect Expenses",
                        "Project Overhead",
                        "Employee Overhead",
                    ])
                )
            )


    # -------------------------
    # search
    # -------------------------

    if search:

        query=query.filter(

            db.or_(

                CCCode.cc_code.ilike(
                    f"%{search}%"
                ),

                CCCode.cc_name.ilike(
                    f"%{search}%"
                )

            )
        )


    ccCodes=query.order_by(
        CCCode.id.desc()
    ).all()


    read_audit_users(ccCodes)
    return [_cc_row(cc) for cc in ccCodes]

def get_cc_code_by_id(ccId):
    cc = CCCode.query.get(ccId)

    if not cc:
        return res("CC Code not found", [], 404)

    row = _cc_row(cc)
    row["ccCategoryFixedCode"] = cc.category.fixed_code if cc.category else None
    return res("CC Code fetched successfully", [row], 200)


# CCs the accounting postings look up by their code. Without one of them the
# documents that need it can no longer be approved.
SYSTEM_CC_CODES = frozenset({
    "GRNC", "STIH", "ITRC", "DCLR", "CAAV", "UWIP", "UHLD", "SAMD", "SNBQ", "SUSW", "SFWN",
    "DSCR", "DSCA", "ROFE", "ROFI", "DRMC", "OBE",
})


def _system_cc_problem(cc, what):
    if (cc.cc_code or "").upper() in SYSTEM_CC_CODES:
        return (f"CC code {cc.cc_code} is used by the system for automatic accounting entries, "
                f"so {what}. You can still change its name and group.")
    return None


def update_cc_code(ccId, data):
    cc = CCCode.query.get(ccId)

    if not cc:
        return res("CC Code not found", [], 404)

    newCcCode = data.get("ccCode", cc.cc_code)
    new_status = data.get("status") or cc.status
    if new_status not in ("Active", "Inactive"):
        return res("Status must be Active or Inactive", [], 400)
    problem = ((newCcCode != cc.cc_code and _system_cc_problem(cc, "its code can't be changed"))
               or (new_status == "Inactive" and cc.status != "Inactive"
                   and _system_cc_problem(cc, "it can't be made Inactive")))
    if problem:
        return res(problem, [], 400)

    existing = CCCode.query.filter(
        CCCode.cc_code == newCcCode,
        CCCode.id != ccId
    ).first()

    if existing:
        return res("CC Code already exists", [], 400)

    newGroupId = data.get("groupId", cc.group_id)
    newCategory = data.get("categoryId", cc.category_code)
    newSubGroupId = data["subGroupId"] if "subGroupId" in data else cc.sub_group_id

    sub, err = _check_sub_group(newSubGroupId, newGroupId)
    if err:
        return res(err, [], 400)

    group = GroupMaster.query.get(newGroupId)
    # only check a group that changes (old records may still sit in a P&L group)
    if group is None or int(newGroupId) != int(cc.group_id):
        err = _main_group_error(group)
        if err:
            return res(err, [], 400)
    old_head_under = cc.group.head_under if cc.group else None
    new_head_under = group.head_under if group else old_head_under
    new_is_non_ledger = cc.is_non_ledger
    if new_head_under == "Balance Sheet":
        if "isNonLedger" in data:
            raw = data.get("isNonLedger")
            new_is_non_ledger = bool(raw) if raw is not None else False
        elif new_head_under != old_head_under:
            new_is_non_ledger = False
    else:
        new_is_non_ledger = None

    pl, err = _resolve_pl_link(data, current=cc)
    if err:
        return res(err, [], 400)

    # Guard: warn about group/subgroup/pl_linked changes when postings exist
    new_pl_linked, new_pl_group_id, new_pl_sub_group_id = pl
    group_changing = int(newGroupId) != int(cc.group_id)
    sub_group_changing = (sub.id if sub else None) != cc.sub_group_id
    pl_linked_changing = new_pl_linked != bool(cc.pl_linked)
    pl_group_changing = new_pl_group_id != cc.pl_group_id
    pl_sub_group_changing = new_pl_sub_group_id != cc.pl_sub_group_id

    structural_change = group_changing or sub_group_changing or pl_linked_changing or pl_group_changing or pl_sub_group_changing
    confirmed = data.get("confirmStructuralChange", False)

    if structural_change and not confirmed:
        from app.modules.finance.accounting.deletion_guard import cc_posting_count
        count = cc_posting_count(cc.id)
        if count > 0:
            changed_parts = []
            if group_changing:
                changed_parts.append("group")
            if sub_group_changing:
                changed_parts.append("sub-group")
            if pl_linked_changing or pl_group_changing or pl_sub_group_changing:
                changed_parts.append("P&L linking")
            return res(
                f"This CC code has {count} accounting entries. "
                f"Changing {', '.join(changed_parts)} will retroactively "
                "affect all historical reports (P&L, Balance Sheet, Trial Balance). "
                "Are you sure?",
                [{"requiresConfirmation": True, "affectedPostings": count}],
                409,
            )

    cc.cc_name = data.get("ccName", cc.cc_name)
    cc.group_id = newGroupId
    cc.category_code = newCategory
    cc.sub_group_id = sub.id if sub else None
    cc.cc_code = newCcCode
    cc.status = new_status
    # cc.head_under = new_head_under
    cc.is_non_ledger = new_is_non_ledger
    if "gstAccountType" in data:
        cc.gst_account_type = data.get("gstAccountType") or None
    if "adjustWith" in data:
        cc.adjust_with = journal_adjust.clean(data.get("adjustWith"))
    cc.pl_linked, cc.pl_group_id, cc.pl_sub_group_id = pl

    try:
        db.session.commit()
        return res("CC Code updated successfully", [_cc_row(cc)], 200)
    except Exception as e:
        db.session.rollback()
        from app.error_handlers import error_message
        return res(error_message(e), [], 500)

def delete_cc_code(ccId):
    cc = CCCode.query.get(ccId)

    if not cc:
        return res("CC Code not found", [], 404)
    problem = _system_cc_problem(cc, "it can't be deleted")
    if problem:
        return res(problem, [], 409)

    from app.modules.finance.accounting.deletion_guard import cc_has_postings
    if cc_has_postings(cc.id):
        return res(
            "This CC code has accounting postings and cannot be deleted. "
            "Deactivate it instead (set status to Inactive).",
            [],
            409,
        )

    try:
        db.session.delete(cc)
        db.session.commit()
    except Exception:
        db.session.rollback()
        return res(
            "This CC code is still used by other records (items, assets, bills or entries), so the database did not delete it.",
            [],
            409,
        )

    return res("CC Code deleted successfully", [], 200)

def create_group(data):
    existing = GroupMaster.query.filter_by(
        group_name=data.get("groupName")
    ).first()

    if existing:
        return res("Group already exists", [], 400)
    if hasattr(g, "current_user"):
        createdBy = g.current_user.get("id")
    else:
        createdBy = None
    head_under = data.get("headUnder")
    pl_section = data.get("plSection") if head_under == "Profit & Loss" else None
    group = GroupMaster(
        group_name=data.get("groupName"),
        head_under=head_under,
        pl_section=pl_section,
        adjust_with=journal_adjust.clean(data.get("adjustWith")),
        created_by=createdBy
    )

    db.session.add(group)
    db.session.commit()

    return res(
        "Group created successfully",
        [{
            "groupId": group.id,
            "groupName": group.group_name,
            "headUnder": group.head_under,
            "plSection": group.pl_section,
            "budgetSection": group.budget_section,
            "adjustWith": group.adjust_with,
        }],
        200
    )



# CREATE CATEGORY


def create_category(data):

    existing = CategoryMaster.query.filter_by(
        category_name=data.get("categoryName")
    ).first()

    if existing:
        return res("Category already exists", [], 400)

    if hasattr(g, "current_user"):
        createdBy = g.current_user.get("id")
    else:
        createdBy = None

    category = CategoryMaster(
        fixed_code=data.get("categoryCode"),
        category_name=data.get("categoryName"),
        created_by=createdBy
    )

    try:
        db.session.add(category)
        db.session.commit()

        return res(
            "Category created successfully",
            [{
                "categoryId": category.id,
                "categoryCode": category.fixed_code,
                "categoryName": category.category_name
            }],
            201
        )

    except Exception:
        db.session.rollback()
        return res(
            "Failed to create category",
            [],
            500
        )

def update_group(groupId, data):
    group = GroupMaster.query.get(groupId)

    if not group:
        return res("Group not found", [], 404)

    new_head_under = data.get("headUnder", group.head_under)
    confirmed = data.get("confirmStructuralChange", False)
    if group.budget_section and new_head_under != "Profit & Loss":
        from app.modules.master.budget_sections import section_label
        return res(f"This Group feeds the Budget section '{section_label(group.budget_section)}' "
                   "and must stay under Profit & Loss", [], 400)

    if new_head_under != group.head_under and not confirmed:
        from app.modules.finance.accounting.deletion_guard import group_posting_count
        count = group_posting_count(group.id)
        if count > 0:
            return res(
                f"This group has {count} accounting entries across its CC codes. "
                f"Changing head_under from '{group.head_under}' to '{new_head_under}' "
                "will move all accounts between Balance Sheet and Profit & Loss "
                "retroactively in all historical reports. Are you sure?",
                [{"requiresConfirmation": True, "affectedPostings": count}],
                409,
            )

    group.group_name = data.get("groupName", group.group_name)
    group.head_under = new_head_under
    if new_head_under == "Profit & Loss":
        if "plSection" in data:
            group.pl_section = data["plSection"] or None
        # budget_section is read-only (system-set); never taken from the request
    else:
        group.pl_section = None
    if "adjustWith" in data:
        group.adjust_with = journal_adjust.clean(data.get("adjustWith"))

    db.session.commit()

    return res(
        "Group updated successfully",
        [{
            "groupId": group.id,
            "groupName": group.group_name,
            "headUnder": group.head_under,
            "plSection": group.pl_section,
            "budgetSection": group.budget_section,
            "adjustWith": group.adjust_with,
        }],
        200
    )


def delete_group(groupId):
    """
    Delete a Group only when nothing uses it: no CC (as its group or its P&L
    group), no Sub Group, no Bank / Cash account, and not a Budget-section
    group (system-set, locked).
    """
    from app.models.category_group import SubGroupMaster
    from app.models.bankCash import BankCash
    group = GroupMaster.query.get(groupId)
    if not group:
        return res("Group not found", [], 404)
    if group.budget_section:
        from app.modules.master.budget_sections import section_label
        return res(f"This Group feeds the Budget section '{section_label(group.budget_section)}' "
                   "and cannot be deleted", [], 400)
    used = []
    ccs = CCCode.query.filter(db.or_(CCCode.group_id == group.id, CCCode.pl_group_id == group.id)) \
        .with_entities(CCCode.cc_code).limit(6).all()
    if ccs:
        names = ", ".join(c.cc_code for c in ccs[:5]) + ("…" if len(ccs) > 5 else "")
        used.append(f"CC codes ({names})")
    if SubGroupMaster.query.filter_by(group_id=group.id).first():
        used.append("Sub Groups")
    if BankCash.query.filter_by(group_id=group.id).first():
        used.append("Bank / Cash accounts")
    if used:
        return res(f"Group is used by {' and '.join(used)} — move them to another group first", [], 400)
    db.session.delete(group)
    db.session.commit()
    return res("Group deleted successfully", [], 200)


# UPDATE CATEGORY


def update_category(categoryId, data):

    category = CategoryMaster.query.get(categoryId)

    if not category:
        return res("Category not found", [], 404)

    category.fixed_code = data.get(
        "categoryCode",
        category.fixed_code
    )

    category.category_name = data.get(
        "categoryName",
        category.category_name
    )

    try:
        db.session.commit()

        return res(
            "Category updated successfully",
            [{
                "categoryId": category.id,
                "categoryCode": category.fixed_code,
                "categoryName": category.category_name
            }],
            200
        )

    except Exception:
        db.session.rollback()

        return res(
            "Failed to update category",
            [],
            500
        )



# GET ALL GROUPS


def get_all_groups():
    return res(
        "Group list fetched successfully",
        cached_list("master:group", {}, _load_group_rows),
        200
    )


def _load_group_rows():
    groups = GroupMaster.query.order_by(
        GroupMaster.sort_order.asc(), GroupMaster.id.asc()
    ).all()

    data = []

    for group in groups:
        data.append({
            "createdTs": created_ts(getattr(group, "created_at", None)),
            "groupId": group.id,
            "groupName": group.group_name,
            "headUnder": group.head_under,
            "plSection": group.pl_section,
            "budgetSection": group.budget_section,
            "adjustWith": group.adjust_with,
            "sortOrder": group.sort_order,
            "status": group.status
        })

    return data


def reorder_groups(data):
    """PATCH /group/reorder — [{groupId, sortOrder}]"""
    if not isinstance(data, list):
        return res("Expected a list of {groupId, sortOrder}", [], 400)
    for item in data:
        g = GroupMaster.query.get(item.get("groupId"))
        if g:
            g.sort_order = int(item.get("sortOrder", 0))
    db.session.commit()
    return res("Groups reordered successfully", [], 200)


def reorder_sub_groups_service(data):
    """PATCH /sub-group/reorder — [{subGroupId, sortOrder}]"""
    from app.models.category_group import SubGroupMaster
    if not isinstance(data, list):
        return res("Expected a list of {subGroupId, sortOrder}", [], 400)
    for item in data:
        s = SubGroupMaster.query.get(item.get("subGroupId"))
        if s:
            s.sort_order = int(item.get("sortOrder", 0))
    db.session.commit()
    return res("Sub groups reordered successfully", [], 200)



# GET ALL CATEGORIES


def get_all_categories(data):
    return res(
        "Category list fetched successfully",
        cached_list("master:category", {}, _load_category_rows),
        200
    )


def _load_category_rows():

    categories = CategoryMaster.query.order_by(
        CategoryMaster.id.desc()
    ).all()

    data = []

    for category in categories:
        data.append({
            "createdTs": created_ts(getattr(category, "created_at", None)),
            "categoryId": category.id,
            "categoryCode": category.fixed_code,
            "categoryName": category.category_name,
            "status": category.status
        })

    return data

# same code for Asset:
# Item -> Asset
# item -> asset
# item_code -> asset_code
# item_name -> asset_name
# item_description -> asset_description
# itemDisplayCode -> assetDisplayCode

def _asset_tracking(data, asset=None):
    """trackingMode / unitPrefix / serialRequired from a form (Asset Management)."""
    mode = data.get("trackingMode")
    mode = (mode or (asset.tracking_mode if asset else None) or "BATCH").upper()
    if mode not in ("BATCH", "INDIVIDUAL"):
        raise ValueError("trackingMode must be BATCH or INDIVIDUAL")
    prefix = data.get("unitPrefix", asset.unit_prefix if asset else None)
    prefix = (prefix or "").strip().upper() or None
    if prefix and (len(prefix) > 10 or not prefix.replace("-", "").isalnum()):
        raise ValueError("Tag prefix: up to 10 letters / digits")
    serial = data.get("serialRequired", asset.serial_required if asset else False)
    return mode, prefix, bool(serial)


def _asset_tracking_fields(asset):
    from app.modules.asset_management.registration import has_receipts
    return {
        "trackingMode": asset.tracking_mode or "BATCH",
        "unitPrefix": asset.unit_prefix,
        "serialRequired": bool(asset.serial_required),
        "hasReceipts": has_receipts(asset.asset_code),
    }


def create_asset(data):
    try:
        tracking_mode, unit_prefix, serial_required = _asset_tracking(data)
    except ValueError as e:
        return res(str(e), [], 400)

    asset = Asset(
        asset_code=generate_asset_code(),
        category_code=data.get("itemCategoryId"),
        cc_code_id=data.get("ccCodeId"),
        asset_name=data.get("assetName"),
        asset_description=data.get("assetDescription"),
        unit_id=data.get("unit"),
        hsn_sac=data.get("hsnSac"),
        gst_percentage=data.get("gstPercentage"),
        tracking_mode=tracking_mode,
        unit_prefix=unit_prefix,
        serial_required=serial_required,
    )

    if hasattr(g, "current_user"):
        asset.created_by = g.current_user.get("id")
    else:
        asset.created_by = None

    try:
        db.session.add(asset)
        db.session.commit()

        return res(
            "Asset created successfully",
            [{
                "assetId": asset.id,
                "assetCode": asset.asset_code,
                "assetName": asset.asset_name,
                "ccCodeId": asset.cc_code_id,
                "assetDisplayCode": (
                    f"{asset.cc_code.cc_code}{asset.asset_code}"
                    if asset.cc_code else None
                )
            }],
            201
        )

    except Exception:
        db.session.rollback()
        return res("Failed to create asset", [], 500)


def get_all_assets():
    assets = paginate_query(Asset.query.order_by(Asset.id.desc()))[0]

    data = []

    for asset in assets:
        data.append({
            "assetId": asset.id,
            "createdTs": created_ts(getattr(asset, "created_at", None)),
            "assetCode": asset.asset_code,
            "assetName": asset.asset_name,
            "assetDescription": asset.asset_description,
            "itemCategoryId": asset.category_code,
            "ccName": (
                asset.cc_code.cc_name
                if asset.cc_code else None
            ),
            "status": asset.status,
            "hsnSac": asset.hsn_sac,
            "gstPercentage": asset.gst_percentage,
            "assetCategoryName": asset.category.category_name,
            "assetDisplayCode": (
                f"{asset.cc_code.cc_code}{asset.asset_code}"
                if asset.cc_code else None
            ),
            "trackingMode": asset.tracking_mode or "BATCH",
            "unitPrefix": asset.unit_prefix,
            "serialRequired": bool(asset.serial_required),
        })

    return res("Asset list fetched successfully", data, 200)


def get_asset_by_id(assetId):
    asset = Asset.query.get(assetId)

    if not asset:
        return res("Asset not found", [], 404)

    data = [{
        "assetId": asset.id,
        "assetCode": asset.asset_code,
        "assetName": asset.asset_name,
        "assetDescription": asset.asset_description,
        "unit": asset.unit_id,
        "ccName": (
            asset.cc_code.cc_name
            if asset.cc_code else None
        ),
        "itemCategoryId": asset.category_code,
        "ccCodeId": asset.cc_code_id,
        "hsnSac": asset.hsn_sac,
        "gstPercentage": asset.gst_percentage,
        "assetCategoryName": asset.category.category_name,
        "assetDisplayCode": (
            f"{asset.cc_code.cc_code}{asset.asset_code}"
            if asset.cc_code else None
        ),
        **_asset_tracking_fields(asset),
        **_audit(asset),
    }]

    return res("Asset fetched successfully", data, 200)


def update_asset(assetId, data):


    asset = Asset.query.get(assetId)

    if not asset:
        return res("Asset not found", [], 404)

    try:
        tracking_mode, unit_prefix, serial_required = _asset_tracking(data, asset)
    except ValueError as e:
        return res(str(e), [], 400)

    # Once assets of this code are registered, what classifies them is locked
    # (changing it would re-classify history) — name / description stay editable.
    from app.modules.asset_management.registration import has_receipts
    if has_receipts(asset.asset_code):
        def _changed(key, current):
            return key in data and data.get(key) not in (None, "") and str(data.get(key)) != str(current)
        locked = [label for key, current, label in (
            ("itemCategoryId", asset.category_code, "category"),
            ("ccCodeId", asset.cc_code_id, "CC code"),
        ) if _changed(key, current)]
        if tracking_mode != (asset.tracking_mode or "BATCH"):
            locked.append("tracking mode")
        if unit_prefix != asset.unit_prefix:
            locked.append("tag prefix")
        if locked:
            return res("Assets of this code are already registered, so its "
                       + ", ".join(locked) + " cannot be changed", [], 400)

    asset.tracking_mode = tracking_mode
    asset.unit_prefix = unit_prefix
    asset.serial_required = serial_required
    asset.category_code = data.get("itemCategoryId", asset.category_code)
    asset.cc_code_id = data.get("ccCodeId", asset.cc_code_id)
    asset.asset_name = data.get("assetName", asset.asset_name)
    asset.asset_description = data.get("assetDescription", asset.asset_description)
    asset.unit_id = data.get("unit", asset.unit_id)
    asset.hsn_sac = data.get("hsnSac", asset.hsn_sac)
    asset.gst_percentage = data.get("gstPercentage", asset.gst_percentage)

    db.session.commit()

    return res(
        "Asset updated successfully",
        [{
            "assetId": asset.id,
            "assetCode": asset.asset_code,
            "assetName": asset.asset_name,
            "assetDisplayCode": (
                f"{asset.cc_code.cc_code}{asset.asset_code}"
                if asset.cc_code else None
            )
        }],
        200
    )


def delete_asset(assetId):
    asset = Asset.query.get(assetId)

    if not asset:
        return res("Asset not found", [], 404)

    from app.modules.asset_management.registration import has_receipts
    if has_receipts(asset.asset_code):
        return res("Assets of this code are registered in Asset Management — it cannot be deleted", [], 400)

    db.session.delete(asset)
    db.session.commit()

    return res("Asset deleted successfully", [], 200)

# service.py

def create_unit(data):
    unitType = data.get("unitType")

    unit = Unit(
        unit_name=data.get("unitName"),
        short_name=data.get("shortName"),
        unit_type=unitType,

        # only for Child unit
        parent_unit_id=(
            data.get("parentUnitId")
            if unitType == "Child" else None
        ),


        parent_unit_multiply_factor=(
            data.get("parentUnitMultiplyFactor")
            if unitType == "Child" else None
        ),

        # category fixed_code
        category_code=data.get("categoryId")
    )
    if unitType == "Child":
        if not data.get("parentUnitId"):
            return res(
                "Parent Unit required for Child type",
                [],
                400
            )
    if hasattr(g, "current_user"):
        unit.created_by = g.current_user.get("id")
    else:
        unit.created_by = None

    db.session.add(unit)
    db.session.commit()

    return res(
        "Unit created successfully",
        [{
            "unitId": unit.id,
            "unitName": unit.unit_name,
            "shortName": unit.short_name,
            "unitType": unit.unit_type,
            "categoryId": unit.category_code,
            "categoryName": unit.category.category_name
        }],
        201
    )


def get_all_units(filters=None):
    return res(
        "Unit list fetched successfully",
        cached_list("master:unit", filters, lambda: _load_unit_rows(filters)),
        200
    )


def _load_unit_rows(filters=None):

    query = Unit.query

    if filters:

        # ==================================
        # FILTER BY UNIT TYPE
        # ==================================

        if filters.get("unitType"):

            query = query.filter(
                Unit.unit_type == filters.get("unitType")
            )

        # ==================================
        # FILTER BY CATEGORY
        # ==================================

        if filters.get("categoryId"):

            query = query.filter(
                Unit.category_code == filters.get("categoryId")
            )

    # ==================================
    # FINAL QUERY
    # ==================================

    units = query.order_by(
        Unit.id.desc()
    ).all()

    data = [{
        "unitId": unit.id,
        "createdTs": created_ts(getattr(unit, "created_at", None)),
        "unitName": unit.unit_name,
        "shortName": unit.short_name,
        "unitType": unit.unit_type,

        "parentUnitId": unit.parent_unit_id,

        "parentUnitName": (
            unit.parent_unit.unit_name
            if unit.parent_unit else None
        ),

        "parentUnitMultiplyFactor":
            unit.parent_unit_multiply_factor,

        "categoryId": unit.category_code,

        "categoryName":
            unit.category.category_name,

        "status": unit.status

    } for unit in units]

    return data


def get_unit_by_id(unitId):
    unit = Unit.query.get(unitId)

    if not unit:
        return res("Unit not found", [], 404)

    return res(
        "Unit fetched successfully",
        [{
            "unitId": unit.id,
            "unitName": unit.unit_name,
            "shortName": unit.short_name,
            "unitType": unit.unit_type,

            "parentUnitId": unit.parent_unit_id,
            "parentUnitName": (
                unit.parent_unit.unit_name
                if unit.parent_unit else None
            ),

            "parentUnitMultiplyFactor": unit.parent_unit_multiply_factor,

            "categoryId": unit.category_code,
            "categoryName": unit.category.category_name,

            "status": unit.status,
            **_audit(unit),
        }],
        200
    )


def update_unit(unitId, data):
    unit = Unit.query.get(unitId)

    if not unit:
        return res("Unit not found", [], 404)

    unitType = data.get("unitType", unit.unit_type)

    unit.unit_name = data.get(
        "unitName",
        unit.unit_name
    )

    unit.short_name = data.get(
        "shortName",
        unit.short_name
    )

    unit.unit_type = unitType

    # only for Child
    unit.parent_unit_id = (
        data.get("parentUnitId")
        if unitType == "Child"
        else None
    )

    unit.parent_unit_multiply_factor = (
        data.get("parentUnitMultiplyFactor")
        if unitType == "Child"
        else None
    )

    unit.category_code = data.get(
        "categoryId",
        unit.category_code
    )

    db.session.commit()

    return res(
        "Unit updated successfully",
        [{
            "unitId": unit.id,
            "unitName": unit.unit_name,
            "categoryId": unit.category_code,
            "categoryName": unit.category.category_name
        }],
        200
    )


def delete_unit(unitId):
    unit = Unit.query.get(unitId)

    if not unit:
        return res("Unit not found", [], 404)

    db.session.delete(unit)
    db.session.commit()

    return res(
        "Unit deleted successfully",
        [],
        200
    )

# _____________________________

#       TERM_CONDITION

# ______________________________

from flask import request
from app.models.term import Term, TermGroup, TermPoint, VALID_MODULES, MODULE_SUBMODULE_MAP, VALID_TERM_TYPES, VALID_POINT_STYLES


def _validate_term_fields(data):
    module = data.get("module")
    sub_module = data.get("subModule")
    term_type = data.get("termType")

    if module not in VALID_MODULES:
        return res(
            f"Invalid module '{module}'. Allowed: {', '.join(VALID_MODULES)}",
            [], 400
        )

    allowed_sub = MODULE_SUBMODULE_MAP.get(module, [])
    if sub_module not in allowed_sub:
        return res(
            f"Invalid subModule '{sub_module}' for module '{module}'. Allowed: {', '.join(allowed_sub)}",
            [], 400
        )

    if term_type not in VALID_TERM_TYPES:
        return res(
            f"Invalid termType '{term_type}'. Allowed: {', '.join(VALID_TERM_TYPES)}",
            [], 400
        )

    for i, group in enumerate(data.get("termGroups", [])):
        ps = group.get("pointStyle")
        if ps not in VALID_POINT_STYLES:
            return res(
                f"Invalid pointStyle '{ps}' in termGroups[{i}]. Allowed: {', '.join(VALID_POINT_STYLES)}",
                [], 400
            )

    return None


def _serialize_term(term):
    return {
        "termId": term.term_id,
        "createdTs": created_ts(getattr(term, "created_at", None)),
        "module": term.module,
        "subModule": term.sub_module,
        "termType": term.term_type,
        **_audit(term),
        "termGroups": [
            {
                "groupId": g.group_id,
                "sortOrder": g.sort_order,
                "title": g.title,
                "description": g.description,
                "pointStyle": g.point_style,
                "points": [
                    {
                        "pointId": p.point_id,
                        "sortOrder": p.sort_order,
                        "text": p.text
                    }
                    for p in g.points
                ]
            }
            for g in term.term_groups
        ]
    }


def create_term(data):
    err = _validate_term_fields(data)
    if err:
        return err

    term = Term(
        module=data.get("module"),
        sub_module=data.get("subModule"),
        term_type=data.get("termType"),
    )
    db.session.add(term)
    db.session.flush()

    for g_data in data.get("termGroups", []):
        group = TermGroup(
            term_id=term.term_id,
            sort_order=g_data.get("sortOrder", 0),
            title=g_data.get("title"),
            description=g_data.get("description"),
            point_style=g_data.get("pointStyle"),
        )
        db.session.add(group)
        db.session.flush()

        for p_data in g_data.get("points", []):
            db.session.add(TermPoint(
                group_id=group.group_id,
                sort_order=p_data.get("sortOrder", 0),
                text=p_data.get("text"),
            ))

    db.session.commit()

    return res("Term created successfully", [{"termId": term.term_id}], 201)


def term_edit(termId, data):
    term = Term.query.get(termId)
    if not term:
        return res("Term not found", [], 404)

    err = _validate_term_fields(data)
    if err:
        return err

    term.module = data.get("module")
    term.sub_module = data.get("subModule")
    term.term_type = data.get("termType")

    for g in list(term.term_groups):
        db.session.delete(g)
    db.session.flush()

    for g_data in data.get("termGroups", []):
        group = TermGroup(
            term_id=term.term_id,
            sort_order=g_data.get("sortOrder", 0),
            title=g_data.get("title"),
            description=g_data.get("description"),
            point_style=g_data.get("pointStyle"),
        )
        db.session.add(group)
        db.session.flush()

        for p_data in g_data.get("points", []):
            db.session.add(TermPoint(
                group_id=group.group_id,
                sort_order=p_data.get("sortOrder", 0),
                text=p_data.get("text"),
            ))

    db.session.commit()

    return res("Term updated successfully", [], 200)


def get_all_terms():
    module = request.args.get("module")
    sub_module = request.args.get("subModule")
    rows = cached_list("master:term", {"module": module, "subModule": sub_module},
                       lambda: _load_term_rows(module, sub_module))
    return res("All terms fetched successfully", rows, 200)


def _load_term_rows(module, sub_module):
    query = Term.query
    if module:
        query = query.filter(Term.module == module)
    if sub_module:
        query = query.filter(Term.sub_module == sub_module)
    terms = query.order_by(Term.term_id.desc()).all()
    return [_serialize_term(t) for t in terms]


def get_term_by_id(termId):
    term = Term.query.get(termId)
    if not term:
        return res("Term not found", [], 404)
    return res("Term fetched successfully", [_serialize_term(term)], 200)


def delete_term(termId):
    term = Term.query.get(termId)
    if not term:
        return res("Term not found", [], 404)
    db.session.delete(term)
    db.session.commit()
    return res("Term deleted successfully", [], 200)


# ==========================================
# BANK & CASH
# ==========================================

from app.models.bankCash import BankCash, BankCashProject
from app.models.project import Project
from app.modules.master.sub_group_service import sub_group_path_for as _sg_path


def _bank_cash_projects(r):
    return [
        {"id": lnk.project.id, "projectCode": lnk.project.project_code,
         "projectName": lnk.project.project_name}
        for lnk in r.projects
    ]


def _set_project_links(record, project_ids):
    BankCashProject.query.filter_by(bank_cash_id=record.id).delete()
    for pid in (project_ids or []):
        db.session.add(BankCashProject(bank_cash_id=record.id, project_id=pid))


def _flag(v, default):
    """ICICI API switches from JSON / form values."""
    if v is None or v == "":
        return default
    if isinstance(v, bool):
        return v
    return str(v).strip().lower() in ("1", "true", "yes", "y", "on")


def create_bank_cash(data):
    existing = BankCash.query.filter_by(
        bank_code=data.get("bankCode")
    ).first()

    if existing:
        return res("Bank Code already exists", [], 400)

    record = BankCash(
        type=data.get("type"),
        bank_code=data.get("bankCode"),
        bank_holder_name=data.get("bankHolderName"),
        bank_account_number=data.get("bankAcNumber"),
        bank_name=data.get("bankName"),
        branch_name=data.get("branchName"),
        ifsc_code=data.get("ifscCode"),
        micr_code=data.get("micrCode"),
        customer_id=data.get("customerId"),
        branch_manager_name=data.get("branchManagerName"),
        branch_manager_contact=data.get("branchManagerContact"),
        branch_manager_email=data.get("branchManagerMailId"),
        group_id=data.get("groupId") or None,
        sub_group_id=data.get("subGroupId") or None,
        cib_enabled=_flag(data.get("cibEnabled"), False),
        cib_workflow_reqd=_flag(data.get("cibWorkflowReqd"), True),
    )

    if hasattr(g, "current_user"):
        record.created_by = g.current_user.get("id")

    db.session.add(record)
    db.session.flush()

    for pid in (data.get("projectIds") or []):
        db.session.add(BankCashProject(bank_cash_id=record.id, project_id=pid))

    db.session.commit()

    return res(
        "Bank/Cash created successfully",
        [{"id": record.id, "bankCode": record.bank_code, "type": record.type}],
        201
    )


def get_all_bank_cash(type_filter=None, project_id=None):
    q = BankCash.query

    if type_filter:
        q = q.filter(BankCash.type == type_filter.upper())

    if project_id:
        q = q.join(BankCashProject, BankCashProject.bank_cash_id == BankCash.id)\
             .filter(BankCashProject.project_id == project_id)

    records = paginate_query(q.order_by(BankCash.id.desc()))[0]

    data = [{
        "id": r.id,
        "type": r.type,
        "bankCode": r.bank_code,
        "bankHolderName": r.bank_holder_name,
        "bankAcNumber": r.bank_account_number,
        "bankName": r.bank_name,
        "branchName": r.branch_name,
        "ifscCode": r.ifsc_code,
        "micrCode": r.micr_code,
        "customerId": r.customer_id,
        "branchManagerName": r.branch_manager_name,
        "branchManagerContact": r.branch_manager_contact,
        "branchManagerMailId": r.branch_manager_email,
        "cibEnabled": bool(r.cib_enabled),
        "cibWorkflowReqd": bool(r.cib_workflow_reqd),
        "status": r.status,
        "createdAt": r.created_at,
        "createdTs": created_ts(r.created_at),
        "groupId": r.group_id,
        "groupName": r.group.group_name if r.group else None,
        **_sg_path(r.sub_group, "bs"),
        "projects": _bank_cash_projects(r),
    } for r in records]

    return res("Bank/Cash list fetched successfully", data, 200)


def get_bank_cash_by_id(record_id):
    r = BankCash.query.get(record_id)

    if not r:
        return res("Record not found", [], 404)

    return res(
        "Bank/Cash fetched successfully",
        [{
            "id": r.id,
            "type": r.type,
            "bankCode": r.bank_code,
            "bankHolderName": r.bank_holder_name,
            "bankAcNumber": r.bank_account_number,
            "bankName": r.bank_name,
            "branchName": r.branch_name,
            "ifscCode": r.ifsc_code,
            "micrCode": r.micr_code,
            "customerId": r.customer_id,
            "branchManagerName": r.branch_manager_name,
            "branchManagerContact": r.branch_manager_contact,
            "branchManagerMailId": r.branch_manager_email,
            "cibEnabled": bool(r.cib_enabled),
            "cibWorkflowReqd": bool(r.cib_workflow_reqd),
            "status": r.status,
            "groupId": r.group_id,
            "groupName": r.group.group_name if r.group else None,
            **_sg_path(r.sub_group, "bs"),
            "projects": _bank_cash_projects(r),
            **_audit(r),
        }],
        200
    )


def update_bank_cash(record_id, data):
    r = BankCash.query.get(record_id)

    if not r:
        return res("Record not found", [], 404)

    r.type                   = data.get("type", r.type)
    r.bank_holder_name       = data.get("bankHolderName", r.bank_holder_name)
    r.bank_account_number    = data.get("bankAcNumber", r.bank_account_number)
    r.bank_name              = data.get("bankName", r.bank_name)
    r.branch_name            = data.get("branchName", r.branch_name)
    r.ifsc_code              = data.get("ifscCode", r.ifsc_code)
    r.micr_code              = data.get("micrCode", r.micr_code)
    r.customer_id            = data.get("customerId", r.customer_id)
    r.branch_manager_name    = data.get("branchManagerName", r.branch_manager_name)
    r.branch_manager_contact = data.get("branchManagerContact", r.branch_manager_contact)
    r.branch_manager_email   = data.get("branchManagerMailId", r.branch_manager_email)
    if "cibEnabled" in data:
        r.cib_enabled = _flag(data.get("cibEnabled"), False)
    if "cibWorkflowReqd" in data:
        r.cib_workflow_reqd = _flag(data.get("cibWorkflowReqd"), True)
    if "groupId" in data:
        r.group_id = data.get("groupId") or None
    if "subGroupId" in data:
        r.sub_group_id = data.get("subGroupId") or None

    if "projectIds" in data:
        _set_project_links(r, data["projectIds"])

    db.session.commit()

    return res(
        "Bank/Cash updated successfully",
        [{"id": r.id, "bankCode": r.bank_code, "type": r.type}],
        200
    )


def delete_bank_cash(record_id):
    r = BankCash.query.get(record_id)

    if not r:
        return res("Record not found", [], 404)

    db.session.delete(r)
    db.session.commit()


def link_bank_cash_project(bank_cash_id, project_id):
    r = BankCash.query.get(bank_cash_id)
    if not r:
        return res("Bank/Cash not found", [], 404)

    if not Project.query.get(project_id):
        return res("Project not found", [], 404)

    existing = BankCashProject.query.filter_by(
        bank_cash_id=bank_cash_id, project_id=project_id
    ).first()
    if existing:
        return res("Already linked", [], 400)

    db.session.add(BankCashProject(bank_cash_id=bank_cash_id, project_id=project_id))
    db.session.commit()
    return res("Project linked successfully", [], 200)


def unlink_bank_cash_project(bank_cash_id, project_id):
    lnk = BankCashProject.query.filter_by(
        bank_cash_id=bank_cash_id, project_id=project_id
    ).first()
    if not lnk:
        return res("Link not found", [], 404)

    db.session.delete(lnk)
    db.session.commit()
    return res("Project unlinked successfully", [], 200)


def migrate_bank_cash_to_projects(bank_cash_ids, project_ids):
    if not bank_cash_ids or not project_ids:
        return res("bankCashIds and projectIds are required", [], 400)

    existing = {
        (lnk.bank_cash_id, lnk.project_id)
        for lnk in BankCashProject.query.filter(
            BankCashProject.bank_cash_id.in_(bank_cash_ids),
            BankCashProject.project_id.in_(project_ids)
        ).all()
    }

    linked  = 0
    skipped = 0
    for bc_id in bank_cash_ids:
        for p_id in project_ids:
            if (bc_id, p_id) in existing:
                skipped += 1
            else:
                db.session.add(BankCashProject(bank_cash_id=bc_id, project_id=p_id))
                linked += 1

    db.session.commit()
    return res("Migration completed", [{"linked": linked, "skipped": skipped}], 200)


# ── Vendor Dropdown ───────────────────────────────────────────────────────────

def get_vendor_dropdown(ledger_type=None, project_code=None):
    """
    ledger_type  : "debtor" | "creditor" | None (all)
    project_code : when given, only vendors linked to that project are returned
    """
    # same rows for every logged-in user → cached per type + projectCode
    rows = cached_list("master:ledger_dropdown", {"type": ledger_type, "projectCode": project_code},
                       lambda: _load_vendor_dropdown_rows(ledger_type, project_code))
    return res("Vendor dropdown fetched", rows, 200)


def _load_vendor_dropdown_rows(ledger_type=None, project_code=None):
    q = Vendor.query.filter_by(status="Active")

    if ledger_type == "debtor":
        q = q.filter(Vendor.is_debtor == True)
    elif ledger_type == "creditor":
        q = q.filter(Vendor.is_debtor.isnot(True))

    if project_code:
        from app.models.project import Project
        project = Project.query.filter_by(project_code=project_code).first()
        if project:
            q = q.join(VendorProject, VendorProject.vendor_id == Vendor.id) \
                 .filter(VendorProject.project_id == project.id)
        else:
            return []

    vendors = q.order_by(Vendor.ledger_code.asc()).all()
    data = [
        {
            "id":         v.id,
            "ledgerCode": v.ledger_code,
            "ledgerName": v.ledger_name,
            "gstin":      v.gstin or "",
        }
        for v in vendors
    ]
    return data

    return res("Bank/Cash deleted successfully", [], 200)