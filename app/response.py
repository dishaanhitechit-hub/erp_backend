import gzip

from flask import request

_SMALL = 1000       # bytes: a shorter answer is sent as it is


def res(msg="", data=None, code=200):
    return {
        "message": msg,
        "data": data if data is not None else []
    }, code


def register_compression(app):
    """Send JSON compressed: a list of 400 KB travels as about 15 KB. Only to callers that ask for it
    (Accept-Encoding: gzip) - browsers and the phone app do, and unpack it by themselves."""

    @app.after_request
    def _compress(response):
        if (response.mimetype != "application/json" or response.direct_passthrough or response.is_streamed
                or "Content-Encoding" in response.headers or not request.accept_encodings["gzip"]):
            return response
        body = response.get_data()
        if len(body) >= _SMALL:
            response.set_data(gzip.compress(body, compresslevel=3, mtime=0))
            response.headers["Content-Encoding"] = "gzip"
        response.vary.add("Accept-Encoding")
        return response
