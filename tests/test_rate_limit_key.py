"""Unit tests for the rate-limit key function.

Two layers:

- :func:`_rate_limit_key` — the public key. Authenticated requests key on
  their principal (``user:{username}``, ``staff:{id}``), and so does a
  request carrying a valid access token before any dependency has run (the
  global floor); sign-in and account requests key on the account they name
  (``account:{email}``). All are NAT-immune; anonymous ones fall back to
  ``ip:{addr}``.
- :func:`_client_ip` — the IP fallback. Its ``X-Forwarded-For`` handling
  is security-relevant: trusting XFF when not behind a proxy lets a client
  spoof the key, so the default must be the socket peer.
"""

import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from fastapi.security import OAuth2PasswordRequestForm

from app import rate_limit
from app.api.public import auth as public_auth
from app.auth import create_share_view_token
from app.schemas.auth import PasswordResetRequest, RegisterRequest, VerificationCodeRequest
from app.services.identity.tokens import create_access_token


class _FakeClient:
    def __init__(self, host: str) -> None:
        self.host = host


class _FakeState:
    """Stand-in for ``request.state``; the principal is absent unless set."""


class _FakeRequest:
    def __init__(self, peer: str, headers: dict | None = None) -> None:
        self.client = _FakeClient(peer)
        self.headers = headers or {}
        self.state = _FakeState()


# --- _rate_limit_key: principal when authenticated, else IP ------------


def test_keys_on_user_when_authenticated() -> None:
    req = _FakeRequest("10.0.0.1")
    rate_limit.set_rate_limit_principal(req, "user", 42)

    assert rate_limit._rate_limit_key(req) == "user:42"


def test_keys_on_staff_for_console_operators() -> None:
    # The console's operators live in their own id space. Namespacing is
    # what keeps staff 42 and customer 42 out of the same Redis bucket.
    req = _FakeRequest("10.0.0.1")
    rate_limit.set_rate_limit_principal(req, "staff", 42)

    assert rate_limit._rate_limit_key(req) == "staff:42"


def test_authenticated_user_takes_precedence_over_ip(monkeypatch) -> None:
    # Even with a trusted proxy header present, an authenticated request
    # keys on the principal — its IP never enters the bucket name.
    monkeypatch.setattr(rate_limit.settings, "trust_proxy_headers", True)
    req = _FakeRequest("10.0.0.1", {"x-forwarded-for": "1.2.3.4"})
    rate_limit.set_rate_limit_principal(req, "user", 42)

    assert rate_limit._rate_limit_key(req) == "user:42"


def test_the_principal_is_namespaced_exactly_once() -> None:
    # The kind is applied here and nowhere else. A caller pre-formatting
    # its own key is how one ends up prefixed twice (``user:staff:7``).
    req = _FakeRequest("10.0.0.1")
    rate_limit.set_rate_limit_principal(req, "staff", 7)

    assert rate_limit._rate_limit_key(req).count(":") == 1


def test_sign_in_attempts_count_against_the_account_not_the_address() -> None:
    # A school signing its pupils in from behind one address must not
    # share one bucket; one account's guesses still share theirs, however
    # the address is written.
    first, second, again = (_FakeRequest("10.0.0.1") for _ in range(3))

    public_auth._sign_in_form(first, OAuth2PasswordRequestForm(username="a@x.com", password="p"))
    public_auth._sign_in_form(second, OAuth2PasswordRequestForm(username="b@x.com", password="p"))
    public_auth._sign_in_form(again, OAuth2PasswordRequestForm(username=" A@X.com", password="p"))

    keys = [rate_limit._rate_limit_key(request) for request in (first, second, again)]
    assert keys == ["account:a@x.com", "account:b@x.com", "account:a@x.com"]


