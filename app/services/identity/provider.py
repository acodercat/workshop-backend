"""The Meeting service as this deployment's identity provider.

:mod:`app.integrations.meeting` reports what Meeting said; this module says
what it means for sign-in — mostly a translation table from Meeting's
refusal codes onto the application's typed errors, plus this product's rule
for a new password and Meeting's bound on a display name, checked here first
because Meeting's own answer to a bad one is a bare code nobody can act on.

The credential a sign-in yields is Meeting's session
(:class:`~app.integrations.meeting.transport.MeetingSession`). It is
sealed into the ``identity_session`` row (:mod:`.credentials`) and used by
the meeting workspace to act as the user (:mod:`app.services.meeting.delegation`).
"""

import logging
import re
from collections.abc import Callable
from dataclasses import dataclass

from app.errors import (
    AccountFrozenError,
    AccountInactiveError,
    AccountLockedError,
    AppError,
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
from app.integrations.meeting.accounts import MeetingAccount, MeetingAccounts, PasswordTooLong
from app.integrations.meeting.transport import (
    MeetingActor,
    MeetingDenied,
    MeetingError,
    MeetingRateLimited,
    MeetingRefused,
    MeetingSession,
)
from app.schemas.auth import CodePurpose

logger = logging.getLogger(__name__)

# Stored as ``user_identity.provider``.
PROVIDER_NAME = "meeting"

# A new password: 6–20 characters, both ends included, with at least one
# ASCII letter and one digit. Case is not required. A symbol is optional,
# and the only ones accepted are ``!@#$%^&*()_+-=``. Every character has to
# be one of those, so the length in characters is the length in bytes.
# Sign-in does not use this — an existing password may predate it — and
# nothing here compares a new password with one the account used before.
MIN_PASSWORD_LENGTH = 6
MAX_PASSWORD_LENGTH = 20
_PASSWORD_ALLOWED = re.compile(r"[A-Za-z0-9!@#$%^&*()_+\-=]*")
_PASSWORD_LETTER = re.compile(r"[A-Za-z]")
_PASSWORD_DIGIT = re.compile(r"[0-9]")
# Meeting's bound on a display name, in bytes.
MAX_NAME_BYTES = 40

# What each sign-in refusal code means. A code missing from here is not a
# refusal we understand, and is reported as the provider being unavailable
# rather than guessed at — see :func:`_sign_in_error`.
_SIGN_IN_REFUSALS: dict[str, type[AppError]] = {
    "2001": InvalidCredentialsError,
    "2004": AccountFrozenError,
    "2006": AccountLockedError,
    "2008": AccountInactiveError,
}


@dataclass(frozen=True)
class ExternalIdentity:
    """An account as the provider describes it.

    ``(provider, issuer, subject)`` is the identity; ``email`` and
    ``display_name`` describe it, may change at any time, and must never be
    used to find an account.
    """

    provider: str
    issuer: str
    subject: str
    email: str | None
    display_name: str


@dataclass(frozen=True)
class ProviderGrant:
    """An identity and the Meeting session currently valid for it.

    Returned by :meth:`MeetingIdentityProvider.verify` as well as by sign-in,
    because Meeting may rotate the session on any call — the one that comes
    back is the one to keep, whether or not it changed.
    """

    identity: ExternalIdentity
    credential: MeetingSession


class CredentialRejected(Exception):
    """Meeting no longer honours a stored session.

    Not an ``AppError``: it is not an answer for a client but a fact for the
    session layer, which revokes the session and refuses the request as
    unauthenticated. Letting it reach a client as Meeting's own 401 would
    describe our session in Meeting's terms.
    """


def _unavailable() -> IdentityProviderUnavailableError:
    return IdentityProviderUnavailableError("The identity provider is unavailable.")


def _sign_in_error(exc: MeetingError) -> AppError:
    if isinstance(exc, MeetingRateLimited):
        return IdentityProviderRateLimitedError("Too many sign-in attempts.")
    if isinstance(exc, MeetingRefused):
        refusal = _SIGN_IN_REFUSALS.get(exc.code)
        if refusal is not None:
            return refusal("Sign-in refused by the identity provider.")
        # An unmapped code is logged, never shown: telling a user "wrong
        # password" for a reason we cannot read sends them to reset a
        # password that was fine.
        logger.warning("meeting sign-in refused with unmapped code %s", exc.code)
    return _unavailable()


def _password_policy_error() -> PasswordPolicyError:
    return PasswordPolicyError(
        f"Password must be {MIN_PASSWORD_LENGTH}-{MAX_PASSWORD_LENGTH} characters and "
        "contain a letter and a digit. A symbol is optional, and only "
        "!@#$%^&*()_+-= is allowed.",
        details={"min_bytes": MIN_PASSWORD_LENGTH, "max_bytes": MAX_PASSWORD_LENGTH},
    )


def _account_rate_limited() -> IdentityProviderRateLimitedError:
    return IdentityProviderRateLimitedError("Too many requests to the identity provider.")


# Builds the error one refusal code stands for.
_Refusal = Callable[[], AppError]

# What the codes Meeting refuses an account request with — a code, a
# registration, a password reset — mean. A code missing from here reaches
# the client as IdentityProviderRejectedError carrying it.
_ACCOUNT_REFUSALS: dict[str, _Refusal] = {
    "500": _unavailable,
    "804": lambda: RegistrationRestrictedError("This email needs an invitation code."),
    "2002": lambda: EmailTakenError("This email is already registered."),
    "2005": _password_policy_error,
    "2007": lambda: PasswordReusedError("This password was used recently."),
    "2100": lambda: InvalidVerificationCodeError("The verification code is invalid."),
    "2102": _account_rate_limited,
}
# ``802`` is "not found". On a password reset only the email can be missing;
# on a registration it may be the invitation code, so there it stays a bare
# refusal rather than a claim about the email.
_RECOVERY_REFUSALS: dict[str, _Refusal] = {
    **_ACCOUNT_REFUSALS,
    "802": lambda: NotRegisteredError("No account is registered with this email."),
}


def _account_request_error(exc: MeetingError, refusals: dict[str, _Refusal]) -> AppError:
    """For the calls made before anyone is signed in: codes, registration,
    password reset."""
    if isinstance(exc, MeetingRateLimited):
        return _account_rate_limited()
    if isinstance(exc, MeetingRefused):
        refusal = refusals.get(exc.code)
        if refusal is not None:
            return refusal()
        return IdentityProviderRejectedError(
            "The identity provider declined the request.", details={"code": exc.code}
        )
    return _unavailable()


def _check_new_password(password: str) -> None:
    if (
        not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH
        or _PASSWORD_ALLOWED.fullmatch(password) is None
        or _PASSWORD_LETTER.search(password) is None
        or _PASSWORD_DIGIT.search(password) is None
    ):
        raise _password_policy_error()


class MeetingIdentityProvider:
    """Sign-in, re-confirmation, sign-out and account requests at Meeting."""

    name = PROVIDER_NAME

    def __init__(
        self, accounts: MeetingAccounts, *, issuer: str, invitation_code: str | None
    ) -> None:
        self._accounts = accounts
        # The deployment vouching — stored as ``user_identity.issuer``.
        self.issuer = issuer
        # The deployment's invitation from Meeting, presented on every
        # registration. Meeting's to issue and this adapter's to present:
        # the invite code a user types is this app's own and never reaches
        # Meeting.
        self._invitation_code = invitation_code or None

    def _grant(self, account: MeetingAccount, session: MeetingSession) -> ProviderGrant:
        return ProviderGrant(
            identity=ExternalIdentity(
                provider=self.name,
                issuer=self.issuer,
                subject=account.account_id,
                email=account.email,
                display_name=account.display_name,
            ),
            credential=session,
        )

    async def authenticate(self, account: str, password: str) -> ProviderGrant:
        """Sign in with the account's own credentials.

        Raises :class:`~app.errors.InvalidCredentialsError` (wrong password
        or unknown account, indistinguishably), one of the ``Account*``
        errors when Meeting says why the account may not sign in, or
        :class:`~app.errors.IdentityProviderUnavailableError`.
        """
        try:
            actor = MeetingActor(await self._accounts.login(account, password))
            # Sign-in returns a session, not an identity. Asking who it
            # belongs to is what turns "these credentials work" into "this
            # is account N" — the subject is never taken from what the
            # user typed.
            profile = await self._accounts.user_info(actor)
        except PasswordTooLong as exc:
            # No account's password: answered like any other wrong one.
            raise InvalidCredentialsError("Sign-in refused by the identity provider.") from exc
        except MeetingDenied as exc:
            # The session Meeting issued a moment ago is already refused:
            # its fault, not the user's.
            raise _unavailable() from exc
        except MeetingError as exc:
            raise _sign_in_error(exc) from exc
        return self._grant(profile, actor.session)

    async def verify(self, credential: MeetingSession, *, timeout: float) -> ProviderGrant:
        """Ask whether a stored session still stands, and for whom.

        Raises :class:`CredentialRejected` when Meeting says it does not, and
        :class:`~app.errors.IdentityProviderUnavailableError` when Meeting
        did not say. Only the first may end the session.
        """
        actor = MeetingActor(credential)
        try:
            profile = await self._accounts.user_info(actor, timeout=timeout)
        except MeetingDenied as exc:
            raise CredentialRejected from exc
        except MeetingError as exc:
            # Throttled, refused with a code, unreachable: none of these is
            # Meeting saying the session is over, so none may end it.
            raise _unavailable() from exc
        return self._grant(profile, actor.session)

    async def revoke(self, credential: MeetingSession) -> None:
        """End the session at Meeting. Best-effort: the local session is
        already gone when this is called."""
        try:
            await self._accounts.logout(MeetingActor(credential))
        except MeetingDenied:
            return  # already signed out there — the state we wanted
        except MeetingError as exc:
            raise _unavailable() from exc

    async def send_verification_code(self, *, email: str, purpose: CodePurpose) -> None:
        recover = purpose == "recover"
        try:
            await self._accounts.send_verify_code(
                email=email,
                recover=recover,
                # Meeting checks the invitation when a registration code is
                # asked for; a recovery has nothing to be invited to.
                invitation_code=None if recover else self._invitation_code,
            )
        except MeetingError as exc:
            refusals = _RECOVERY_REFUSALS if recover else _ACCOUNT_REFUSALS
            raise _account_request_error(exc, refusals) from exc

    async def register(self, *, email: str, password: str, code: str, name: str) -> None:
        """Create the account at Meeting. Signs nobody in — the caller
        follows with :meth:`authenticate`, so a new account and a returning
        one enter through the same door."""
        _check_new_password(password)
        if len(name.encode()) > MAX_NAME_BYTES:
            raise NamePolicyError(
                f"Name must be at most {MAX_NAME_BYTES} bytes.",
                details={"max_bytes": MAX_NAME_BYTES},
            )
        try:
            await self._accounts.register(
                email=email,
                password=password,
                code=code,
                name=name,
                invitation_code=self._invitation_code,
            )
        except MeetingError as exc:
            raise _account_request_error(exc, _ACCOUNT_REFUSALS) from exc

    async def reset_password(self, *, email: str, password: str, code: str) -> None:
        _check_new_password(password)
        try:
            await self._accounts.forget_password(email=email, password=password, code=code)
        except MeetingError as exc:
            raise _account_request_error(exc, _RECOVERY_REFUSALS) from exc
