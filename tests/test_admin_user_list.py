"""The user directory's rows and its sort.

The rows are read off a fake result set — the endpoint's own stitching
is the subject. The sort is read off the **compiled SQL**, since a fake
would agree with any ``ORDER BY``.

asyncio_mode = "auto" (see pyproject.toml), so no ``@pytest.mark.asyncio``.
"""

from datetime import UTC, datetime
from typing import NamedTuple

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from app.api.admin import user as admin_user
from app.api.dependencies import get_db
from app.auth import authenticate_and_get_staff
from app.exception_handlers import install_error_handlers
from app.models.staff import Staff, StaffStatus
from app.models.user import User, UserStatus

_NOW = datetime(2026, 1, 1, tzinfo=UTC)


def _user(user_id: int) -> User:
    user = User(
        id=user_id,
        username=f"hkgai_{user_id}",
        name=f"User {user_id}",
        email=f"u{user_id}@example.com",
        status=UserStatus.ACTIVE,
        credit_balance=0,
        can_create_teams=False,
    )
    user.created_at = _NOW
    user.last_login_at = None
    return user


class _TokenRow(NamedTuple):
    """Shaped like the grouped query's ``Row``: read by label."""

    user_id: int
    total_tokens: int


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return self._rows


class _Db:
    """Serves the endpoint's call order — the count, the page of
    ``(user, invite_code)``, the token totals — and records each
    statement."""

    def __init__(self, page: list | None = None, token_rows: list | None = None) -> None:
        self.statements: list = []
        self._total = len(page or [])
        self._results = [_Rows(page or []), _Rows(token_rows or [])]

    async def scalar(self, statement):
        self.statements.append(statement)
        return self._total

    async def execute(self, statement):
        self.statements.append(statement)
        return self._results.pop(0)


def _client(db: _Db) -> TestClient:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(admin_user.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[authenticate_and_get_staff] = lambda: Staff(
        id=7,
        username="alice",
        password_hash="x",
        name="Alice",
        status=StaffStatus.ACTIVE,
        token_version=0,
    )
    return TestClient(app)


def _get(db: _Db, query: str = "") -> dict:
    response = _client(db).get(f"/users{query}")
    assert response.status_code == 200, response.text
    return response.json()


def _order_by(query: str) -> str:
    db = _Db()
    _get(db, query)
    sql = " ".join(str(db.statements[1].compile(dialect=postgresql.dialect())).split())
    return sql[sql.index("ORDER BY") : sql.index("LIMIT")].strip()


def test_invite_code_and_tokens_land_on_each_row() -> None:
    db = _Db([(_user(1), "7KFUB8"), (_user(2), None)], [_TokenRow(1, 120_000)])

    invited, direct = _get(db)["items"]

    assert (invited["invite_code"], invited["total_tokens"]) == ("7KFUB8", 120_000)
    # Registered without a code and never ran a turn: both still render.
    assert (direct["invite_code"], direct["total_tokens"]) == (None, 0)


def test_the_default_order_is_newest_first() -> None:
    assert _order_by("") == 'ORDER BY "user".created_at DESC NULLS LAST, "user".id DESC'


def test_last_login_sorts_with_never_signed_in_last_either_way() -> None:
    assert _order_by("?sort=last_login_at&order=asc") == (
        'ORDER BY "user".last_login_at ASC NULLS LAST, "user".id DESC'
    )
    assert _order_by("?sort=last_login_at&order=desc") == (
        'ORDER BY "user".last_login_at DESC NULLS LAST, "user".id DESC'
    )


def test_an_unknown_sort_is_refused() -> None:
    assert _client(_Db()).get("/users?sort=balance").status_code == 422
