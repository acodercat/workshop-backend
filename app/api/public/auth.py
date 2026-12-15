"""Sign-in, sign-out, and the account requests around them.

Accounts belong to the identity provider (Meeting); every endpoint here
relays to it through :class:`~app.services.identity.provider.MeetingIdentityProvider`,
and none of them touches a password beyond passing it on. What the backend adds is
the local half: the account row a provider identity maps to, the
session a successful sign-in opens, and the invite code a registration
through this app redeems (``app/services/invite.py``).

All failure paths raise ``AppError`` subclasses (:mod:`app.errors`) that
bubble up to ``app_error_handler`` — ``status_code`` and ``error_type``
live on each subclass, so this layer carries no reason → status table.

**Limits count per account, not per address.** A guessed password, a code
sent, a registration — each is aimed at one account, and the limit is what
stands between it and a brute force or a flooded inbox. Counted per IP,
a school signing its pupils up together from behind one address locked
itself out. So each endpoint's body is read through a dependency that
names its account to the limiter (:func:`_counted_against`). A wider limit
per address sits on each as well (``address_key``): it bounds one address
guessing at, or mailing codes to, many accounts, which no per-account count
sees — and the global per-IP floor does not, since slowapi's middleware
skips every route with a limit of its own.
"""

from fastapi import APIRouter, Depends, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.dependencies import get_db, get_identity_provider
from app.auth import Principal, authenticate_for_sign_out
from app.common.email import normalize_email
from app.errors import EmailTakenError, InvalidCredentialsError
from app.rate_limit import address_key, limiter, set_rate_limit_principal
from app.schemas.auth import (
    AccessTokenResponse,
    LoggedInResponse,
    PasswordResetRequest,
    RegisterRequest,
    VerificationCodeRequest,
)
from app.services.identity.federation import is_registered_email
from app.services.identity.provider import MeetingIdentityProvider
from app.services.identity.signin import sign_in, sign_out
from app.services.invite import check_redeemable
from config import settings

router = APIRouter()


def _counted_against(request: Request, account: str) -> None:
    """Have this request's limit count against ``account``. Normalized, so
    writing the address differently is not a fresh allowance."""
    set_rate_limit_principal(request, "account", normalize_email(account))


def _sign_in_form(
    request: Request, form: OAuth2PasswordRequestForm = Depends()
) -> OAuth2PasswordRequestForm:
    _counted_against(request, form.username)
    return form


def _code_request(request: Request, body: VerificationCodeRequest) -> VerificationCodeRequest:
    _counted_against(request, body.email)
    return body


def _registration(request: Request, body: RegisterRequest) -> RegisterRequest:
    _counted_against(request, body.email)
    return body


def _password_reset(request: Request, body: PasswordResetRequest) -> PasswordResetRequest:
    _counted_against(request, body.email)
    return body


async def _check_invite(db: AsyncSession, code: str) -> None:
    """Refuse an invite code that could not be redeemed now, then end the
    read — the provider call that follows must not hold a connection."""
    try:
        await check_redeemable(db, code=code)
    finally:
        await db.rollback()


@router.post("/auth/access-tokens", response_model=AccessTokenResponse)
@limiter.limit(settings.rate_limit_login)
@limiter.limit(settings.rate_limit_login_per_address, key_func=address_key)
async def login_for_access_token(
    request: Request,
    db: AsyncSession = Depends(get_db),
    provider: MeetingIdentityProvider = Depends(get_identity_provider),
    form_data: OAuth2PasswordRequestForm = Depends(_sign_in_form),
):
    """Sign in with the account's identity-provider credentials.

    The OAuth2 password-grant shape: ``username`` is whatever the provider
    accepts as an account name (for Meeting, the email). The first
    successful sign-in for an identity creates its local account.
    """
    signed_in = await sign_in(db, provider, account=form_data.username, password=form_data.password)
    return AccessTokenResponse(access_token=signed_in.access_token, token_type="bearer")


