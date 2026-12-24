import os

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
        media_base_path = os.getenv("MEDIA_BASE_PATH")
        media_base_url  = os.getenv("MEDIA_BASE_URL")
        if not media_base_path or not media_base_url:
            return
        if url.startswith(media_base_url):
            relative  = url[len(media_base_url):].lstrip("/")
            file_path = os.path.join(media_base_path, relative)
            if os.path.isfile(file_path):
                os.remove(file_path)
    except Exception as e:
        print("Delete file error:", str(e))

def upload_file_to_bunny(file, mainFolder, subFolder, fileName):
    if not file:
        return None
    try:
        from app.utils.upload_check import check_file
        extension = check_file(file, chat=mainFolder == "communication")
        subFolder = str(subFolder)   # some callers pass a record id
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
        file.save(file_path)

        return f"{media_base_url}/{mainFolder}/{subFolder}/{final_name}"

    except Exception as e:
        print("Upload Error:", str(e))
        return None