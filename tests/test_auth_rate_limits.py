"""The sign-in and account endpoints' limits, through the real decorators.

Each endpoint counts twice: per account (the email the request names) and,
wider, per address — the bound on one address working through many
accounts, which the global floor cannot be: slowapi's middleware skips every
route with a limit of its own. Driven through a real app and router, so a
limit that is declared but never applied fails here. Counted in memory, never
in the deployment's Redis.
"""

from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from limits import parse_many
from limits.storage import MemoryStorage
from limits.strategies import FixedWindowRateLimiter

from app.api.dependencies import get_db, get_identity_provider
from app.api.public import auth as public_auth
from app.errors import InvalidCredentialsError
from app.exception_handlers import install_error_handlers
from app.rate_limit import limiter
from config import settings


def _per_minute(limits: str) -> int:
    return next(limit.amount for limit in parse_many(limits) if limit.get_expiry() == 60)


@pytest.fixture
def client(monkeypatch) -> TestClient:
    # slowapi has no public way to change its storage: its own attributes,
    # set as its constructor sets them, and the Redis fallback cleared.
    storage = MemoryStorage()
    monkeypatch.setattr(limiter, "enabled", True)
    monkeypatch.setattr(limiter, "_storage", storage)
    monkeypatch.setattr(limiter, "_limiter", FixedWindowRateLimiter(storage))
    monkeypatch.setattr(limiter, "_storage_dead", False)
    # Every attempt answered as it would be, short of the limit.
    monkeypatch.setattr(
        public_auth, "sign_in", AsyncMock(side_effect=InvalidCredentialsError("no"))
    )
    monkeypatch.setattr(public_auth, "_check_invite", AsyncMock())
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(public_auth.router)
    app.dependency_overrides[get_db] = lambda: AsyncMock()
    app.dependency_overrides[get_identity_provider] = lambda: MagicMock(
        send_verification_code=AsyncMock(), register=AsyncMock(), reset_password=AsyncMock()
    )
    return TestClient(app)


def _sign_in(client: TestClient, account: str) -> int:
    response = client.post("/auth/access-tokens", data={"username": account, "password": "wrong"})
    return response.status_code


# Each route that sends mail or writes an account at Meeting, with a valid
# body for ``email``.
_ACCOUNT_REQUESTS = {
    "/auth/verification-codes": lambda email: {"email": email, "purpose": "recover"},
    "/users": lambda email: {
        "email": email,
        "password": "Pw1!pw1!",
        "code": "123456",
        "name": "A",
        "invite_code": "ABCD2345",
    },
    "/auth/password-resets": lambda email: {
        "email": email,
        "password": "Pw1!pw1!",
        "code": "123456",
    },
}


def test_one_account_is_limited_without_limiting_the_others(client) -> None:
    allowed = _per_minute(settings.rate_limit_login)

    answers = [_sign_in(client, "a@example.com") for _ in range(allowed + 1)]

    assert answers == [401] * allowed + [429]
    # Another account from the same address is still answered.
    assert _sign_in(client, "b@example.com") == 401


def test_one_address_is_limited_across_the_accounts_it_tries(client) -> None:
    allowed = _per_minute(settings.rate_limit_login_per_address)

    answers = [_sign_in(client, f"user{n}@example.com") for n in range(allowed + 1)]

    assert answers == [401] * allowed + [429]


@pytest.mark.parametrize("path", list(_ACCOUNT_REQUESTS))
def test_one_address_is_limited_across_the_emails_it_names(client, path) -> None:
    allowed = _per_minute(settings.rate_limit_account_request_per_address)
    body = _ACCOUNT_REQUESTS[path]

    answers = [
        client.post(path, json=body(f"user{n}@example.com")).status_code for n in range(allowed + 1)
    ]

    assert 429 not in answers[:-1]
    assert answers[-1] == 429
