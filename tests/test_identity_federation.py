"""Resolving an external identity to its local account."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy.exc import IntegrityError

from app.services.identity import federation
from app.services.identity.provider import ExternalIdentity

_IDENTITY = ExternalIdentity(
    provider="meeting",
    issuer="https://meeting.test",
    subject="42",
    email="a@example.com",
    display_name="A",
)


class _Db:
    """A session whose savepoint records whether it was rolled back."""

    def __init__(self) -> None:
        self.savepoint_rolled_back = False
        self.rollback = AsyncMock()
        self.add = MagicMock()

    @asynccontextmanager
    async def begin_nested(self):
        try:
            yield
        except BaseException:
            self.savepoint_rolled_back = True
            raise


async def test_losing_the_first_sign_in_race_keeps_the_callers_transaction(monkeypatch) -> None:
    winner = (SimpleNamespace(id=1), SimpleNamespace(id=7, email=None))
    monkeypatch.setattr(federation, "_find", AsyncMock(side_effect=[None, winner]))
    monkeypatch.setattr(
        federation,
        "provision_user",
        AsyncMock(side_effect=IntegrityError("insert", {}, Exception("duplicate"))),
    )
    db = _Db()

    user, link, created = await federation.resolve_user(db, _IDENTITY)

    assert (link, user, created) == (*winner, False)
    assert db.savepoint_rolled_back
    db.rollback.assert_not_awaited()
