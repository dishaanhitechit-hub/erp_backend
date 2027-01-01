# app/utils/cache_registry.py
"""
Every cached resource, in one place: its namespace, TTL, the request
parameters that change its result, and the tables its rows are built from.

`models` is what invalidation (Phase 4) listens to: a committed insert /
update / delete on any of these tables bumps the namespace version, so the
next read comes from PostgreSQL. Keep it complete — a table missing here
means changes to it show up only after the TTL.

scope "global"  — the SAME rows for every logged-in user (params may still
                  include a project, e.g. ?projectCode=, when the endpoint
                  itself does not check who is asking).
scope "project" — per project AND per user; the key carries a global version
                  and a per-project version ("<ns>:p<id>"), and invalidation
                  bumps only the project a changed row belongs to
                  (app/utils/cache_invalidation.py PROJECT_RESOLVERS).

A read inside a transaction that has already changed one of a resource's
tables skips the cache, so a request never sees the committed (older) state
of something it has just changed itself.
"""

import hashlib
import os
from functools import lru_cache

from flask import current_app

from app.utils import cache

# namespace -> settings
RESOURCES = {
    # GET /master/unit/list  (login only, same for everyone)
    "master:unit": {
        "scope": "global",
        "ttl_config": "REDIS_TTL_MASTER_LISTS",
        "params": ("unitType", "categoryId"),
        "models": ("unit:Unit", "category_group:CategoryMaster"),
    },
    # GET /master/category/list
    "master:category": {
        "scope": "global",
        "ttl_config": "REDIS_TTL_MASTER_LISTS",
        "params": (),
        "models": ("category_group:CategoryMaster",),
    },
    # GET /master/group/list
    "master:group": {
        "scope": "global",
        "ttl_config": "REDIS_TTL_MASTER_LISTS",
        "params": (),
        "models": ("category_group:GroupMaster",),
    },
    # GET /master/sub-group/list
    "master:sub_group": {
        "scope": "global",
        "ttl_config": "REDIS_TTL_MASTER_LISTS",
        "params": ("groupId", "parentId", "level", "status"),
        "models": ("category_group:SubGroupMaster", "category_group:GroupMaster"),
    },
    # GET /master/cc-code/list  (not cached when ?search= is sent)
    "master:cc_code": {
        "scope": "global",
        "ttl_config": "REDIS_TTL_MASTER_LISTS",
        "params": ("categoryId", "key", "groupId", "subGroupId", "includeSystem",
                   "plGroupId", "plSubGroupId", "plLinked"),
        # createdBy / updatedBy names come from users: a renamed user shows
        # after the TTL (users change too often to bump this on every update)
        "models": ("cc_code:CCCode", "category_group:GroupMaster",
                   "category_group:SubGroupMaster", "category_group:CategoryMaster"),
    },
    # GET /master/term/list
    "master:term": {
        "scope": "global",
        "ttl_config": "REDIS_TTL_MASTER_LISTS",
        "params": ("module", "subModule"),
        "models": ("term:Term", "term:TermGroup", "term:TermPoint"),
    },
    # GET /master/item/list  (ccName / itemCategoryName come from cc codes, categories)
    "master:item": {
        "scope": "global",
        "ttl_config": "REDIS_TTL_MASTER_LISTS",
        "params": (),
        "models": ("item:Item", "cc_code:CCCode", "category_group:CategoryMaster"),
    },
    # GET /master/supplier/list — rows of one project (or all when no project):
    # the project comes from ?projectCode= or the token's projectId, as before.
    # Not cached with ?search=.
    "master:supplier": {
        "scope": "global",
        "ttl_config": "REDIS_TTL_SUPPLIER_LISTS",
        "params": ("projectId", "supplierType", "hasLedger"),
        # linkedLedgers come from vendors; projectCode lookups from projects
        "models": ("supplier:Supplier", "supplier:SupplierLedgerMap", "supplier:SupplierProjectMap",
                   "vendor:Vendor", "project:Project"),
    },
    # GET /master/ledger/dropdown?type=&projectCode=
    "master:ledger_dropdown": {
        "scope": "global",
        "ttl_config": "REDIS_TTL_SUPPLIER_LISTS",
        "params": ("type", "projectCode"),
        "models": ("vendor:Vendor", "vendor:VendorProject", "project:Project"),
    },
    # get_user_permissions(project_id, user_id) — the permission map used by the
    # project write guard and several services. Security data: short TTL,
    # keyed by project AND user, bumped per project after every change.
    "perm": {
        "scope": "project",
        "ttl_config": "REDIS_TTL_PERMISSIONS",
        "params": (),
        "models": ("project_role:ProjectUserRole",
                   "project_designation_permission:ProjectDesignationPermission",
                   "project_user_permission:ProjectUserPermission",
                   "approval_path:ApprovalPath",
                   "feature_page:FeaturePage", "permission_action:PermissionAction",
                   "project:Project"),
    },
}


def ttl(namespace):
    name = RESOURCES[namespace]["ttl_config"]
    try:
        return int(current_app.config.get(name) or cache.default_ttl())
    except RuntimeError:
        return cache.default_ttl()


@lru_cache(maxsize=1)
def schema_tag():
    """Short name of the set of migrations this program came with. A migration writes with plain SQL,
    which the invalidation does not see, and can add fields to the rows: with the tag in the key a
    deploy with a new migration never shows lists saved before it."""
    folder = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "migrations", "versions")
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith(".py"))
    except OSError:
        return "0"
    return hashlib.sha256("|".join(names).encode()).hexdigest()[:8]


def cached_list(namespace, params, loader):
    """Cache-aside for a registered list: returns the rows (a JSON-ready list).

    Only the parameters registered for the namespace go into the key, so
    page / limit / cache-buster params never split the cache (pagination is
    applied to the full list afterwards by app/utils/pagination.py).
    """
    res_cfg = RESOURCES[namespace]
    if _changed_in_this_transaction(namespace):
        return loader()
    params = params or {}
    picked = {p: params.get(p) for p in res_cfg["params"]}
    k = cache.versioned_key(namespace, "list", schema_tag(), cache.args_hash(picked))
    return cache.get_or_set(k, loader, ttl(namespace))


def cached_permissions(project_id, user_id, loader):
    """Cache-aside for one user's permission map in one project.
    Key: erp:v1:perm:<global ver>:<project ver>:p<project>:u<user>.
    Anything unusual (missing / non-numeric ids) goes straight to the DB."""
    try:
        pid, uid = int(project_id), int(user_id)
    except (TypeError, ValueError):
        return loader()
    if _changed_in_this_transaction("perm"):
        return loader()
    k = cache.versioned_key_multi(("perm", f"perm:p{pid}"), f"p{pid}", f"u{uid}")
    return cache.get_or_set(k, loader, ttl("perm"))


def _changed_in_this_transaction(namespace):
    if not cache.enabled():
        return False
    from app.utils.cache_invalidation import namespaces_changed_in_session
    return namespace in namespaces_changed_in_session()
