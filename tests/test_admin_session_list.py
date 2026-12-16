"""The session list carries usage and how each session ended, names no
owner and no title, and opens nothing.

asyncio_mode = "auto" (see pyproject.toml), so no ``@pytest.mark.asyncio``.
"""

import uuid
from datetime import UTC, datetime
from typing import NamedTuple

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.admin import session as admin_session
from app.api.dependencies import get_db
from app.auth import authenticate_and_get_staff
from app.exception_handlers import install_error_handlers
from app.models.session import AgentType, Session, SessionStatus, Tier
from app.models.session_turn import TerminationReason
from app.models.staff import Staff, StaffStatus

_NOW = datetime(2026, 1, 1, tzinfo=UTC)
_BUSY = uuid.UUID("11111111-1111-1111-1111-111111111111")
_FRESH = uuid.UUID("22222222-2222-2222-2222-222222222222")


def _session(session_id: uuid.UUID) -> Session:
    session = Session(
        id=session_id,
        user_id=42,
        title="调研报告",
        model_id="qwen-main",
        tier=Tier.STANDARD,
        thinking_effort="high",
        agent_type=AgentType.FULL,
        status=SessionStatus.COMPLETE,
    )
    session.created_at = session.updated_at = _NOW
    session.deleted_at = None
    return session


def _row(session_id: uuid.UUID, reason: TerminationReason | None) -> tuple:
    return (_session(session_id), reason, "陈一", "chen@example.com")


class _TurnRow(NamedTuple):
    """Shaped like the ``Row`` the grouped query returns: the service
    reads it by label, so a bare tuple would not exercise the same
    code."""

    session_id: uuid.UUID
    turn_count: int
    total_tokens: int


class _Rows:
    def __init__(self, rows: list) -> None:
        self._rows = rows

    def all(self) -> list:
        return self._rows


class _FakeDb:
    """Serves the endpoint's fixed call order: the count, the page of
    ``(session, last_termination_reason, owner name, owner email)``, then
    the grouped turn aggregate."""

    def __init__(self, page: list, turn_rows: list) -> None:
        self._total = len(page)
        self._results = [_Rows(page), _Rows(turn_rows)]

    async def scalar(self, _stmt):
        return self._total

    async def execute(self, _stmt):
        return self._results.pop(0)


def _items(db: _FakeDb) -> list:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(admin_session.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[authenticate_and_get_staff] = lambda: Staff(
        id=7,
        username="alice",
        password_hash="x",
        name="Alice",
        status=StaffStatus.ACTIVE,
        token_version=0,
    )
    return TestClient(app).get("/sessions").json()["items"]


def test_usage_lands_on_each_row() -> None:
    """Turns and tokens come from the grouped ``session_turn`` query."""
    db = _FakeDb(
        [_row(_BUSY, TerminationReason.COMPLETED), _row(_FRESH, None)],
        [_TurnRow(_BUSY, 3, 120_000)],
    )

    busy, fresh = _items(db)

    assert (busy["turn_count"], busy["total_tokens"]) == (3, 120_000)
    # A session with no turns is absent from the aggregate; the row still
    # renders, as zeros rather than nulls.
    assert (fresh["turn_count"], fresh["total_tokens"]) == (0, 0)


def test_a_failed_row_says_which_failure() -> None:
    """The latest turn's reason rides on the row, so 已失败 is never the
    whole answer."""
    db = _FakeDb([_row(_BUSY, TerminationReason.MODEL_ERROR)], [])

    (row,) = _items(db)

    assert row["last_termination_reason"] == "model_error"


def test_the_row_names_its_owner_but_carries_no_conversation() -> None:
    """The owner is named as the user directory names an account, name over
    email. What the conversation was about stays out, and it is the only
    session surface on this side — so it must not grow a title or a content
    field by way of a reused schema. The title is the model's summary of the
    user's first message."""
    (row,) = _items(_FakeDb([_row(_BUSY, None)], []))

    assert (row["user_id"], row["user_name"], row["user_email"]) == (
        42,
        "陈一",
        "chen@example.com",
    )
    assert set(row) == {
        "id",
        "user_id",
        "user_name",
        "user_email",
        "status",
        "last_termination_reason",
        "turn_count",
        "total_tokens",
        "created_at",
        "updated_at",
        "deleted_at",
    }


def test_the_module_exposes_one_route_and_no_session_detail() -> None:
    """A conversation is not readable here. A second route arriving by
    habit — ``/sessions/{session_id}`` above all — is the regression this
    guards."""
    assert [(route.path, sorted(route.methods)) for route in admin_session.router.routes] == [
        ("/sessions", ["GET"])
    ]
