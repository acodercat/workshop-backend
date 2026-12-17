from datetime import datetime
from typing import Annotated

from pydantic import (
    AfterValidator,
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
)

# Meeting's bound on a display name, in UTF-8 bytes (13 CJK characters).
# Registration hands the name to Meeting, which is why the bound is checked
# here, before anything is asked of it; a profile edit keeps to the same
# bound, so a name is never valid in one place and refused in the other.
MAX_NAME_BYTES = 40


def _within_name_bytes(value: str) -> str:
    if len(value.encode()) > MAX_NAME_BYTES:
        raise ValueError(f"Name must be at most {MAX_NAME_BYTES} bytes.")
    return value


# Only constrain writes: existing accounts can still have longer names.
ProfileName = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1),
    AfterValidator(_within_name_bytes),
]


class UserResponse(BaseModel):
    """Public-facing user shape — what ``GET /me`` and registration
    return. ``status`` is intentionally omitted: a logged-in caller is
    by definition ``ACTIVE``, and exposing the field would just leak
    an enum to the frontend that has no use for it."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    username: str
    name: str
    email: str | None
    avatar_revision: int
    # Whether the account may start teams (an operator's setting); the
    # client shows the create button only then.
    can_create_teams: bool
    can_manage_public_library: bool
    last_login_at: datetime | None
    created_at: datetime
    updated_at: datetime


class ReferralResponse(BaseModel):
    """Body for ``GET /me/referral`` — the caller's personal referral
    code plus the reward each successful registration grants them and
    how many have redeemed it so far."""

    code: str
    reward_credits: int
    invited_count: int


class ProfileUpdate(BaseModel):
    """Body for ``PATCH /me``.

    All fields optional — the endpoint applies a partial update via
    ``model_dump(exclude_unset=True)`` so the caller can change just
    one. ``avatar_revision`` is non-negative; ``0`` is the default
    look. ``username`` is intentionally *not* part of the editable
    surface: it's the JWT ``sub`` and the auto-generated identifier
    (``hkgai_${id}``). ``email`` and the password are absent for a
    different reason — the identity provider owns them, and they are
    changed there."""

    name: ProfileName | None = None
    avatar_revision: int | None = Field(default=None, ge=0)

    @field_validator("name")
    @classmethod
    def _not_null(cls, value: str | None) -> str:
        if value is None:
            raise ValueError("Name cannot be null.")
        return value


__all__ = [
    "ProfileName",
    "UserResponse",
    "ReferralResponse",
    "ProfileUpdate",
]
