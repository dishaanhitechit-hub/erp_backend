"""Which files may be stored on the server.

Uploads are served from the ERP's own address, so a web page, script or program must never be
accepted, whatever it is called. A file passes when its extension is on the list AND its content
really is a document, picture (or, in chat, sound / video / zip).

Checked twice:
* register_upload_check: before the route runs. Many forms delete the old file before saving the
  new one, so a bad file has to be refused before their code starts.
* app/cloudinary_uploader.py: again when the file is written.

This is not a virus scanner: a real PDF or Word file can still carry a virus.
"""
import os
import re
import zipfile

from flask import request

IMAGES = {"jpg", "jpeg", "jfif", "jpe", "png", "webp", "gif", "bmp", "avif", "heic", "heif", "tif", "tiff"}
OFFICE = {"doc", "docx", "xls", "xlsx", "ppt", "pptx"}
TEXT = {"txt", "csv"}
DOCUMENTS = {"pdf"} | IMAGES | OFFICE | TEXT
MEDIA = {"mp4", "webm", "mov", "mp3", "wav", "ogg", "m4a"}
CHAT = DOCUMENTS | MEDIA | {"zip"}          # keep in step with chatting/media_service.py

CHAT_PATH = "/comm/"
# Site photos: the server draws each one again as a new JPEG and reports bad ones one by one.
OWN_CHECK_PATHS = ("/project-mgmt/dpr/",)

PROGRAMS = {"exe", "dll", "msi", "scr", "com", "bat", "cmd", "ps1", "vbs", "vbe", "js", "jse", "wsf", "hta",
            "lnk", "jar", "apk", "sh", "pif", "cpl", "reg", "iso", "img", "docm", "xlsm", "pptm"}
WEB_PAGE = (b"<!doctype html", b"<html", b"<head", b"<body", b"<script", b"<svg", b"<?php", b"<%", b"#!")

UTF16 = (b"\xff\xfe", b"\xfe\xff")      # how UTF-16 text begins (Excel's "Unicode text")


class BadUpload(ValueError):
    """The message is shown to the user."""


def extension(filename):
    ext = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    return ext if re.fullmatch(r"[a-z0-9]{1,5}", ext) else ""


def _kind(head):
    """What the first bytes say the file is, or None."""
    if b"%PDF-" in head[:1024]:
        return "document"
    if head.startswith((b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n", b"GIF87a", b"GIF89a", b"II*\x00", b"MM\x00*")):
        return "document"
    if head[:2] == b"BM" and head[6:10] == b"\x00" * 4:
        return "document"
    if head.startswith(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"):      # old Office, or password-protected new Office
        return "document"
    if head.startswith(b"PK\x03\x04"):
        return "zip"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "document"
    if head[4:8] == b"ftyp" and head[8:12] in (b"heic", b"heix", b"hevc", b"hevx", b"heim", b"heis", b"mif1",
                                               b"msf1", b"avif", b"avis"):
        return "document"
    if head.startswith(UTF16):
        return "text"
    if head[4:8] in (b"ftyp", b"moov", b"mdat", b"free", b"wide", b"skip") \
            or head.startswith((b"\x1aE\xdf\xa3", b"OggS", b"ID3")) \
            or (head[:4] == b"RIFF" and head[8:12] == b"WAVE") \
            or (head[:1] == b"\xff" and head[1:2] and head[1] & 0xE0 == 0xE0):
        return "media"
    return "text" if _is_text(head) else None


def _is_text(head):
    return b"\x00" not in head or head.startswith(UTF16)


def _zip_names(stream):
    try:
        with zipfile.ZipFile(stream) as z:
            return [n.lower() for n in z.namelist()]
    except Exception:
        return None


def check_file(file, chat=False):
    """The file's extension, or BadUpload. Leaves the file at its start."""
    full_name = os.path.basename((file.filename or "").replace("\\", "/"))
    ext, name = extension(full_name), full_name[-80:]
    if ext not in (CHAT if chat else DOCUMENTS):
        what = f"files of type .{ext}" if ext else "files without a type (such as .pdf)"
        raise BadUpload(f'"{name}" was not uploaded: {what} are not allowed. Use PDF, Word, Excel or a picture.')

    stream = file.stream
    bad = BadUpload(f'"{name}" was not uploaded: its content is not a proper .{ext} file. '
                    f'Open it, save it again and retry.')
    try:
        stream.seek(0)
        head = stream.read(4096)
        if not head:
            raise BadUpload(f'"{name}" was not uploaded: the file is empty.')
        start = head.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
        # plain text can begin with any letters, so it is not compared with the other types
        kind = ("text" if _is_text(head) else None) if ext in TEXT else _kind(head)

        if ext in TEXT:
            ok = kind == "text" and not start.startswith(WEB_PAGE)
        elif kind == "text":
            # bank and government sites export "Excel" files that are really text or a table page
            ok = ext in ("xls", "doc") and not start.startswith((b"<?php", b"<%", b"#!")) \
                and b"<script" not in (head + stream.read()).lower()
        elif kind == "media":
            ok = ext in MEDIA
        elif kind == "zip":
            names = _zip_names(stream)
            if names is None:
                ok = False
            elif ext == "zip":
                ok = not any(extension(n) in PROGRAMS for n in names)
                if not ok:
                    raise BadUpload(f'"{name}" was not uploaded: there is a program or script inside the zip.')
            else:
                ok = "[content_types].xml" in names
                if any(n.endswith("vbaproject.bin") for n in names):
                    raise BadUpload(f'"{name}" was not uploaded: it contains macros. Save it without macros and retry.')
        else:
            # a picture saved under another picture type (WhatsApp, iPhone) is fine
            ok = kind == "document" and ext not in MEDIA and ext != "zip"
        if not ok:
            raise bad
        return ext
    finally:
        stream.seek(0)


def register_upload_check(app):
    from app.response import res

    @app.before_request
    def _check_uploads():
        if request.mimetype != "multipart/form-data" or request.path.startswith(OWN_CHECK_PATHS):
            return None
        # Reading the files means reading the whole upload, so only for people who are logged in.
        # Without a login the route answers 401 itself (the careers site has its own checks).
        from flask_jwt_extended import get_jwt_identity, verify_jwt_in_request
        try:
            verify_jwt_in_request(optional=True)
            if not get_jwt_identity():
                return None
        except Exception:
            return None
        for _, file in request.files.items(multi=True):
            if not file.filename:
                continue
            try:
                check_file(file, chat=request.path.startswith(CHAT_PATH))
            except BadUpload as e:
                return res(str(e), [], 400)
        return None
