"""Schemas for the /api/teams surface."""

from datetime import datetime
from uuid import UUID

from pydantic import BaseModel, Field, field_validator

from app.common.email import NormalizedEmail
from app.common.text import printable
from app.models.team import TEAM_NAME_MAX_LENGTH
from app.models.team_member import TeamRole

# How many addresses one request may add. A team's size is capped on its
# own (``app/services/team/members.py``); this bounds one paste.
MEMBER_EMAILS_MAX = 50


def _checked_name(value: str) -> str:
    """Trim a team name, and refuse one that shows nothing — the rule a
    project's name follows."""
    if "\x00" in value:
        raise ValueError("name must not contain a null character")
    name = value.strip()
    if not printable(name).strip():
        raise ValueError("name must contain visible text")
    return name


def _unique(emails: list[str]) -> list[str]:
    return list(dict.fromkeys(emails))


class TeamCreate(BaseModel):
    """Body of ``POST /api/teams``. ``member_emails`` are added as members
    in the same request (see :class:`MembersAdded`)."""

    name: str = Field(..., min_length=1, max_length=TEAM_NAME_MAX_LENGTH)
    member_emails: list[NormalizedEmail] = Field(default_factory=list, max_length=MEMBER_EMAILS_MAX)

    _check_name = field_validator("name")(_checked_name)
    _dedupe = field_validator("member_emails")(_unique)


class TeamUpdate(BaseModel):
    """Body of ``PATCH /api/teams/{id}``."""

    name: str = Field(..., min_length=1, max_length=TEAM_NAME_MAX_LENGTH)

    _check_name = field_validator("name")(_checked_name)


class TeamResponse(BaseModel):
    id: UUID
    name: str
    # The caller's role in the team.
    role: TeamRole
    member_count: int
    created_at: datetime


class TeamMemberResponse(BaseModel):
    user_id: int
    name: str
    email: str | None
    # The seed the client draws the member's avatar from.
    avatar_revision: int
    role: TeamRole
    joined_at: datetime


class TeamMembersAdd(BaseModel):
    """Body of ``POST /api/teams/{id}/members``."""

    emails: list[NormalizedEmail] = Field(..., min_length=1, max_length=MEMBER_EMAILS_MAX)

    _dedupe = field_validator("emails")(_unique)


class TeamMemberUpdate(BaseModel):
    role: TeamRole


class MembersAdded(BaseModel):
    """What adding members by email came to. Each address given is in
    exactly one list: ``added`` are new members, ``already_members`` were
    in the team before, ``not_found`` match no account — they can be added
    once their owner has signed up."""

    added: list[TeamMemberResponse]
    already_members: list[str]
    not_found: list[str]


class TeamCreated(BaseModel):
    team: TeamResponse
    members: MembersAdded
