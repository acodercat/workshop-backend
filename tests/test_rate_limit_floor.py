"""The global floor, through the real middleware.

slowapi's middleware applies ``default_limits`` to every route without a
limit of its own, before any dependency has run. Counted per address, an
office behind one exit shared it; it reads the user from the access token
instead. Counted in memory, never in the deployment's Redis.
"""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from limits import parse_many
from slowapi.middleware import SlowAPIASGIMiddleware

from app.rate_limit import limiter
from app.services.identity.tokens import create_access_token
from config import settings


@pytest.fixture
def client(counted_in_memory) -> TestClient:
    app = FastAPI()
    app.state.limiter = limiter
    app.add_middleware(SlowAPIASGIMiddleware)

    @app.get("/undecorated")
    async def undecorated() -> dict:
        return {}

    return TestClient(app)


def _signed_in(username: str) -> dict:
    token = create_access_token(
        username=username,
        session_id=uuid.uuid4(),
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    return {"Authorization": f"Bearer {token}"}


def _allowed() -> int:
    return next(
        limit.amount
        for limit in parse_many(settings.rate_limit_default)
        if limit.get_expiry() == 60
    )


def test_users_behind_one_address_each_have_their_own_floor(client) -> None:
    first, second = _signed_in("axon_1"), _signed_in("axon_2")

    answers = [client.get("/undecorated", headers=first).status_code for _ in range(_allowed() + 1)]

    assert answers[-1] == 429
    assert 429 not in answers[:-1]
    assert client.get("/undecorated", headers=second).status_code == 200


def test_anonymous_requests_share_their_address_floor(client) -> None:
    answers = [client.get("/undecorated").status_code for _ in range(_allowed() + 1)]

    assert answers[-1] == 429
    assert client.get("/undecorated", headers=_signed_in("axon_1")).status_code == 200
