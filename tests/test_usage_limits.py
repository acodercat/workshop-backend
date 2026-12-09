"""Use is limited only while ``usage_limits_enabled`` is on."""

from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.dependencies import get_db
from app.api.public import session as session_api
from app.auth import authenticate_and_get_user
from app.errors import InsufficientCreditsError
from app.exception_handlers import install_error_handlers
from app.models.user import User
from app.rate_limit import limiter
from app.services.credits import reserve
from config import settings

_MODEL = next(iter(settings.credit_rates))


@pytest.fixture
def broke(monkeypatch: pytest.MonkeyPatch) -> AsyncMock:
    """A user with nothing left; returns the ledger write to inspect."""
    monkeypatch.setattr(reserve, "lock_user_balance", AsyncMock(return_value=0))
    ledger = AsyncMock()
    monkeypatch.setattr(reserve, "insert_ledger_and_bump_balance", ledger)
    return ledger


async def _reserve() -> Any:
    db = MagicMock()
    db.flush = AsyncMock()
    return await reserve.reserve_for_turn(
        db, user_id=1, session_id=uuid4(), turn_id=1, model_id=_MODEL
    )


async def test_without_limits_a_turn_runs_and_is_still_recorded(
    broke: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "usage_limits_enabled", False)
    reservation = await _reserve()
    assert reservation.reserved > 0
    broke.assert_awaited_once()


async def test_with_limits_a_turn_the_balance_cannot_cover_is_refused(
    broke: AsyncMock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "usage_limits_enabled", True)
    with pytest.raises(InsufficientCreditsError):
        await _reserve()
    broke.assert_not_awaited()


@pytest.mark.parametrize("limited", [False, True])
def test_the_upload_quota_is_checked_only_with_limits(
    limited: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "usage_limits_enabled", limited)
    monkeypatch.setattr(limiter, "enabled", False)
    quota = AsyncMock()
    monkeypatch.setattr(session_api, "assert_upload_quota", quota)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(session_api.router)
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    app.dependency_overrides[authenticate_and_get_user] = lambda: User(id=7)

    # Over the per-file cap, which stays either way: the answer comes
    # before any storage is asked for a URL.
    response = TestClient(app).post(
        "/sessions/upload-url",
        json={"filename": "big.zip", "size_bytes": settings.max_file_bytes + 1},
    )

    assert response.status_code == 413
    assert quota.await_count == (1 if limited else 0)
