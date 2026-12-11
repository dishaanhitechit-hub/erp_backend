# app/utils/cache_invalidation.py
"""
Automatic cache invalidation after a database transaction COMMITS.

How it works (SQLAlchemy session events, every session in this process):

    after_flush       the ORM wrote rows: note what changed — for "global"
                      resources the table; for "project" resources (perm)
                      the project(s) the changed row belongs to, before and
                      after the change.
    do_orm_execute    a bulk UPDATE / DELETE / INSERT (Model.query...update(),
                      session.execute(update(Model)...)) — note its table
                      (project unknown → the whole resource).
    after_commit      the transaction is committed: bump the version of every
                      noted namespace — "master:unit", or "perm:p12" for one
                      project, or "perm" when the project is unknown. Readers
                      then miss and load fresh rows from PostgreSQL.
    rollback          the outermost transaction rolled back: forget the notes,
                      nothing is invalidated (the cache still matches the DB).

So:
  * nothing is invalidated before the commit succeeds;
  * a write from ANY module (service, bulk upload, scheduler job, seed) is
    covered without touching that module, as long as it goes through the ORM;
  * a rolled-back savepoint keeps the notes (the outer transaction may still
    commit other rows) — invalidating too much is safe, too little is not;
  * when a project cannot be worked out, the whole resource is invalidated.

Not seen: raw SQL text ("UPDATE units ...") and changes made outside this
app (psql, other programs). For those the TTL is the limit, or call
`invalidate_tables("units")` / `cache.bump_version(ns)` after the commit.
None exist in app/ today for the cached tables.

If Redis is off or down, the bump is skipped (logged by app/utils/cache.py);
entries then expire by TTL. Commits never fail because of the cache.
"""

import importlib
import logging

from sqlalchemy import event, inspect, text
from sqlalchemy.orm import Session

from app.utils import cache
from app.utils.cache_registry import RESOURCES

log = logging.getLogger(__name__)

_PENDING = "_cache_invalidate"   # session.info key → set of (namespace, project id | None)
_registered = False
_table_to_namespaces = None


# ── which project a changed row belongs to (scope "project") ─────────────

def _attr_values(obj, attr):
    """Current value plus the value before this change (both may matter)."""
    values = set()
    state = inspect(obj)
    try:
        hist = state.attrs[attr].history
        values.update(v for v in (hist.added or ()) if v is not None)
        values.update(v for v in (hist.deleted or ()) if v is not None)
        values.update(v for v in (hist.unchanged or ()) if v is not None)
    except KeyError:
        pass
    current = getattr(obj, attr, None)
    if current is not None:
        values.add(current)
    return values


def _ids_for_codes(session, codes):
    if not codes:
        return set()
    rows = session.connection().execute(
        text("SELECT id FROM projects WHERE project_code = ANY(:codes)"), {"codes": list(codes)}
    )
    return {r[0] for r in rows}


def _project_of_role_ids(session, role_ids):
    if not role_ids:
        return set()
    rows = session.connection().execute(
        text("SELECT project_id FROM project_user_roles WHERE id = ANY(:ids)"), {"ids": list(role_ids)}
    )
    return {r[0] for r in rows if r[0] is not None}


def _from_project_user_permission(session, obj):
    role_ids = _attr_values(obj, "project_user_role_id")
    # the role may be in this same flush (new / deleted): read it from the session
    pids, missing = set(), set()
    for rid in role_ids:
        role = session.identity_map.get(_role_identity(rid))
        if role is not None and role.project_id is not None:
            pids.add(role.project_id)
        else:
            missing.add(rid)
    found = _project_of_role_ids(session, missing)
    if missing and not found:
        return None
    return pids | found


def _role_identity(rid):
    from app.models.project_role import ProjectUserRole
    return inspect(ProjectUserRole).identity_key_from_primary_key((rid,))


# table → (session, obj) → set of project ids, or None for "unknown"
PROJECT_RESOLVERS = {
    "perm": {
        "project_user_roles": lambda s, o: _attr_values(o, "project_id"),
        "project_designation_permissions": lambda s, o: _attr_values(o, "project_id"),
        "project_user_permissions": _from_project_user_permission,
        "approval_path": lambda s, o: _ids_for_codes(s, _attr_values(o, "project_code")),
        "projects": lambda s, o: {o.id} if o.id is not None else None,
        # feature_pages, permission_actions: shared by every project → None
    },
}


# ── table → namespaces ───────────────────────────────────────────────────

