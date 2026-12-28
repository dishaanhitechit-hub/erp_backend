from functools import wraps

from flask_jwt_extended import verify_jwt_in_request

from app.modules.hr.access import holds, in_hr
from app.response import res


def page_permission(
        page_code,
        action,
        hr=False
):
    """`page_code` may be a tuple of codes: holding the action on any one is enough.
    hr=True: only from an HR login (app/modules/hr/access.py); HR-only pages need one anyway."""
    codes=(page_code,) if isinstance(page_code, str) else tuple(page_code)

    def decorator(fn):

        @wraps(fn)

        def wrapper(
                *args,
                **kwargs
        ):

            verify_jwt_in_request()

            if (hr and not in_hr()) or not any(
                holds(code, action)
                for code in codes
            ):

                return res(
                    "Access denied",
                    [],
                    403
                )

            return fn(
                *args,
                **kwargs
            )

        return wrapper

    return decorator