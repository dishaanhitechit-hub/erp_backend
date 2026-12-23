"""Formatted text written by HR: vacancies (description, requirements, assessment), circulars, notices.

It can be shown on the public website, so only allow-listed HTML is kept and pictures may
only come from our own uploads. Text saved before the editor existed is plain; HTML is
told apart by starting with a tag (the editor always sends it that way).
"""
import io
import os
import re
import secrets
from html import escape
from urllib.parse import urlsplit

from app.utils.html_sanitize import html_to_text, sanitize_html

MAX_HTML = 100_000
MAX_IMAGE_BYTES = 5 * 1024 * 1024
MAX_IMAGE_PIXELS = 40_000_000
MAX_SIDE = 1600
IMAGE_FOLDER = "recruitment/vacancy"
IMAGE_FOLDERS = (IMAGE_FOLDER, "notices")

_STARTS_WITH_TAG = re.compile(r"\s*<[a-z][a-z0-9]*[\s/>]", re.I)
_LINE_ENDS = re.compile(r"<br>|<(?:ul|ol)>|</(?:p|div|li|h[1-4]|blockquote|pre)>", re.I)


def _own_picture(src):
    base = (os.getenv("MEDIA_BASE_URL") or "").rstrip("/").split("://", 1)[-1]
    path = src.split("://", 1)[-1]
    return bool(base) and any(path.startswith(f"{base}/hr/{f}/") for f in IMAGE_FOLDERS)


def _https(text, before=""):
    """Our pictures over https: an https page (the ERP, the website) refuses http ones.
    Done on reading too, so pictures saved earlier with an http address show as well."""
    if urlsplit(os.getenv("MEDIA_BASE_URL") or "").hostname in ("localhost", "127.0.0.1"):
        return text     # a developer's computer has no certificate
    return text.replace(f"{before}http://", f"{before}https://")


def to_html(value):
    """Safe HTML from editor HTML or old plain text; None when there is nothing in it."""
    value = str(value or "").strip()
    if not value:
        return None
    if not _STARTS_WITH_TAG.match(value):
        return "<div>" + escape(value, quote=False).replace("\r\n", "\n").replace("\n", "<br>") + "</div>"
    clean = _https(sanitize_html(value, allow_image=_own_picture), before='<img src="')
    if not html_to_text(clean) and "<img " not in clean:
        return None
    return clean if clean.startswith("<") else f"<div>{clean}</div>"


def to_text(value):
    """Plain text with line breaks, for the CV reader."""
    text = html_to_text(_LINE_ENDS.sub("\n", to_html(value) or ""))
    return re.sub(r"\n{2,}", "\n", text) or None


def save_picture(file, folder=IMAGE_FOLDER):
    """Store a picture. Returns (url, error message)."""
    from PIL import Image, ImageOps
    from werkzeug.datastructures import FileStorage
    from app.cloudinary_uploader import upload_file_to_bunny

    if not file:
        return None, "Choose a picture."
    data = file.read(MAX_IMAGE_BYTES + 1)
    if len(data) > MAX_IMAGE_BYTES:
        return None, "The picture is larger than 5 MB."
    try:
        img = Image.open(io.BytesIO(data), formats=["JPEG", "PNG", "WEBP"])
        if img.width * img.height > MAX_IMAGE_PIXELS:
            return None, "The picture is too large. Use a smaller one."
        # drawn again, so hidden details (place, camera) don't reach the public page
        img = ImageOps.exif_transpose(img)
        img.thumbnail((MAX_SIDE, MAX_SIDE))
        clear = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
        out = io.BytesIO()
        if clear:
            img.convert("RGBA").save(out, "PNG", optimize=True)
        else:
            img.convert("RGB").save(out, "JPEG", quality=85)
    except Exception:
        return None, "This picture can't be opened. Use a JPG, PNG or WEBP file."
    out.seek(0)
    stored = FileStorage(out, filename="picture.png" if clear else "picture.jpg")
    url = upload_file_to_bunny(stored, "hr", folder, f"v_{secrets.token_hex(12)}")
    if not url:
        return None, "The picture could not be saved."
    return _https(url), None
