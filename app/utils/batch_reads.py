"""Read screens: fetch related records for all rows at once, not row by row.

A list that shows row.vendor.ledger_name, row.order.order_no ... makes SQLAlchemy run one query
per row and per relation: 200 rows with 3 relations = 600 queries. While a GET request runs, the
first of those queries fetches the related records for every row of that kind already read, so the
same list needs 3. The answer is the same; only the number of trips to the database changes.

  * Only GET requests. Saving, submitting, approving and posting load exactly as before.
  * Everything a GET has read stays in memory until it ends, so Model.query.get(id) of the same
    record is asked once.
  * Only plain relations (one column = one column). Any other loads the usual way.
  * A relation to many (order.items) starts carefully - one row, then 25, then 500 - so a screen
    that needs the items of one order does not fetch those of all.
  * Rows changed or expired in this request are left to the usual way.

A loop that asks by itself, row by row, needs a hand:
  * Model.query.get(row.some_id)  →  read_ahead(Model, [r.some_id for r in rows]) before the loop
  * anything else                 →  one query for all rows before the loop
  * the same question again and again (settings)  →  once(key, load)

BATCH_READS=off in .env switches it off.
"""
import os
from collections import defaultdict

from flask import request
from sqlalchemy import Column, event, inspect, select
from sqlalchemy.orm import MANYTOONE, Session
from sqlalchemy.orm.attributes import set_committed_value
from sqlalchemy.sql import operators
from sqlalchemy.sql.elements import BinaryExpression

from app.extensions import db

_KEY = "batch_reads"            # session.info key: what this request has read
_MARK = "erp.batch_reads"       # request.environ key: this request switched it on
_MOST = 500                     # rows served by one query
_FIRST_MANY = 25

_plans = {}                     # relation -> (column on the row, column on the related record) or None


class _Read:
    """What one request has read."""

    def __init__(self):
        self.rows = defaultdict(list)       # class -> its records, in the order they were read
        self.done = defaultdict(int)        # relation -> how many of those rows were looked at
        self.asked = defaultdict(int)       # relation -> how often a row needed a query
        self.answers = {}                   # key -> answer, see once()


def register_batch_reads(app):
    if (os.getenv("BATCH_READS") or "on").strip().lower() in ("0", "off", "false", "no"):
        return
    if not event.contains(Session, "do_orm_execute", _related_for_all):
        event.listen(Session, "loaded_as_persistent", _remember)
        event.listen(Session, "do_orm_execute", _related_for_all)

    @app.before_request
    def _start_batch_reads():
        info = db.session().info
        if request.method == "GET" and _KEY not in info:
            info[_KEY] = _Read()
            request.environ[_MARK] = True

    # also after a GET that runs inside another request (bulk approval asks each record's status)
    @app.teardown_request
    def _end_batch_reads(_error=None):
        if request.environ.pop(_MARK, None):
            db.session().info.pop(_KEY, None)


def read_ahead(model, ids):
    """In a GET: read these records in one query, so that model.query.get(id) finds them in memory.
    Anywhere else it does nothing."""
    ids = {i for i in ids if i}
    if _KEY in db.session().info and len(ids) > 1:
        model.query.filter(inspect(model).primary_key[0].in_(ids)).all()


def once(key, load):
    """load(), asked only once per GET for this key. Anywhere else it is asked every time."""
    read = db.session().info.get(_KEY)
    if read is None:
        return load()
    if key not in read.answers:
        read.answers[key] = load()
    return read.answers[key]


def _remember(session, record):
    read = session.info.get(_KEY)
    if read is not None:
        read.rows[type(record)].append(record)


def _plan(relation):
    """The two columns of a relation that is just "a = b", or None."""
    if relation not in _plans:
        plan, join = None, relation.primaryjoin
        if (relation.secondary is None and len(relation.local_remote_pairs) == 1
                and isinstance(join, BinaryExpression) and join.operator is operators.eq
                and isinstance(join.left, Column) and isinstance(join.right, Column)):
            local, remote = relation.local_remote_pairs[0]
            plan = (relation.parent.get_property_by_column(local).key,
                    relation.mapper.get_property_by_column(remote).key)
        _plans[relation] = plan
    return _plans[relation]


def _waiting(rows, start, relation, column, most):
    """Rows from `start` on that do not have the relation yet, and where to go on next time."""
    found, at = [], start
    while at < len(rows) and len(found) < most:
        row = rows[at]
        at += 1
        state, data = inspect(row), row.__dict__
        if (relation.key not in data and data.get(column) is not None
                and state.persistent and not state.expired and not state.modified):
            found.append(row)
    return found, at


def _related_for_all(ctx):
    """SQLAlchemy is about to fetch one relation of one row: fetch it for the other rows too."""
    read = ctx.session.info.get(_KEY)
    if read is None or not ctx.is_select or ctx.lazy_loaded_from is None:
        return None
    state = ctx.lazy_loaded_from
    relation = ctx.loader_strategy_path[-1]
    plan = _plan(relation)
    owner = state.obj()
    if plan is None or owner is None or state.expired or state.modified or owner.__dict__.get(plan[0]) is None:
        return None

    column, other_column = plan
    most = _MOST
    if relation.direction is not MANYTOONE:
        read.asked[relation] += 1
        if read.asked[relation] == 1:
            return None
        most = _FIRST_MANY if read.asked[relation] == 2 else _MOST
    rows, read.done[relation] = _waiting(read.rows[type(owner)], read.done[relation], relation, column, most)
    if not any(row is not owner for row in rows):
        return None

    related = relation.mapper.class_
    query = select(related).where(
        getattr(related, other_column).in_({row.__dict__[column] for row in rows} | {owner.__dict__[column]}))
    if relation.direction is not MANYTOONE:
        query = query.order_by(*(relation.order_by or ()), *relation.mapper.primary_key)
    answer = ctx.session.execute(query).freeze()

    by_value = defaultdict(list)
    for record in dict.fromkeys(answer.data):
        by_value[record.__dict__[other_column]].append(record)
    for row in rows:
        mine = by_value.get(row.__dict__[column], [])
        if relation.uselist:
            set_committed_value(row, relation.key, list(mine))
        elif len(mine) < 2:             # two records where one is expected: leave it to the usual way
            set_committed_value(row, relation.key, mine[0] if mine else None)

    mine = by_value.get(owner.__dict__[column], [])
    if not relation.uselist and len(mine) > 1:
        return None
    return answer.with_new_rows([(record,) for record in mine])()
