"""Resolving an external identity to its local account."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from sqlalchemy import create_engine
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


async def test_registered_email_requires_a_local_link_to_this_deployment() -> None:
    # Run the real query without a provider, a Postgres server or an async SQLite driver.
    with create_engine("sqlite://").connect() as conn:
        conn.exec_driver_sql("CREATE TABLE user (id INTEGER PRIMARY KEY, email TEXT)")
        conn.exec_driver_sql(
            "CREATE TABLE user_identity (user_id INTEGER, provider TEXT, issuer TEXT)"
        )
        conn.exec_driver_sql(
            "INSERT INTO user VALUES (?, ?)",
            [(1, " A@Example.com "), (2, "legacy@example.com"), (3, None)],
        )
        conn.exec_driver_sql(
            "INSERT INTO user_identity VALUES (?, ?, ?)",
            [(1, "meeting", "https://meeting.test"), (3, "meeting", "https://meeting.test")],
        )
        db = AsyncMock()
        db.scalar.side_effect = conn.scalar

        async def registered(
            email: str, provider: str = "meeting", issuer: str = "https://meeting.test"
        ) -> bool:
            return await federation.is_registered_email(
                db, email=email, provider=provider, issuer=issuer
            )

        assert await registered(" a@EXAMPLE.COM ")
        assert not await registered("a@example.com", issuer="https://other.test")
        assert not await registered("a@example.com", provider="other")
        assert not await registered("legacy@example.com")
        assert not await registered("new@example.com")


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
