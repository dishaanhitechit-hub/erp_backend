import io
import logging
import os
from urllib.parse import urlsplit

log = logging.getLogger(__name__)

# Photos are stored smaller: MAX_EDGE still reads well for a scanned bill, THUMB_EDGE is for lists and chat.
MAX_EDGE = 2000
THUMB_EDGE = 400
QUALITY = 82
PHOTO_FORMATS = ("JPEG", "PNG", "WEBP", "BMP", "TIFF", "AVIF", "MPO")
KEEP_ORIGINAL = {"drawing_register"}      # drawings are stored exactly as uploaded


def https_url(url):
    """Our file addresses over https: an https page refuses to show http pictures. Used on reading too,
    so files saved earlier with an http address show as well."""
    if not url or not url.startswith("http://"):
        return url
    if urlsplit(url).hostname in ("localhost", "127.0.0.1"):
        return url                        # a developer's computer has no certificate
    return "https://" + url[len("http://"):]


def thumb_name(path_or_url):
    """name.jpg -> name_t.jpg: the small copy stored beside a photo."""
    return os.path.splitext(path_or_url)[0] + "_t.jpg"


def shrink_photo(data):
    """(photo bytes or None to keep the original, its extension, small copy) of a picture, or None when
    it is not a photo this server can redraw (GIF, moving pictures, several pages, damaged)."""
    from PIL import Image, ImageOps
    Image.init()
    try:
        img = Image.open(io.BytesIO(data), formats=[f for f in PHOTO_FORMATS if f in Image.OPEN])
        kind = img.format
        if kind != "MPO" and getattr(img, "n_frames", 1) > 1:
            return None
        if img.mode.startswith(("I", "F")):       # 16-bit scans would turn white
            return None
        if kind in ("JPEG", "MPO"):
            img.draft("RGB", (MAX_EDGE, MAX_EDGE))        # reads big camera photos much faster
        icc = img.info.get("icc_profile") if img.mode in ("RGB", "RGBA", "L") else None
        img = ImageOps.exif_transpose(img)
        clear = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
        if clear:
            img = img.convert("RGBA")
            clear = img.getchannel("A").getextrema()[0] < 255
        if not clear and img.mode not in ("RGB", "L"):
            img = img.convert("RGB")

        full = img.copy()
        full.thumbnail((MAX_EDGE, MAX_EDGE), Image.LANCZOS)
        out = io.BytesIO()
        extra = {"icc_profile": icc} if icc else {}
        if clear:                                 # signatures and logos keep their clear background
            full.save(out, "PNG", optimize=True, **extra)
        else:
            full.save(out, "JPEG", quality=QUALITY, optimize=True, **extra)

        small = img.copy()
        small.thumbnail((THUMB_EDGE, THUMB_EDGE), Image.LANCZOS)
        if clear:
            white = Image.new("RGB", small.size, "white")
            white.paste(small, mask=small.getchannel("A"))
            small = white
        thumb = io.BytesIO()
        small.save(thumb, "JPEG", quality=75, optimize=True, **extra)
    except Exception:
        log.info("Photo kept as uploaded", exc_info=True)
        return None
    photo = out.getvalue()
    if len(photo) > len(data) * 0.9 and kind not in ("TIFF", "BMP"):   # already small enough
        photo = None
    return photo, "png" if clear else "jpg", thumb.getvalue()


def local_path_from_url(url):
    """Disk path of a file uploaded with upload_file_to_bunny, or None."""
    if not url:
        return None
    media_base_path = os.getenv("MEDIA_BASE_PATH")
    media_base_url  = os.getenv("MEDIA_BASE_URL")
    if not media_base_path or not media_base_url:
        return None
    # match ignoring http/https, so old uploads keep working if the scheme changes
    strip = lambda u: u.split("://", 1)[-1]
    if not strip(url).startswith(strip(media_base_url)):
        return None
    relative = strip(url)[len(strip(media_base_url)):].lstrip("/")
    base = os.path.realpath(media_base_path)
    path = os.path.realpath(os.path.join(base, relative))
    if not path.startswith(base + os.sep):
        return None
    return path


def delete_file_from_storage(url):
    """Delete a previously uploaded file given its public URL. Silent no-op on any error."""
    if not url:
        return
    try:
        file_path = local_path_from_url(url)
        if file_path:
            for p in (file_path, thumb_name(file_path)):
                if os.path.isfile(p):
                    os.remove(p)
    except Exception as e:
        print("Delete file error:", str(e))

def upload_file_to_bunny(file, mainFolder, subFolder, fileName):
    """Store an upload and return its address, or None. A photo is stored smaller, with a small copy
    beside it (thumb_name); the address then ends in .jpg / .png whatever was uploaded."""
    if not file:
        return None
    try:
        from app.utils.upload_check import IMAGES, check_file
        extension = check_file(file, chat=mainFolder == "communication")
        subFolder = str(subFolder)   # some callers pass a record id
        shrunk = None
        if extension in IMAGES and mainFolder not in KEEP_ORIGINAL:
            shrunk = shrink_photo(file.stream.read())
            file.stream.seek(0)
        if shrunk and shrunk[0]:
            extension = shrunk[1]
        final_name = f"{fileName}.{extension}"

        media_base_path = os.getenv("MEDIA_BASE_PATH")
        media_base_url  = os.getenv("MEDIA_BASE_URL")
        if not media_base_path or not media_base_url:
            raise ValueError("MEDIA_BASE_PATH or MEDIA_BASE_URL not set in environment")

        # names may come from the user: never leave the folder this upload belongs to
        if "/" in final_name or "\\" in final_name or ".." in subFolder.split("/") or subFolder.startswith("/"):
            raise ValueError("Unsafe file or folder name")

        folder_path = os.path.join(media_base_path, mainFolder, subFolder)
        os.makedirs(folder_path, exist_ok=True)

        file_path = os.path.join(folder_path, final_name)
        if shrunk and shrunk[0]:
            with open(file_path, "wb") as f:
                f.write(shrunk[0])
        else:
            file.save(file_path)
        thumb_path = thumb_name(file_path)
        if shrunk:
            with open(thumb_path, "wb") as f:
                f.write(shrunk[2])
        elif os.path.isfile(thumb_path):          # of an older file with this name
            os.remove(thumb_path)

        return f"{https_url(media_base_url)}/{mainFolder}/{subFolder}/{final_name}"

    except Exception as e:
        print("Upload Error:", str(e))
        return None