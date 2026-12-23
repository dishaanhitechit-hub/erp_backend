from functools import wraps

from flask_jwt_extended import (
    verify_jwt_in_request,
    get_jwt
)

from app.response import res


def page_permission(
        page_code,
        action
):
    """`page_code` may be a tuple of codes: holding the action on any one is enough."""
    codes=(page_code,) if isinstance(page_code, str) else tuple(page_code)

    def decorator(fn):

        @wraps(fn)

        def wrapper(
                *args,
                **kwargs
        ):

            verify_jwt_in_request()

            claims=get_jwt()

            permissions=claims.get(
                "permissions",
                {}
            )

            if not any(
                permissions.get(f"{code}.{action}", False)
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