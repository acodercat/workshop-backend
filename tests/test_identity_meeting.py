"""The Meeting integration, driven through a fake Meeting over ``httpx``.

What these protect is mostly invisible when it breaks: a session cookie
riding along on another user's request, a rotated passport dropped, a
refusal Meeting buries in a 200 read as success, an outage read as a
sign-out.
"""

import json
from contextlib import asynccontextmanager

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from app.errors import (
    AccountFrozenError,
    AccountLockedError,
    EmailTakenError,
    IdentityProviderRateLimitedError,
    IdentityProviderRejectedError,
    IdentityProviderUnavailableError,
    InvalidCredentialsError,
    InvalidVerificationCodeError,
    NamePolicyError,
    NotRegisteredError,
    PasswordPolicyError,
    PasswordReusedError,
    RegistrationRestrictedError,
)
from app.integrations.meeting.accounts import MeetingAccounts
from app.integrations.meeting.transport import MeetingSession, MeetingTransport, open_meeting_http
from app.services.identity.provider import CredentialRejected, MeetingIdentityProvider

_ORIGIN = "https://meeting.test"
_INVITATION = "DEPLOY"
_PRIVATE_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
_PUBLIC_PEM = (
    _PRIVATE_KEY.public_key()
    .public_bytes(serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo)
    .decode()
)

# A new password the product rule accepts: letters, a digit, an allowed symbol.
_NEW_PASSWORD = "Pw1234!x"
# Shorter than the transport's 5, so a call that falls back to it shows.
_ACCOUNT_TIMEOUT = 2


def _ok(data=None, *, passport: str | None = None) -> httpx.Response:
    headers = {"set-cookie": f"passport={passport}; Path=/; HttpOnly"} if passport else {}
    return httpx.Response(200, json={"code": 0, "data": data}, headers=headers)


def _user(account_id: str = "42", **extra) -> dict:
    return {"user_info": {"account_id": account_id, "email": "a@example.com", **extra}}


@asynccontextmanager
async def _provider(handler):
    """A provider wired to ``handler`` through the same jar-less client the
    real one uses, so the cookie-isolation property is the real one."""
    async with open_meeting_http(_ORIGIN, transport=httpx.MockTransport(handler)) as http:
        transport = MeetingTransport(
            http, app_id="2", cookie_name="passport", accept_language="zh-HK", timeout=5
        )
        yield MeetingIdentityProvider(
            MeetingAccounts(transport, login_public_key=_PUBLIC_PEM, timeout=_ACCOUNT_TIMEOUT),
            issuer=_ORIGIN,
            invitation_code=_INVITATION,
        )


async def test_sign_in_identifies_the_account_by_what_meeting_reports() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path == "/meeting/login":
            return _ok(passport="p1")
        return _ok(_user("42", nickname="Alice"))

    async with _provider(handler) as provider:
        grant = await provider.authenticate("a@example.com", "pw123456")

    assert grant.identity.subject == "42"
    assert grant.identity.issuer == _ORIGIN
    assert grant.identity.display_name == "Alice"
    assert grant.credential.passport == "p1"
    # The password never travels in the clear: Meeting gets the RSA
    # envelope, which only its private key opens.
    sent = json.loads(seen[0].content)
    assert sent["password"] != "pw123456"
    # The user-info call carries the session it was just given, and the
    # device id the session is bound to.
    assert seen[1].headers["cookie"] == "passport=p1"
    assert seen[1].headers["x-device-id"] == grant.credential.device_id


async def test_a_session_cookie_is_never_replayed_for_someone_else() -> None:
    # httpx remembers Set-Cookie by default. With one shared client that
    # would attach the last user's passport to the next user's request.
    cookies: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        cookies.append(request.headers.get("cookie"))
        if request.url.path == "/meeting/login":
            return _ok(passport=f"p{len(cookies)}")
        return _ok(_user())

    async with _provider(handler) as provider:
        await provider.authenticate("a@example.com", "pw123456")
        await provider.send_verification_code(email="b@example.com", purpose="register")

    assert cookies[-1] is None


async def test_a_rotated_passport_is_the_one_kept() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _ok(_user(), passport="rotated")

    async with _provider(handler) as provider:
        grant = await provider.verify(MeetingSession("old", "d"), timeout=1)

    assert grant.credential == MeetingSession("rotated", "d")


