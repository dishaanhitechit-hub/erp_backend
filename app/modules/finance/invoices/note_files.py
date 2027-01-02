"""
The document of a debit / credit note: one file, not required.

The form sends JSON, or multipart with the same JSON in `data`, `projectCode` as a field of its own
(that is where the project guard looks) and the file as `attachment`; `clearAttachment: true` takes the
saved one away. A new file is stored under a name of its own, so the saved one stays whole until the
note is saved: NoteFile.done() then removes what was replaced, and undo() removes the new file when the
save failed.
"""
import json
import uuid

from flask import request

from app.cloudinary_uploader import delete_file_from_storage, upload_file_to_bunny

FOLDER = {"purchase": "debit_note", "sale": "credit_note"}


def read_form():
    """(data, file or None) of a create / edit request."""
    if request.mimetype != "multipart/form-data":
        return request.get_json() or {}, None
    try:
        data = json.loads(request.form.get("data") or "{}")
    except ValueError:
        data = {}
    data = data if isinstance(data, dict) else {}
    data["projectCode"] = request.form.get("projectCode")      # the one the project guard allowed, no other
    file = request.files.get("attachment")
    return data, file if file and file.filename else None


class NoteFile:
    def __init__(self):
        self.added = self.replaced = None

    def put(self, kind, folder, note, file, clear=False):
        if not file and not clear:
            return
        if file:
            self.added = upload_file_to_bunny(file, FOLDER[kind], folder, f"attachment_{uuid.uuid4().hex[:8]}")
            if not self.added:
                raise ValueError(f'"{file.filename}" could not be stored. Attach it again and save')
        self.replaced, note.attachment = note.attachment, self.added

    def done(self):
        self.added = None                                      # saved: nothing may take it away any more
        delete_file_from_storage(self.replaced)

    def undo(self):
        delete_file_from_storage(self.added)
