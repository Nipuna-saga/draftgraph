"""Password hashing and signed session tokens for cookie-based auth.

Sessions are an httpOnly signed cookie holding a user id, not a JWT — the SPA
never needs to read or attach it itself (the browser does that automatically),
and it's immune to XSS token theft in a way a JS-readable token isn't. Signing
(not encryption) is enough: the token carries nothing but a user id, and
`itsdangerous` guarantees it wasn't forged or altered, not that it's secret.
"""

from __future__ import annotations

import bcrypt
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

SESSION_COOKIE_NAME = "session"
SESSION_MAX_AGE_SECONDS = 60 * 60 * 24 * 30  # 30 days
_SALT = "session"


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode(), bcrypt.gensalt()).decode()


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode(), password_hash.encode())


def create_session_token(user_id: str, secret: str) -> str:
    return URLSafeTimedSerializer(secret, salt=_SALT).dumps(user_id)


def verify_session_token(token: str, secret: str) -> str | None:
    """Returns the user id if `token` is a valid, unexpired session, else None."""
    try:
        return URLSafeTimedSerializer(secret, salt=_SALT).loads(
            token, max_age=SESSION_MAX_AGE_SECONDS
        )
    except (BadSignature, SignatureExpired):
        return None
