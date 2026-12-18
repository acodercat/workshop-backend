"""Schemas for the /api/teams surface."""

from datetime import datetime
from enum import StrEnum
from typing import Annotated, Literal, Self
from uuid import UUID

from pydantic import AfterValidator, BaseModel, Field, field_validator, model_validator

from app.common.email import NormalizedEmail
from app.common.text import printable
from app.models.team import TEAM_NAME_MAX_LENGTH
from app.models.team_member import TeamRole
from app.models.team_skill_submission import (
    REVIEW_NOTE_MAX_LENGTH,
    TeamSkillSubmission,
    TeamSkillSubmissionStatus,
)

# The roles someone joins a team with: owners are made from members.
JoiningRole = Literal[TeamRole.MEMBER, TeamRole.ADMIN]


def _checked_name(value: str) -> str:
    """Trim a team name, and refuse one that shows nothing — the rule a
    project's name follows."""
    if "\x00" in value:
        raise ValueError("name must not contain a null character")
    name = value.strip()
    if not printable(name).strip():
        raise ValueError("name must contain visible text")
    return name


class TeamCreate(BaseModel):
    """Body of ``POST /api/teams``."""

    name: str = Field(..., min_length=1, max_length=TEAM_NAME_MAX_LENGTH)
    emails: list[NormalizedEmail] = Field(default_factory=list, max_length=500)
    request_id: str | None = Field(default=None, min_length=1, max_length=64)

    _check_name = field_validator("name")(_checked_name)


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


class TeamCreated(TeamResponse):
    archived: bool
    unmatched_emails: list[str]
    ambiguous_emails: list[str]


class TeamArchive(BaseModel):
    archived: bool


class TeamListItem(TeamResponse):
    """The first current owner in member-list order, for team pickers."""

    owner_name: str | None


class TeamMemberResponse(BaseModel):
    user_id: int
    name: str
    email: str | None
    # The seed the client draws the member's avatar from.
    avatar_revision: int
    role: TeamRole
    joined_at: datetime


# How many addresses one check or one addition takes. A pasted list longer
# than this is split by the person, not by the client: the rate limit counts
# requests, so this is what bounds how many addresses an owner can test.
MAX_EMAILS_PER_REQUEST = 50


def _unique(emails: list[str]) -> list[str]:
    return list(dict.fromkeys(emails))


TeamEmails = Annotated[
    list[NormalizedEmail],
    Field(min_length=1, max_length=MAX_EMAILS_PER_REQUEST),
    AfterValidator(_unique),
]


class TeamMemberCheck(BaseModel):
    """Body of ``POST /api/teams/{id}/member-checks``: the addresses to
    check before adding them."""

    emails: TeamEmails


class TeamMembersAdd(BaseModel):
    """Body of ``POST /api/teams/{id}/members``: the accounts these
    addresses name, and the role they all join with."""

    emails: TeamEmails
    role: JoiningRole = TeamRole.MEMBER

    @model_validator(mode="after")
    def _only_one_admin_at_a_time(self) -> Self:
        if self.role is TeamRole.ADMIN and len(self.emails) > 1:
            raise ValueError("An administrator must be added individually.")
        return self


class TeamCandidate(BaseModel):
    """One checked address: whether it uniquely identifies an account, and its
    role in the team (``None`` if not in it). Every owner of every team may
    check addresses, so no name or avatar is given away."""

    email: str
    has_account: bool
    ambiguous: bool
    role: TeamRole | None


class TeamInvitationStatus(StrEnum):
    """Derived from the row, never stored: a link is usable until it
    expires or is revoked."""

    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


class TeamInvitationCreate(BaseModel):
    role: Literal[TeamRole.MEMBER] = TeamRole.MEMBER


class TeamInvitationResponse(BaseModel):
    id: UUID
    role: TeamRole
    status: TeamInvitationStatus
    created_at: datetime
    expires_at: datetime
    # How many joined through it.
    use_count: int


class TeamInvitationCreated(BaseModel):
    """The new invitation, and its token — returned this once and never
    again, since only its hash is kept."""

    invitation: TeamInvitationResponse
    token: str


class TeamInvitationToken(BaseModel):
    """Body of ``POST /api/team-invitations/preview`` and ``…/accept``. In a
    body rather than the address, which access logs keep."""

    token: str = Field(..., min_length=1, max_length=200)


class TeamInvitationPreview(BaseModel):
    """What an invitation link offers, shown before joining."""

    team_id: UUID
    team_name: str
    role: TeamRole
    # ``None`` once the inviter's account is gone.
    inviter_name: str | None
    # Already in the team: joining changes nothing.
    member: bool


class TeamInvitationAccepted(BaseModel):
    team_id: UUID
    role: TeamRole
    # False for someone already a member: nothing changed, and they are not
    # counted as joining through the link.
    joined: bool


class TeamMemberUpdate(BaseModel):
    role: TeamRole


class TeamSkillApproval(BaseModel):
    # A missing version authorizes a new name only, never an overwrite.
    replace_version: str | None = Field(default=None, max_length=64)


class TeamSkillSubmit(TeamSkillApproval):
    """Body of ``POST /api/teams/{id}/skill-submissions``: one of the
    caller's own skills."""

    skill_id: int
    source_version: str | None = Field(default=None, max_length=64)


class TeamSkillReject(BaseModel):
    """Body of ``POST …/skill-submissions/{id}/reject``: why, for the
    author."""

    note: str = Field(..., min_length=1, max_length=REVIEW_NOTE_MAX_LENGTH)

    @field_validator("note")
    @classmethod
    def _visible(cls, value: str) -> str:
        note = printable(value).strip()
        if not note:
            raise ValueError("note must contain visible text")
        return note


class TeamSkillSubmissionResponse(BaseModel):
    id: int
    team_id: UUID
    team_name: str
    name: str
    display_name: str
    description: str
    icon: str | None
    bundle_size: int
    status: TeamSkillSubmissionStatus
    # Why it was rejected; ``None`` otherwise.
    review_note: str | None
    submitter_name: str
    # Whether the caller submitted it.
    mine: bool
    created_at: datetime
    reviewed_at: datetime | None

    @classmethod
    def of(
        cls,
        submission: TeamSkillSubmission,
        *,
        team_name: str,
        submitter_name: str,
        user_id: int,
    ) -> "TeamSkillSubmissionResponse":
        return cls(
            id=submission.id,
            team_id=submission.team_id,
            team_name=team_name,
            name=submission.name,
            display_name=submission.display_name,
            description=submission.description,
            icon=submission.icon,
            bundle_size=submission.bundle_size,
            status=submission.status,
            review_note=submission.review_note,
            submitter_name=submitter_name,
            mine=submission.submitted_by == user_id,
            created_at=submission.created_at,
            reviewed_at=submission.reviewed_at,
        )