@router.delete("/auth/sessions/current", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    db: AsyncSession = Depends(get_db),
    provider: MeetingIdentityProvider = Depends(get_identity_provider),
    principal: Principal = Depends(authenticate_for_sign_out),
):
    """Sign out: revoke this session, then the provider's side of it.

    Only the session the request's own token names — other devices stay
    signed in. The token is dead once this returns, whether or not the
    provider could be reached.
    """
    await sign_out(db, provider, session_id=principal.session_id)


@router.post("/auth/verification-codes", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(settings.rate_limit_verification_code)
@limiter.limit(settings.rate_limit_account_request_per_address, key_func=address_key)
async def create_verification_code(
    request: Request,
    body: VerificationCodeRequest = Depends(_code_request),
    db: AsyncSession = Depends(get_db),
    provider: MeetingIdentityProvider = Depends(get_identity_provider),
):
    """Have the provider send a verification code to ``email``.

    The provider sends it and the provider checks it; nothing about the
    code is stored here. Registration requires a redeemable invite and an
    address not already known locally for this provider.
    """
    # Present exactly on a registration code (the schema's rule).
    if body.invite_code is not None:
        try:
            await check_redeemable(db, code=body.invite_code)
            if await is_registered_email(
                db, email=body.email, provider=provider.name, issuer=provider.issuer
            ):
                raise EmailTakenError("This email is already registered.")
        finally:
            # Release both reads before asking Meeting to send the code.
            await db.rollback()
    await provider.send_verification_code(email=body.email, purpose=body.purpose)


@router.post(
    "/users",
    response_model=LoggedInResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(settings.rate_limit_account_request)
@limiter.limit(settings.rate_limit_account_request_per_address, key_func=address_key)
async def create_user(
    request: Request,
    body: RegisterRequest = Depends(_registration),
    db: AsyncSession = Depends(get_db),
    provider: MeetingIdentityProvider = Depends(get_identity_provider),
):
    """Register at the provider, then sign in to the new account.

    Two steps on purpose. Registration creates the provider's account and
    nothing else; the sign-in that follows is the *same* one every
    returning user goes through, and is what creates the local account —
    redeeming ``invite_code`` as it does. So there is one way an account
    comes to exist here, not two that have to be kept equivalent.

    If the second step fails, the provider account exists and the user
    tries again: the provider then answers that the email is taken, and
    the sign-in goes ahead regardless — the password proves the account is
    theirs, as it would at the sign-in endpoint, and the invite is still
    redeemed, since that happens only when the local account is created.
    A password that does not open the account gets the registration's own
    answer, ``email_taken``.

    The invite code is checked first, so a bad one never becomes an
    account at the provider.
    """
    await _check_invite(db, body.invite_code)
    taken: EmailTakenError | None = None
    try:
        await provider.register(
            email=body.email, password=body.password, code=body.code, name=body.name
        )
    except EmailTakenError as refusal:
        taken = refusal
    try:
        signed_in = await sign_in(
            db,
            provider,
            account=body.email,
            password=body.password,
            invite_code=body.invite_code,
        )
    except InvalidCredentialsError:
        if taken is None:
            raise
        raise taken from None
    return LoggedInResponse(
        access_token=signed_in.access_token,
        token_type="bearer",
        user=signed_in.user,
    )


@router.post("/auth/password-resets", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit(settings.rate_limit_account_request)
@limiter.limit(settings.rate_limit_account_request_per_address, key_func=address_key)
async def reset_password(
    request: Request,
    body: PasswordResetRequest = Depends(_password_reset),
    provider: MeetingIdentityProvider = Depends(get_identity_provider),
):
    """Set a new password at the provider, proven by a ``recover`` code.

    Signs nobody in and ends no session here: sessions opened with the
    old password are the provider's to invalidate, and each one stops
    working at its next re-confirmation if the provider does.
    """
    await provider.reset_password(email=body.email, password=body.password, code=body.code)