async def test_a_cleared_cookie_is_not_a_new_passport() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"code": 0, "data": _user()},
            headers={"set-cookie": "passport=; Max-Age=0"},
        )

    async with _provider(handler) as provider:
        grant = await provider.verify(MeetingSession("old", "d"), timeout=1)

    assert grant.credential.passport == "old"


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("2001", InvalidCredentialsError),
        ("2004", AccountFrozenError),
        ("2006", AccountLockedError),
        # A code we cannot read is never guessed at as "wrong password".
        ("9999", IdentityProviderUnavailableError),
    ],
)
async def test_sign_in_refusals_map_to_what_the_user_should_do(code, error) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": code, "message": "no"})

    async with _provider(handler) as provider:
        with pytest.raises(error):
            await provider.authenticate("a@example.com", "pw123456")


async def test_a_password_too_long_to_encrypt_is_just_wrong() -> None:
    async with _provider(lambda _request: pytest.fail("must not call Meeting")) as provider:
        with pytest.raises(InvalidCredentialsError):
            await provider.authenticate("a@example.com", "x" * 1000)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401),
        httpx.Response(200, json={"code": "401"}),
        httpx.Response(200, json={"code": 2001}),
    ],
)
async def test_meeting_saying_signed_out_rejects_the_credential(response) -> None:
    async with _provider(lambda _request: response) as provider:
        with pytest.raises(CredentialRejected):
            await provider.verify(MeetingSession("p", "d"), timeout=1)


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(502),
        httpx.Response(429),
        # Forbidden is a refusal of the request, not a signed-out session.
        httpx.Response(403),
        httpx.Response(200, json={"code": "403"}),
        httpx.Response(200, text="<html>gateway</html>"),
        httpx.Response(200, json={"code": "5000"}),
    ],
)
async def test_meeting_not_answering_is_not_a_sign_out(response) -> None:
    # Only Meeting *saying* a session is over may end ours; anything else
    # is an outage, and must not log everyone out.
    async with _provider(lambda _request: response) as provider:
        with pytest.raises(IdentityProviderUnavailableError):
            await provider.verify(MeetingSession("p", "d"), timeout=1)


@pytest.mark.parametrize(
    "data",
    [
        {"user_info": {"user_id": "42", "email": "a@example.com"}},
        {"account_id": "42", "email": "a@example.com"},
        {"user_info": {"account_id": ""}},
    ],
)
async def test_only_meetings_account_id_names_the_account(data) -> None:
    # The account id is the subject a local account is filed under. Another
    # id-shaped field, or the same one somewhere else in the payload, must
    # not be taken for it: that would sign the user in as a new account.
    async with _provider(lambda _request: _ok(data)) as provider:
        with pytest.raises(IdentityProviderUnavailableError):
            await provider.verify(MeetingSession("p", "d"), timeout=1)


async def test_a_transport_failure_is_unavailable() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with _provider(handler) as provider:
        with pytest.raises(IdentityProviderUnavailableError):
            await provider.verify(MeetingSession("p", "d"), timeout=1)


async def test_account_request_refusals_carry_meetings_code() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"code": "3002"})

    async with _provider(handler) as provider:
        with pytest.raises(IdentityProviderRejectedError) as caught:
            await provider.send_verification_code(email="a@example.com", purpose="register")

    assert caught.value.details == {"code": "3002"}


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("804", RegistrationRestrictedError),
        ("2002", EmailTakenError),
        ("2005", PasswordPolicyError),
        ("2100", InvalidVerificationCodeError),
        ("2102", IdentityProviderRateLimitedError),
        ("500", IdentityProviderUnavailableError),
        # On a registration "not found" may be the invitation code, so it is
        # not read as a claim about the email.
        ("802", IdentityProviderRejectedError),
    ],
)
async def test_registration_refusals_map_to_what_the_user_should_do(code, error) -> None:
    async with _provider(lambda _request: httpx.Response(200, json={"code": code})) as provider:
        with pytest.raises(error):
            await provider.register(
                email="a@example.com",
                password=_NEW_PASSWORD,
                code="123456",
                name="A",
            )


@pytest.mark.parametrize(
    ("code", "error"),
    [
        ("802", NotRegisteredError),
        ("2007", PasswordReusedError),
        ("2100", InvalidVerificationCodeError),
    ],
)
async def test_password_reset_refusals_map_to_what_the_user_should_do(code, error) -> None:
    async with _provider(lambda _request: httpx.Response(200, json={"code": code})) as provider:
        with pytest.raises(error):
            await provider.reset_password(
                email="a@example.com", password=_NEW_PASSWORD, code="123456"
            )


