"""The console home's snapshot row, over HTTP.

The two figures behind it that are new to the wire — the account total
on ``/stats/users`` and the conversation count on ``/stats/sessions`` —
and the one window value that makes "today" possible: ``days=1`` has to
reach the service as one day, not be clamped to the default like any
other unoffered integer. Nothing else in the suite exercises these
endpoints over HTTP.

asyncio_mode = "auto" (see pyproject.toml), so no ``@pytest.mark.asyncio``.
"""

from datetime import UTC, date, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.admin import stats as admin_stats
from app.api.dependencies import get_db
from app.auth import authenticate_and_get_staff
from app.common.business_time import window_start
from app.exception_handlers import install_error_handlers
from app.models.session_turn import TerminationReason
from app.models.staff import Staff, StaffStatus
from app.services.session.stats import (
    DailyTokens,
    DailyTurnOutcomes,
    ModelLatency,
    ModelTokens,
    NewUserRetention,
    StopReasonCount,
    TokenRankOrder,
    TurnLatency,
    UserTokenUsage,
)
from app.services.user.stats import (
    DailyRegistrations,
    InviteCodeRegistrations,
    count_registered_between,
)


def _client() -> TestClient:
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(admin_stats.router)
    app.dependency_overrides[get_db] = lambda: None
    app.dependency_overrides[authenticate_and_get_staff] = lambda: Staff(
        id=7,
        username="alice",
        password_hash="x",
        name="Alice",
        status=StaffStatus.ACTIVE,
        token_version=0,
    )
    return TestClient(app)


@pytest.fixture
def session_calls(monkeypatch) -> list[datetime]:
    calls: list[datetime] = []

    async def fake(db, *, since):
        calls.append(since)
        return 12, 5

    monkeypatch.setattr(admin_stats.session_service, "count_opened_since", fake)
    return calls


@pytest.fixture
def user_counts(monkeypatch) -> list[object]:
    calls: list[object] = []

    async def registered(db, *, since):
        calls.append("registered")
        return 3

    async def previous(db, *, since, until):
        calls.append(("previous", since, until))
        return 2

    async def daily(db, *, since, days):
        calls.append("daily")
        return [
            DailyRegistrations(date(2026, 12, 13), 1, 0),
            DailyRegistrations(date(2026, 12, 14), 2, 2),
        ]

    async def total(db):
        calls.append("total")
        return 156

    async def by_code(db, *, since):
        calls.append("by_code")
        return [
            InviteCodeRegistrations("7KFUB8", 2),
            InviteCodeRegistrations(None, 1),
        ]

    monkeypatch.setattr(admin_stats.user_service, "count_registered_since", registered)
    monkeypatch.setattr(admin_stats.user_service, "count_registered_between", previous)
    monkeypatch.setattr(admin_stats.user_service, "daily_registered", daily)
    monkeypatch.setattr(admin_stats.user_service, "count_all", total)
    monkeypatch.setattr(admin_stats.user_service, "registered_by_invite_code", by_code)
    return calls


def test_the_session_count_echoes_its_window(session_calls) -> None:
    body = _client().get("/stats/sessions?days=30").json()

    assert body == {"days": 30, "sessions": 12, "users": 5}
    assert len(session_calls) == 1


def test_one_day_is_today_not_the_default(session_calls) -> None:
    """The snapshot tiles ask ``days=1``. Before it was offered, the clamp
    turned that into 30 days without saying so — a "today" tile showing a
    month. The resolved window is echoed, so the body proves it as well
    as the service call does."""
    body = _client().get("/stats/sessions?days=1").json()

    assert body["days"] == 1
    # Aligned to the start of the business day, not now-minus-24h: the
    # bound the endpoint passed is the one ``window_start(1)`` computes.
    # Exact, not approximate — both are the same midnight unless the test
    # itself runs across one.
    assert session_calls[0] == window_start(1)


def test_an_unoffered_window_still_falls_back(session_calls) -> None:
    # Offering 1 must not have widened the set to "any integer".
    assert _client().get("/stats/sessions?days=2").json()["days"] == 30


def test_the_user_stats_carry_the_total_beside_the_flow(user_counts) -> None:
    body = _client().get("/stats/users?days=7").json()

    assert body == {
        "days": 7,
        "new_users": 3,
        "previous_new_users": 2,
        "daily": [
            {"day": "2026-12-13", "count": 1, "invited": 0},
            {"day": "2026-12-14", "count": 2, "invited": 2},
        ],
        "total_users": 156,
        "by_invite_code": [
            {"code": "7KFUB8", "users": 2},
            {"code": None, "users": 1},
        ],
    }
    # The window before is as long as this one and ends where it starts.
    previous = ("previous", window_start(14), window_start(7))
    assert user_counts == ["registered", previous, "daily", "total", "by_code"]


class _Scalars:
    """A session whose ``scalar`` answers from a list, in order."""

    def __init__(self, *answers: object) -> None:
        self.answers = list(answers)

    async def scalar(self, statement: object) -> object:
        return self.answers.pop(0)