def test_account_requests_count_against_the_email_they_name() -> None:
    requests = [_FakeRequest("10.0.0.1") for _ in range(3)]

    public_auth._code_request(
        requests[0], VerificationCodeRequest(email="a@x.com", purpose="recover")
    )
    public_auth._registration(
        requests[1],
        RegisterRequest(
            email="a@x.com", password="Pw1!pw1!", code="123456", name="A", invite_code="C"
        ),
    )
    public_auth._password_reset(
        requests[2], PasswordResetRequest(email="a@x.com", password="Pw1!pw1!", code="123456")
    )

    assert {rate_limit._rate_limit_key(request) for request in requests} == {"account:a@x.com"}


def _bearer(token: str) -> dict:
    return {"authorization": f"Bearer {token}"}


def _user_token(username: str = "axon_7", *, expires_in: timedelta = timedelta(hours=1)) -> str:
    return create_access_token(
        username=username, session_id=uuid.uuid4(), expires_at=datetime.now(UTC) + expires_in
    )


def test_before_authentication_keys_on_the_user_the_token_was_signed_for() -> None:
    # The middleware's floor runs before any dependency has stamped a
    # principal; it reads the user from the token, so an office behind one
    # address does not share it.
    req = _FakeRequest("10.0.0.1", _bearer(_user_token("axon_7")))

    assert rate_limit._rate_limit_key(req) == "user:axon_7"


def test_the_token_and_the_authenticated_user_count_the_same_user() -> None:
    from_token = _FakeRequest("10.0.0.1", _bearer(_user_token("axon_7")))
    authenticated = _FakeRequest("10.0.0.1")
    rate_limit.set_rate_limit_principal(authenticated, "user", "axon_7")

    assert rate_limit._rate_limit_key(from_token) == rate_limit._rate_limit_key(authenticated)


@pytest.mark.parametrize(
    "headers",
    [
        {"authorization": "Bearer not-a-token"},
        _bearer(_user_token(expires_in=timedelta(seconds=-1))),
        # Signed by someone else: a forged token must not buy its own bucket.
        _bearer(jwt.encode({"sub": "axon_7", "sid": str(uuid.uuid4())}, "k" * 32)),
        # A share-view token names no user.
        _bearer(create_share_view_token("share-token")[0]),
        {"authorization": "Basic dXNlcjpwYXNz"},
    ],
)
def test_a_request_without_a_valid_user_token_keys_on_its_address(monkeypatch, headers) -> None:
    monkeypatch.setattr(rate_limit.settings, "trust_proxy_headers", False)
    req = _FakeRequest("10.0.0.1", headers)

    assert rate_limit._rate_limit_key(req) == "ip:10.0.0.1"


def test_keys_on_ip_when_anonymous(monkeypatch) -> None:
    monkeypatch.setattr(rate_limit.settings, "trust_proxy_headers", False)
    req = _FakeRequest("10.0.0.1")
    assert rate_limit._rate_limit_key(req) == "ip:10.0.0.1"


# --- _client_ip: the IP fallback's proxy-header handling ---------------


def test_uses_socket_peer_by_default(monkeypatch) -> None:
    monkeypatch.setattr(rate_limit.settings, "trust_proxy_headers", False)
    req = _FakeRequest("10.0.0.1", {"x-forwarded-for": "1.2.3.4"})

    # XFF is ignored when proxy headers aren't trusted — no spoofing.
    assert rate_limit._client_ip(req) == "10.0.0.1"


def test_uses_first_xff_hop_when_trusted(monkeypatch) -> None:
    monkeypatch.setattr(rate_limit.settings, "trust_proxy_headers", True)
    req = _FakeRequest("10.0.0.1", {"x-forwarded-for": "1.2.3.4, 10.0.0.1"})

    assert rate_limit._client_ip(req) == "1.2.3.4"


def test_falls_back_to_peer_when_trusted_but_no_xff(monkeypatch) -> None:
    monkeypatch.setattr(rate_limit.settings, "trust_proxy_headers", True)
    req = _FakeRequest("10.0.0.1", {})

    assert rate_limit._client_ip(req) == "10.0.0.1"
