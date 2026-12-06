"""A user's access token, and whether an account may hold one.

Minted at sign-in (:mod:`.signin`); read back on every request by
:mod:`app.auth`, which turns it into the session it names.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime

import jwt
from jwt.exceptions import InvalidTokenError

from app.models.user import User, UserStatus
from config import settings


def is_user_active(user: User) -> bool:
    """Whether the account may sign in and hold a session right now.

    Checked at sign-in *and* on every authenticated request, so a flip to
    ``DISABLED`` / ``SUSPENDED`` takes effect on the next call. What a
    refusal looks like is the caller's: sign-in says it plainly (the
    provider has just vouched for the caller), a request with a token gets
    the same opaque 401 as a bad one.
    """
    return user.status is UserStatus.ACTIVE


@dataclass(frozen=True)
class AccessTokenClaims:
    """What an access token says: the user, and the session it names."""

    username: str
    session_id: uuid.UUID


def read_access_token(token: str) -> AccessTokenClaims:
    """The claims of a user access token this server signed and that has not
    expired — checked against nothing else, so not yet a signed-in user
    (:mod:`app.auth` checks the session row).

    Raises ``InvalidTokenError`` for anything else, a scoped token included:
    share-view and staff tokens carry a ``scope`` and name no user.
    """
    payload = jwt.decode(token, settings.secret_key, algorithms=[settings.algorithm])
    username, sid = payload.get("sub"), payload.get("sid")
    if "scope" in payload or not isinstance(username, str) or not isinstance(sid, str):
        raise InvalidTokenError("not a user access token")
    try:
        return AccessTokenClaims(username=username, session_id=uuid.UUID(sid))
    except ValueError as error:
        raise InvalidTokenError("malformed session id") from error


def create_access_token(*, username: str, session_id: uuid.UUID, expires_at: datetime) -> str:
    """The token naming ``session_id``, which expires with it.

    It is a claim about the session row, not a credential in itself:
    :mod:`app.auth` honours it only while that row is live.
    """
    claims = {"sub": username, "sid": str(session_id), "exp": expires_at}
    return jwt.encode(claims, settings.secret_key, algorithm=settings.algorithm)
