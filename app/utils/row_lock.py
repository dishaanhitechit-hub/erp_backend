"""
One document, one person at a time.

Everything that changes a saved document (edit, submit, approve, send back, reject, delete) starts with
locked(). When two people act on it at the same moment the second one waits until the first is done,
then reads the document as it is NOW: its status is no longer Pending, so the usual check refuses it.
Without this the second one decides on an older copy, and a document that was just rejected could still
be approved and posted.

Order of locks, so that two requests never wait for each other:
    the document itself  →  then what it uses (invoice, order, claim, fund head …)
A function that creates a document takes its number first (that locks the last document), for the same reason.
"""
from app.extensions import db


def locked(Model, record_id):
    """The record as it is now, locked until the end of the transaction; None when there is none.

    Only the bare row is locked: FOR UPDATE on a query with joined tables (models with
    lazy="joined" relationships) fails on Postgres.
    """
    if not db.session.query(Model.id).filter(Model.id == record_id).with_for_update().first():
        return None
    return Model.query.populate_existing().get(record_id)