async def test_no_previous_count_before_history_reaches_back() -> None:
    since, until = window_start(60), window_start(30)
    younger = _Scalars(until)

    assert await count_registered_between(younger, since=since, until=until) is None  # type: ignore[arg-type]
    assert younger.answers == []


async def test_the_previous_count_once_history_covers_the_window() -> None:
    since, until = window_start(60), window_start(30)
    covered = _Scalars(since, 4)

    assert await count_registered_between(covered, since=since, until=until) == 4  # type: ignore[arg-type]


def test_active_users_carry_the_daily_series(monkeypatch) -> None:
    async def total(db, *, since):
        return 4

    async def daily(db, *, since, days):
        return [(date(2026, 12, 14), 4)]

    monkeypatch.setattr(admin_stats.session_service, "count_active_since", total)
    monkeypatch.setattr(admin_stats.session_service, "daily_active_users", daily)

    body = _client().get("/stats/active-users?days=7").json()

    assert body == {"days": 7, "active_users": 4, "daily": [{"day": "2026-12-14", "count": 4}]}


def test_token_stats_carry_the_daily_series_and_model_split(monkeypatch) -> None:
    async def totals(db, *, since):
        return 100, 20

    async def daily(db, *, since, days):
        return [DailyTokens(date(2026, 12, 14), 100, 20)]

    async def by_model(db, *, since):
        return [ModelTokens("HKGAI-V3", 120)]

    monkeypatch.setattr(admin_stats.session_service, "count_tokens_since", totals)
    monkeypatch.setattr(admin_stats.session_service, "daily_tokens", daily)
    monkeypatch.setattr(admin_stats.session_service, "tokens_by_model", by_model)

    body = _client().get("/stats/tokens?days=30").json()

    assert body == {
        "days": 30,
        "input_tokens": 100,
        "output_tokens": 20,
        "daily": [{"day": "2026-12-14", "input_tokens": 100, "output_tokens": 20}],
        "by_model": [{"model_id": "HKGAI-V3", "tokens": 120}],
    }


def test_the_token_ranking_passes_its_order_and_limit(monkeypatch) -> None:
    seen: dict[str, object] = {}

    async def ranking(db, *, since, limit, order):
        seen.update(limit=limit, order=order)
        return [
            UserTokenUsage(
                user_id=1,
                name="Alice",
                email="alice@example.com",
                input_tokens=10,
                output_tokens=5,
                turns=2,
                last_active_at=datetime(2026, 12, 14, 8, tzinfo=UTC),
            )
        ]

    monkeypatch.setattr(admin_stats.session_service, "user_token_usage", ranking)

    body = _client().get("/stats/user-tokens?days=30&order=recent&limit=10").json()

    assert seen == {"limit": 10, "order": TokenRankOrder.RECENT}
    assert body[0]["input_tokens"] == 10
    assert body[0]["turns"] == 2
    assert _client().get("/stats/user-tokens?days=30&order=spend").status_code == 422


def test_turn_stats_sum_the_daily_series_and_list_reasons(monkeypatch) -> None:
    async def daily(db, *, since, days):
        return [
            DailyTurnOutcomes(date(2026, 12, 13), 5, 1, 0),
            DailyTurnOutcomes(date(2026, 12, 14), 3, 0, 2),
        ]

    async def reasons(db, *, since):
        return [StopReasonCount(TerminationReason.TIMEOUT, 2), StopReasonCount(None, 1)]

    monkeypatch.setattr(admin_stats.session_service, "daily_turn_outcomes", daily)
    monkeypatch.setattr(admin_stats.session_service, "turn_stop_reasons", reasons)

    body = _client().get("/stats/turns?days=7").json()

    assert (body["completed"], body["cancelled"], body["failed"]) == (8, 1, 2)
    assert body["daily"][1] == {"day": "2026-12-14", "completed": 3, "cancelled": 0, "failed": 2}
    assert body["by_reason"] == [{"reason": "timeout", "turns": 2}, {"reason": None, "turns": 1}]


def test_turn_latency_reports_overall_and_per_model(monkeypatch) -> None:
    async def overall(db, *, since):
        return TurnLatency(3, 12.5, 40.0)

    async def by_model(db, *, since):
        return [ModelLatency("HKGAI-V3", 3, 12.5, 40.0)]

    monkeypatch.setattr(admin_stats.session_service, "turn_latency", overall)
    monkeypatch.setattr(admin_stats.session_service, "turn_latency_by_model", by_model)

    body = _client().get("/stats/turn-latency?days=30").json()

    assert body == {
        "days": 30,
        "turns": 3,
        "p50_seconds": 12.5,
        "p95_seconds": 40.0,
        "by_model": [
            {"model_id": "HKGAI-V3", "turns": 3, "p50_seconds": 12.5, "p95_seconds": 40.0}
        ],
    }


def test_retention_reports_the_cohort(monkeypatch) -> None:
    async def retention(db, *, since):
        return NewUserRetention(10, 6, 3)

    monkeypatch.setattr(admin_stats.session_service, "new_user_retention", retention)

    body = _client().get("/stats/retention?days=30").json()

    assert body == {"days": 30, "cohort_users": 10, "activated_users": 6, "retained_users": 3}
