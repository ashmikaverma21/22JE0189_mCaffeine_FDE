"""One error type for every rule the server enforces.

Raising AppError(403, "...") anywhere ends the request with that status and a friendly message.
API routes get JSON; browser pages get a simple error page (see main.py).
"""


class AppError(Exception):
    def __init__(self, status: int, message: str, extra: dict | None = None):
        super().__init__(message)
        self.status = status
        self.message = message
        self.extra = extra or {}


def unauthorized(msg: str = "Please log in.") -> AppError:
    return AppError(401, msg)


def forbidden(msg: str) -> AppError:
    return AppError(403, msg)


def not_found(msg: str = "PO not found.") -> AppError:
    return AppError(404, msg)


def conflict(msg: str, extra: dict | None = None) -> AppError:
    return AppError(409, msg, extra)


def bad_request(msg: str, extra: dict | None = None) -> AppError:
    return AppError(400, msg, extra)
