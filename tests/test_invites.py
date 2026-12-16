"""This app's invite codes around a federated registration.

The account is created at Meeting, so a registration uses its invite code
in two steps — checked before Meeting is asked, redeemed when the local
account is created — and these pin what each step decides.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api.dependencies import get_db, get_identity_provider
from app.api.public import auth as public_auth
from app.errors import (
    EmailTakenError,
    InvalidCredentialsError,
    InvalidInviteCodeError,
    InviteExhaustedError,
    InviteExpiredError,
)
from app.exception_handlers import install_error_handlers
from app.integrations.meeting.transport import MeetingSession
from app.models.invite_code import InviteCode
from app.models.user import UserStatus
from app.rate_limit import limiter
from app.schemas.auth import RegisterRequest, VerificationCodeRequest
from app.services import credits, invite
from app.services.credits import grants
from app.services.identity import signin
from app.services.identity.provider import ExternalIdentity, ProviderGrant

_GRANT = ProviderGrant(
    identity=ExternalIdentity(
        provider="meeting",
        issuer="https://meeting.test",
        subject="42",
        email="a@example.com",
        display_name="A",
    ),
    credential=MeetingSession("p", "d"),
)


def _code(**overrides) -> InviteCode:
    fields = {"enabled": True, "expires_at": None, "max_uses": None, "used_count": 0}
    return InviteCode(code="ABCD2345", **(fields | overrides))


# ── What a code can be refused for ──────────────────────────────────────────


@pytest.mark.parametrize(
    ("found", "refusal"),
    [
        (None, InvalidInviteCodeError),
        (_code(enabled=False), InvalidInviteCodeError),
        (_code(expires_at=datetime.now(UTC) - timedelta(minutes=1)), InviteExpiredError),
        (_code(max_uses=3, used_count=3), InviteExhaustedError),
    ],
)
async def test_an_unredeemable_code_is_refused_for_its_reason(monkeypatch, found, refusal) -> None:
    monkeypatch.setattr(invite, "_find", AsyncMock(return_value=found))

    with pytest.raises(refusal):
        await invite.check_redeemable(AsyncMock(), code="abcd2345")


async def test_a_redeemable_code_passes_the_check(monkeypatch) -> None:
    find = AsyncMock(return_value=_code(max_uses=3, used_count=2))
    monkeypatch.setattr(invite, "_find", find)

    await invite.check_redeemable(AsyncMock(), code="  abcd2345 ")

    # Codes are generated uppercase; a hand-typed one is looked up as such.
    assert find.await_args.args[1] == "ABCD2345"


async def test_a_referral_code_is_minted_with_no_cap(monkeypatch) -> None:
    create = AsyncMock(return_value=_code())
    monkeypatch.setattr(invite, "create_invite_code", create)
    db = AsyncMock()
    db.execute.return_value = MagicMock(scalar_one_or_none=MagicMock(return_value=None))

    await invite.get_or_create_referral_code(db, user_id=7)

    assert create.await_args.kwargs.get("max_uses") is None


async def test_a_code_with_no_cap_stays_redeemable_however_often_used(monkeypatch) -> None:
    monkeypatch.setattr(invite, "_find", AsyncMock(return_value=_code(used_count=10_000)))

    await invite.check_redeemable(AsyncMock(), code="ABCD2345")


# ── What a registration must carry ──────────────────────────────────────────


def test_a_registration_code_needs_the_invite_it_will_redeem() -> None:
    with pytest.raises(ValidationError):
        VerificationCodeRequest(email="a@example.com", purpose="register")
    VerificationCodeRequest(email="a@example.com", purpose="register", invite_code="X")


def test_a_recovery_code_takes_no_invite() -> None:
    VerificationCodeRequest(email="a@example.com", purpose="recover")
    # The endpoint checks whatever invite it is given; a recovery has none
    # to check.
    with pytest.raises(ValidationError):
        VerificationCodeRequest(email="a@example.com", purpose="recover", invite_code="X")


def test_a_registration_needs_an_invite_code() -> None:
    body = {"email": "a@example.com", "password": "Pw1!pw1!", "code": "123456", "name": "A"}
    with pytest.raises(ValidationError):
        RegisterRequest(**body)
    RegisterRequest(**body, invite_code="X")


# ── Redemption at the first sign-in ─────────────────────────────────────────


@pytest.fixture
def signing_in(monkeypatch):
    """A sign-in the provider has accepted; ``created`` says whether its
    account is new here. Returns the referral-reward seam."""

    def arrange(*, created: bool = True):
        user = SimpleNamespace(
            id=7, username="hkgai_7", status=UserStatus.ACTIVE, last_login_at=None
        )
        monkeypatch.setattr(
            signin, "resolve_user", AsyncMock(return_value=(user, SimpleNamespace(), created))
        )
        monkeypatch.setattr(signin, "open_session", AsyncMock(return_value=_opened_session()))
        monkeypatch.setattr(signin, "grant_welcome_credits", AsyncMock())
        reward = AsyncMock()
        monkeypatch.setattr(signin, "grant_referral_reward", reward)
        return reward

    return arrange


def _provider() -> MagicMock:
    return MagicMock(authenticate=AsyncMock(return_value=_GRANT), revoke=AsyncMock())


async def test_a_new_account_redeems_its_invite_and_pays_the_referrer(
    monkeypatch, signing_in
) -> None:
    reward = signing_in()
    redeem = AsyncMock(return_value=SimpleNamespace(referrer_user_id=3))
    monkeypatch.setattr(signin, "redeem_invite", redeem)

    await signin.sign_in(AsyncMock(), _provider(), account="a", password="b", invite_code="X")

    redeem.assert_awaited_once()
    assert redeem.await_args.kwargs == {"code": "X", "invitee_user_id": 7}
    reward.assert_awaited_once()
    assert reward.await_args.kwargs == {"referrer_user_id": 3, "invitee_user_id": 7}


async def test_an_operator_code_pays_nobody(monkeypatch, signing_in) -> None:
    reward = signing_in()
    monkeypatch.setattr(
        signin, "redeem_invite", AsyncMock(return_value=SimpleNamespace(referrer_user_id=None))
    )

    await signin.sign_in(AsyncMock(), _provider(), account="a", password="b", invite_code="X")

    reward.assert_not_awaited()


async def test_a_code_that_lost_its_last_use_still_signs_the_account_in(
    monkeypatch, signing_in
) -> None:
    # The account exists at Meeting by now, and any Meeting account may
    # sign in here; refusing would strand it, not keep it out.
    reward = signing_in()
    monkeypatch.setattr(
        signin, "redeem_invite", AsyncMock(side_effect=InviteExhaustedError("gone"))
    )
    provider = _provider()

    result = await signin.sign_in(AsyncMock(), provider, account="a", password="b", invite_code="X")

    assert result.access_token
    reward.assert_not_awaited()
    provider.revoke.assert_not_awaited()


async def test_an_existing_account_redeems_nothing(monkeypatch, signing_in) -> None:
    signing_in(created=False)
    redeem = AsyncMock()
    monkeypatch.setattr(signin, "redeem_invite", redeem)

    await signin.sign_in(AsyncMock(), _provider(), account="a", password="b", invite_code="X")

    redeem.assert_not_awaited()


# ── The referrer's reward ───────────────────────────────────────────────────


async def test_the_reward_is_paid_once_per_invitee(monkeypatch) -> None:
    monkeypatch.setattr(grants.settings, "invite_referral_reward_credits", 500)
    apply = AsyncMock()
    monkeypatch.setattr(grants, "apply_referral_reward", apply)
    db = AsyncMock()

    await grants.grant_referral_reward(db, referrer_user_id=3, invitee_user_id=7)

    assert apply.await_args.kwargs["idempotency_key"] == "referral-7"
    assert apply.await_args.kwargs["referrer_user_id"] == 3
    db.commit.assert_awaited_once()


async def test_a_reward_already_paid_is_not_an_error(monkeypatch) -> None:
    monkeypatch.setattr(grants.settings, "invite_referral_reward_credits", 500)
    monkeypatch.setattr(
        grants,
        "apply_referral_reward",
        AsyncMock(side_effect=credits.ReferralRewardAlreadyApplied("dup")),
    )

    await grants.grant_referral_reward(AsyncMock(), referrer_user_id=3, invitee_user_id=7)


async def test_a_failed_reward_leaves_the_session_usable(monkeypatch) -> None:
    monkeypatch.setattr(grants.settings, "invite_referral_reward_credits", 500)
    monkeypatch.setattr(grants, "apply_referral_reward", AsyncMock(side_effect=RuntimeError("db")))
    db = AsyncMock()

    await grants.grant_referral_reward(db, referrer_user_id=3, invitee_user_id=7)

    db.rollback.assert_awaited_once()


async def test_no_reward_is_paid_when_it_is_switched_off(monkeypatch) -> None:
    monkeypatch.setattr(grants.settings, "invite_referral_reward_credits", 0)
    apply = AsyncMock()
    monkeypatch.setattr(grants, "apply_referral_reward", apply)

    await grants.grant_referral_reward(AsyncMock(), referrer_user_id=3, invitee_user_id=7)

    apply.assert_not_awaited()


# ── The registration endpoints ──────────────────────────────────────────────
#
# Through a real app (the slowapi decorator wants a real ``Request``), with
# the DB and the provider as seams; ``TestClient`` runs its own loop, so these
# stay synchronous.


@pytest.fixture
def registration(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)
    provider = MagicMock(
        send_verification_code=AsyncMock(), register=AsyncMock(), authenticate=AsyncMock()
    )
    provider.name = _GRANT.identity.provider
    provider.issuer = _GRANT.identity.issuer
    db = AsyncMock()
    registered = AsyncMock(return_value=False)
    monkeypatch.setattr(public_auth, "is_registered_email", registered)
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(public_auth.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[get_identity_provider] = lambda: provider
    return SimpleNamespace(
        client=TestClient(app), provider=provider, module=public_auth, db=db, registered=registered
    )


_REGISTRATION = {
    "email": "a@example.com",
    "password": "Pw1!pw1!",
    "code": "123456",
    "name": "A",
    "invite_code": "ABCD2345",
}


def _signed_in() -> SimpleNamespace:
    return SimpleNamespace(
        access_token="t",
        user=SimpleNamespace(
            id=7,
            username="hkgai_7",
            name="A",
            email="a@example.com",
            avatar_revision=0,
            can_create_teams=False,
            can_manage_public_library=False,
            last_login_at=None,
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        ),
    )


def test_a_bad_invite_never_becomes_an_account_at_the_provider(monkeypatch, registration) -> None:
    monkeypatch.setattr(
        registration.module,
        "check_redeemable",
        AsyncMock(side_effect=InvalidInviteCodeError("no")),
    )

    response = registration.client.post("/users", json=_REGISTRATION)

    assert response.status_code == 400
    assert response.json()["error"]["type"] == "invalid_invite_code"
    registration.provider.register.assert_not_awaited()


def test_a_bad_invite_sends_no_registration_email(monkeypatch, registration) -> None:
    monkeypatch.setattr(
        registration.module,
        "check_redeemable",
        AsyncMock(side_effect=InviteExhaustedError("gone")),
    )

    response = registration.client.post(
        "/auth/verification-codes",
        json={"email": "a@example.com", "purpose": "register", "invite_code": "ABCD2345"},
    )

    assert response.json()["error"]["type"] == "invite_exhausted"
    registration.registered.assert_not_awaited()
    registration.provider.send_verification_code.assert_not_awaited()


def test_a_registered_address_gets_no_registration_code(monkeypatch, registration) -> None:
    monkeypatch.setattr(registration.module, "check_redeemable", AsyncMock())
    registration.registered.return_value = True

    response = registration.client.post(
        "/auth/verification-codes",
        json={"email": " A@Example.com ", "purpose": "register", "invite_code": "ABCD2345"},
    )

    assert response.status_code == 409
    assert response.json()["error"]["type"] == "email_taken"
    registration.registered.assert_awaited_once_with(
        registration.db,
        email="a@example.com",
        provider=registration.provider.name,
        issuer=registration.provider.issuer,
    )
    registration.db.rollback.assert_awaited_once()
    registration.provider.send_verification_code.assert_not_awaited()


def test_a_new_address_can_receive_a_registration_code(monkeypatch, registration) -> None:
    monkeypatch.setattr(registration.module, "check_redeemable", AsyncMock())

    response = registration.client.post(
        "/auth/verification-codes",
        json={"email": "a@example.com", "purpose": "register", "invite_code": "ABCD2345"},
    )

    assert response.status_code == 204
    registration.registered.assert_awaited_once()
    registration.db.rollback.assert_awaited_once()
    registration.provider.send_verification_code.assert_awaited_once_with(
        email="a@example.com", purpose="register"
    )


def test_recovery_skips_the_registration_email_check(registration) -> None:
    response = registration.client.post(
        "/auth/verification-codes", json={"email": "a@example.com", "purpose": "recover"}
    )

    assert response.status_code == 204
    registration.registered.assert_not_awaited()
    registration.provider.send_verification_code.assert_awaited_once_with(
        email="a@example.com", purpose="recover"
    )


def test_a_registration_hands_its_invite_to_the_sign_in(monkeypatch, registration) -> None:
    monkeypatch.setattr(registration.module, "check_redeemable", AsyncMock())
    sign_in = AsyncMock(return_value=_signed_in())
    monkeypatch.setattr(registration.module, "sign_in", sign_in)

    response = registration.client.post("/users", json=_REGISTRATION)

    assert response.status_code == 201
    # The app's code is redeemed here, never shown to the provider.
    assert "invite_code" not in registration.provider.register.await_args.kwargs
    assert sign_in.await_args.kwargs["invite_code"] == "ABCD2345"


def test_a_registration_retried_after_its_sign_in_failed_still_redeems_the_invite(
    monkeypatch, registration
) -> None:
    # The first attempt made the account at the provider and failed after;
    # the provider now says the email is taken. The password opens the
    # account, so the sign-in that creates the local account — and redeems
    # the code — goes ahead.
    monkeypatch.setattr(registration.module, "check_redeemable", AsyncMock())
    registration.provider.register.side_effect = EmailTakenError("taken")
    sign_in = AsyncMock(return_value=_signed_in())
    monkeypatch.setattr(registration.module, "sign_in", sign_in)

    response = registration.client.post("/users", json=_REGISTRATION)

    assert response.status_code == 201
    registration.registered.assert_not_awaited()
    assert sign_in.await_args.kwargs["invite_code"] == "ABCD2345"


def test_a_taken_email_the_password_does_not_open_stays_taken(monkeypatch, registration) -> None:
    monkeypatch.setattr(registration.module, "check_redeemable", AsyncMock())
    registration.provider.register.side_effect = EmailTakenError("taken")
    monkeypatch.setattr(
        registration.module, "sign_in", AsyncMock(side_effect=InvalidCredentialsError("no"))
    )

    response = registration.client.post("/users", json=_REGISTRATION)

    assert response.status_code == 409
    assert response.json()["error"]["type"] == "email_taken"


def _opened_session() -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), expires_at=datetime.now(UTC) + timedelta(hours=1))
