"""Login: bcrypt password check, signed JWT in an httpOnly cookie, and the current-user dependency.

Every API route that needs a user depends on `current_user`. No valid token -> 401.
"""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import Request

from app import db
from app.config import get_settings
from app.errors import forbidden, unauthorized

COOKIE_NAME = "po_session"
# Used when the username doesn't exist, so a wrong username takes as long as a wrong password.
_DUMMY_HASH = bcrypt.hashpw(b"not-a-real-password", bcrypt.gensalt(12))


@dataclass(frozen=True)
class User:
    id: int
    username: str
    full_name: str
    is_creator: bool
    is_approver: bool

    @property
    def roles(self) -> list[str]:
        return [r for r, on in (("Creator", self.is_creator), ("Approver", self.is_approver)) if on]


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt(12)).decode()


def authenticate(username: str, password: str) -> User | None:
    username = (username or "").strip().lower()
    with db.get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE username = %s", (username,)).fetchone()
    stored = row["password_hash"].encode() if row else _DUMMY_HASH
    ok = bcrypt.checkpw((password or "").encode(), stored)
    if not (row and ok):
        return None
    return _to_user(row)


def create_token(user: User) -> str:
    s = get_settings()
    now = datetime.now(timezone.utc)
    payload = {"sub": str(user.id), "usr": user.username, "iat": now,
               "exp": now + timedelta(minutes=s.jwt_expiry_minutes)}
    return jwt.encode(payload, s.jwt_secret, algorithm="HS256")


def _token_from_request(request: Request) -> str | None:
    # Browser: httpOnly cookie. curl/Postman: "Authorization: Bearer <token>".
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    return request.cookies.get(COOKIE_NAME)


def user_from_request(request: Request) -> User | None:
    token = _token_from_request(request)
    if not token:
        return None
    try:
        payload = jwt.decode(token, get_settings().jwt_secret, algorithms=["HS256"])
    except jwt.PyJWTError:
        return None
    # Re-load the user each request so a role change or removed user takes effect immediately.
    with db.get_conn() as conn:
        row = conn.execute("SELECT * FROM users WHERE id = %s", (int(payload["sub"]),)).fetchone()
    return _to_user(row) if row else None


def current_user(request: Request) -> User:
    """FastAPI dependency: the logged-in user, or 401."""
    user = user_from_request(request)
    if user is None:
        raise unauthorized("Please log in to continue.")
    return user


def require_approver(user: User) -> None:
    if not user.is_approver:
        raise forbidden("Only Approvers can approve or reject POs.")


def require_creator(user: User) -> None:
    if not user.is_creator:
        raise forbidden("Only Creators can create or edit POs.")


def _to_user(row) -> User:
    return User(id=row["id"], username=row["username"], full_name=row["full_name"],
                is_creator=row["is_creator"], is_approver=row["is_approver"])