async def test_a_recovery_code_for_an_unknown_email_says_so() -> None:
    async with _provider(lambda _request: httpx.Response(200, json={"code": "802"})) as provider:
        with pytest.raises(NotRegisteredError):
            await provider.send_verification_code(email="a@example.com", purpose="recover")


async def test_account_requests_are_throttled_as_such() -> None:
    async with _provider(lambda _request: httpx.Response(429)) as provider:
        with pytest.raises(IdentityProviderRateLimitedError):
            await provider.reset_password(
                email="a@example.com", password=_NEW_PASSWORD, code="123456"
            )


@pytest.mark.parametrize(
    "password",
    [
        "ab12!",  # 5 characters
        "a" * 19 + "12",  # 21 characters
        "abcdef",  # letters only
        "123456",  # digits only
        "abc12~",  # a symbol outside !@#$%^&*()_+-=
        "abc12 ",  # a space
        "密码ab12",  # characters outside the set
    ],
)
async def test_a_new_password_outside_the_rule_is_refused_before_meeting_is_asked(
    password: str,
) -> None:
    async with _provider(lambda _request: pytest.fail("must not call Meeting")) as provider:
        with pytest.raises(PasswordPolicyError) as caught:
            await provider.register(
                email="a@example.com", password=password, code="123456", name="A"
            )

    assert caught.value.details == {"min_bytes": 6, "max_bytes": 20}


@pytest.mark.parametrize(
    "password",
    [
        "abc123",  # 6 characters, lowercase, no symbol
        "ABC123",  # 6 characters, uppercase only
        "a" * 19 + "1",  # 20 characters
        "ab12!@#$%^&*()_+-=",  # every allowed symbol
    ],
)
async def test_a_new_password_within_the_rule_is_sent_to_meeting(password: str) -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.path)
        return _ok()

    async with _provider(handler) as provider:
        await provider.register(email="a@example.com", password=password, code="123456", name="A")
        await provider.reset_password(email="a@example.com", password=password, code="123456")

    assert seen == ["/meeting/auth/register", "/meeting/auth/forget_password"]


async def test_a_name_over_meetings_bound_is_refused_before_it_is_asked() -> None:
    async with _provider(lambda _request: pytest.fail("must not call Meeting")) as provider:
        with pytest.raises(NamePolicyError) as caught:
            await provider.register(
                email="a@example.com",
                password=_NEW_PASSWORD,
                code="123456",
                name="密" * 14,  # 42 bytes
            )

    assert caught.value.details == {"max_bytes": 40}


async def test_a_registration_presents_the_deployments_invitation() -> None:
    # The invite code a user types is this app's own; Meeting is shown the
    # deployment's invitation, on the code request and on the registration.
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return _ok()

    async with _provider(handler) as provider:
        await provider.send_verification_code(email="a@example.com", purpose="register")
        await provider.register(
            email="a@example.com",
            password=_NEW_PASSWORD,
            code="123456",
            name="Alice",
        )

    assert [body["invitation_code"] for body in bodies] == [_INVITATION, _INVITATION]
    assert bodies[1]["verify_code"] == "123456"


async def test_a_recovery_code_carries_no_invitation() -> None:
    bodies: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        bodies.append(json.loads(request.content))
        return _ok()

    async with _provider(handler) as provider:
        await provider.send_verification_code(email="a@example.com", purpose="recover")

    assert "invitation_code" not in bodies[0]


async def test_account_calls_wait_their_own_timeout_not_a_meetings() -> None:
    # A registration is three calls in a row with someone at the dialog;
    # on the ordinary timeout they outlast the gateway's 60s.
    reads: list[tuple[str, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        reads.append((request.url.path, request.extensions["timeout"]["read"]))
        if request.url.path == "/meeting/login":
            return _ok(passport="p1")
        if request.url.path == "/meeting/api/v1/get_user_info":
            return _ok(_user("42"))
        return _ok()

    async with _provider(handler) as provider:
        await provider.send_verification_code(email="a@example.com", purpose="register")
        await provider.register(
            email="a@example.com", password=_NEW_PASSWORD, code="123456", name="Alice"
        )
        grant = await provider.authenticate("a@example.com", _NEW_PASSWORD)
        await provider.reset_password(email="a@example.com", password=_NEW_PASSWORD, code="1")
        await provider.revoke(grant.credential)
        # A re-confirmation runs inside someone else's request, on its own.
        await provider.verify(grant.credential, timeout=1)

    assert {seconds for _path, seconds in reads[:-1]} == {_ACCOUNT_TIMEOUT}
    assert reads[-1] == ("/meeting/api/v1/get_user_info", 1)
