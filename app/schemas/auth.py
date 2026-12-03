from typing import Annotated, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.common.email import NormalizedEmail
from app.schemas.user import UserResponse

#
# Accounts live at the identity provider (see ``app/services/identity``),
# so these bodies are requests *to be relayed*, and validate only what any
# request must: that the email is an email, that the code is six digits,
# that nothing is unboundedly long. The provider's own rules — how long a
# password may be — belong to its adapter (``identity/provider.py``), the
# one place that speaks for it.
#
# The one thing here that is not relayed is ``invite_code``: it is this
# app's own (``app/services/invite.py``), checked and redeemed here. The
# provider is shown the deployment's invitation instead.

# Generous on purpose: an upper bound on what is accepted off the wire,
# not a password policy.
_MAX_PASSWORD_LENGTH = 128

# ``invite_code.code`` is ``String(32)``.
_InviteCodeText = Annotated[str, Field(min_length=1, max_length=32)]


class AccessTokenResponse(BaseModel):
    access_token: str
    token_type: str


class _IdentifierBody(BaseModel):
    """The email that identifies the account at the provider."""

    email: NormalizedEmail


# Which request a verification code will prove; the provider issues a
# different kind for each.
CodePurpose = Literal["register", "recover"]


class VerificationCodeRequest(_IdentifierBody):
    """Body for ``POST /auth/verification-codes`` — have the provider send
    a verification code to ``email``.

    ``purpose`` says which request the code will prove: the provider
    issues a different kind for each and will not accept one for the
    other. A registration code needs the invite code the registration
    will redeem, so a bad one is refused before an email goes out."""

    purpose: CodePurpose = "register"
    invite_code: _InviteCodeText | None = None

    @model_validator(mode="after")
    def _only_a_registration_is_invited(self) -> Self:
        if self.purpose == "register" and self.invite_code is None:
            raise ValueError("invite_code is required for a registration code")
        if self.purpose == "recover" and self.invite_code is not None:
            raise ValueError("invite_code is only for a registration code")
        return self


class RegisterRequest(_IdentifierBody):
    """Body for ``POST /users`` — create an account at the provider and
    sign straight in to it, redeeming one of this app's invite codes."""

    password: str = Field(..., min_length=1, max_length=_MAX_PASSWORD_LENGTH)
    code: str = Field(..., pattern=r"^\d{6}$")
    name: str = Field(..., min_length=1, max_length=255)
    invite_code: _InviteCodeText


class PasswordResetRequest(_IdentifierBody):
    """Body for ``POST /auth/password-resets`` — set a new password, proven
    by a ``recover`` verification code."""

    password: str = Field(..., min_length=1, max_length=_MAX_PASSWORD_LENGTH)
    code: str = Field(..., pattern=r"^\d{6}$")


class LoggedInResponse(BaseModel):
    """What registration answers: the new account, already signed in."""

    model_config = ConfigDict(extra="forbid")

    kind: Literal["logged_in"] = "logged_in"
    access_token: str
    token_type: str
    user: UserResponse