def table_map():
    """table name -> set of namespaces built from it (from the registry)."""
    global _table_to_namespaces
    if _table_to_namespaces is None:
        mapping = {}
        for namespace, cfg in RESOURCES.items():
            for ref in cfg["models"]:
                mod, cls = ref.split(":")
                model = getattr(importlib.import_module(f"app.models.{mod}"), cls)
                for table in inspect(model).tables:
                    mapping.setdefault(table.name, set()).add(namespace)
        _table_to_namespaces = mapping
    return _table_to_namespaces


def namespaces_for_tables(tables):
    m = table_map()
    out = set()
    for t in tables:
        out |= m.get(t, set())
    return out


def _bump(notes):
    for ns, pid in sorted(notes, key=lambda n: (n[0], n[1] is not None, n[1] or 0)):
        cache.bump_version(ns if pid is None else f"{ns}:p{pid}")


def invalidate_tables(*tables):
    """Bump every namespace built from these tables (whole resource, all
    projects). Call AFTER commit, for writes the session events cannot see."""
    _bump({(ns, None) for ns in namespaces_for_tables(tables)})


# ── event handlers ───────────────────────────────────────────────────────

def _tables_of(obj):
    try:
        return [t.name for t in inspect(obj).mapper.tables]
    except Exception:
        return []


def _notes_for(session, obj, tables):
    notes = set()
    for ns in namespaces_for_tables(tables):
        if RESOURCES[ns]["scope"] != "project":
            notes.add((ns, None))
            continue
        resolvers = PROJECT_RESOLVERS.get(ns, {})
        pids = None
        for t in tables:
            fn = resolvers.get(t)
            if fn is None:
                continue
            try:
                pids = fn(session, obj)
            except Exception:
                log.exception("Could not work out the project of a changed %s row; invalidating all of %s", t, ns)
                pids = None
            break
        if pids is None:
            notes.add((ns, None))
        else:
            notes.update((ns, pid) for pid in pids)
    return notes


def _add_notes(session, notes):
    if notes:
        session.info.setdefault(_PENDING, set()).update(notes)


def _after_flush(session, flush_context):
    watched = table_map()
    notes = set()
    changed = list(session.new) + list(session.deleted) + [
        o for o in session.dirty if session.is_modified(o, include_collections=False)
    ]
    for obj in changed:
        tables = [t for t in _tables_of(obj) if t in watched]
        if tables:
            notes |= _notes_for(session, obj, tables)
    _add_notes(session, notes)


def _do_orm_execute(state):
    if not (state.is_update or state.is_delete or state.is_insert):
        return
    tables = set()
    if state.bind_mapper is not None:
        tables.update(t.name for t in state.bind_mapper.tables)
    table = getattr(state.statement, "table", None)
    if table is not None and getattr(table, "name", None):
        tables.add(table.name)
    # bulk statement: rows unknown → whole resource
    _add_notes(state.session, {(ns, None) for ns in namespaces_for_tables(tables)})


def _after_commit(session):
    notes = session.info.pop(_PENDING, None)
    if not notes:
        return
    try:
        _bump(notes)
    except Exception:  # never let the cache break a committed request
        log.exception("Cache invalidation after commit failed; entries expire by TTL")


def _after_soft_rollback(session, previous_transaction):
    # only when the whole transaction is gone (not a savepoint)
    if previous_transaction.nested or previous_transaction.parent is not None:
        return
    session.info.pop(_PENDING, None)


def namespaces_changed_in_session(session=None):
    """Namespaces whose tables the CURRENT transaction has changed (flushed or
    still pending). Reads of those skip the cache: inside this transaction the
    database already differs from what is cached."""
    if session is None:
        from app.extensions import db
        session = db.session
    out = {ns for ns, _pid in session.info.get(_PENDING, ())}
    watched = table_map()
    for obj in list(session.new) + list(session.deleted) + list(session.dirty):
        tables = [t for t in _tables_of(obj) if t in watched]
        if tables:
            out |= namespaces_for_tables(tables)
    return out


def register_cache_invalidation(app=None):
    """Attach the session listeners once per process (safe to call again)."""
    global _registered
    if _registered:
        return
    event.listen(Session, "after_flush", _after_flush)
    event.listen(Session, "do_orm_execute", _do_orm_execute)
    event.listen(Session, "after_commit", _after_commit)
    event.listen(Session, "after_soft_rollback", _after_soft_rollback)
    _registered = True
