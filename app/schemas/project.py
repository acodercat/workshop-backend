"""Schemas for the /api/projects surface."""

from datetime import date, datetime
from enum import StrEnum
from typing import Annotated, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.common.icon_name import IconName
from app.common.text import printable
from app.models.project_activity import ProjectActivityAction
from app.models.project_file import ProjectFileOrigin
from app.models.project_member import ProjectRole
from app.models.project_work_item import WorkItemPriority, WorkItemStatus
from app.schemas.file import FileSource
from app.schemas.session import CONNECTORS_MAX, SKILLS_MAX

# What the instructions dialog lets the owner type. Every session in the
# project carries these in its system prompt, so this bounds a cost paid on
# every turn, not just storage.
_INSTRUCTIONS_MAX_LENGTH = 8000
# A shortlist to pick one from, so it only has to stay short.
EXPERTS_MAX = 10


def _checked_name(value: str | None) -> str | None:
    """Trim a project name, and refuse one that shows nothing.

    ``None`` passes: on ``PATCH`` it means "leave the name alone".

    A name made only of invisible characters — zero-width spaces, say —
    passes ``min_length`` and would list as a blank row in the sidebar.
    U+0000 is not representable in a ``varchar`` column, so it is refused
    here rather than failing the INSERT as an opaque 500.
    """
    if value is None:
        return None
    if "\x00" in value:
        raise ValueError("name must not contain a null character")
    name = value.strip()
    if not printable(name).strip():
        raise ValueError("name must contain visible text")
    return name


def _checked_instructions(value: str | None) -> str | None:
    """Refuse instructions that cannot be stored. Empty is allowed: it is
    how the owner clears them."""
    if value is not None and "\x00" in value:
        raise ValueError("instructions must not contain a null character")
    return value


class ProjectCreate(BaseModel):
    """Body of ``POST /api/projects``."""

    name: str = Field(..., min_length=1, max_length=100)
    instructions: str = Field(default="", max_length=_INSTRUCTIONS_MAX_LENGTH)
    icon: IconName | None = None
    # Skill names every turn in the project carries, as ``ScheduleCreate``'s:
    # names that no longer resolve are dropped at each turn rather than
    # rejected here — a project outlives the skills it names.
    skills: list[str] = Field(default_factory=list, max_length=SKILLS_MAX)
    # ``mcp_server`` ids new sessions in the project start with on. Ownership
    # is checked in the endpoint; liveness is not, as for a schedule.
    connectors: list[int] = Field(default_factory=list, max_length=CONNECTORS_MAX)
    # Published expert ids, checked in the endpoint.
    experts: list[int] = Field(default_factory=list, max_length=EXPERTS_MAX)

    _check_name = field_validator("name")(_checked_name)
    _check_instructions = field_validator("instructions")(_checked_instructions)


class ProjectUpdate(BaseModel):
    """Body of ``PATCH /api/projects/{id}``. ``None`` leaves a field alone.

    ``pinned``: ``True`` pins the project for the caller, ``False`` unpins
    it. ``archived``: ``True`` archives the project (and unpins it for
    everyone), ``False`` restores it.
    """

    name: str | None = Field(default=None, min_length=1, max_length=100)
    instructions: str | None = Field(default=None, max_length=_INSTRUCTIONS_MAX_LENGTH)
    icon: IconName | None = None
    pinned: bool | None = None
    archived: bool | None = None
    # Each replaces the whole set; ``None`` leaves it alone.
    skills: list[str] | None = Field(default=None, max_length=SKILLS_MAX)
    connectors: list[int] | None = Field(default=None, max_length=CONNECTORS_MAX)
    experts: list[int] | None = Field(default=None, max_length=EXPERTS_MAX)

    _check_name = field_validator("name")(_checked_name)
    _check_instructions = field_validator("instructions")(_checked_instructions)


class ProjectResponse(BaseModel):
    id: UUID
    name: str
    instructions: str
    icon: str | None
    created_at: datetime
    updated_at: datetime
    # When the caller pinned the project; ``None`` = not pinned.
    pinned_at: datetime | None
    # When an owner archived the project; ``None`` = in use.
    archived_at: datetime | None
    # The caller's role in the project.
    role: ProjectRole
    # ``skills`` and ``experts`` read straight off the row; ``connectors``
    # is assembled by the endpoint from ``project_mcp_server``, like a
    # schedule's.
    skills: list[str]
    connectors: list[int] = Field(default_factory=list)
    experts: list[int]


class ProjectFileResponse(BaseModel):
    """The current version of one file. Listed without its storage key: the
    client names a project file by ``id``, never by key."""

    model_config = ConfigDict(from_attributes=True)

    id: int
    filename: str
    version: int
    mime_type: str | None
    size_bytes: int
    origin: ProjectFileOrigin
    origin_session_id: UUID | None
    origin_library_file_id: int | None
    created_at: datetime


class LibraryFileRef(BaseModel):
    """A library file the caller may open: their own, or a public one."""

    id: int


class ProjectFileSource(FileSource):
    """Body of ``POST /api/projects/{id}/files``: :class:`FileSource`'s two
    sources, or a library file. Exactly one. A name conflict requires
    either numbering the incoming file or replacing the exact live row."""

    library_file: LibraryFileRef | None = None
    keep_both: bool = False
    replace_file_id: int | None = Field(default=None, gt=0)

    @model_validator(mode="after")
    def _exactly_one_source(self) -> "ProjectFileSource":
        given = [self.upload, self.session_file, self.library_file]
        if sum(source is not None for source in given) != 1:
            raise ValueError("Give exactly one of upload, session_file or library_file")
        if self.keep_both and self.replace_file_id is not None:
            raise ValueError("Choose either keep_both or replace_file_id")
        return self


class ProjectMemberResponse(BaseModel):
    user_id: int
    name: str
    email: str | None
    # The seed the client draws the member's avatar from.
    avatar_revision: int
    role: ProjectRole
    joined_at: datetime


class ProjectMemberUpdate(BaseModel):
    role: ProjectRole


class InvitationStatus(StrEnum):
    """Derived from the row, never stored: a link is usable until it
    expires or is revoked."""

    ACTIVE = "ACTIVE"
    REVOKED = "REVOKED"
    EXPIRED = "EXPIRED"


class ProjectInvitationCreate(BaseModel):
    """An invitation is for an editor or a viewer; owners are made from
    members, by an owner who knows them."""

    role: Literal[ProjectRole.EDITOR, ProjectRole.VIEWER]


class ProjectInvitationResponse(BaseModel):
    id: UUID
    role: ProjectRole
    status: InvitationStatus
    created_at: datetime
    expires_at: datetime
    # How many joined through it.
    use_count: int


class ProjectInvitationCreated(BaseModel):
    """The new invitation, and its token — returned this once and never
    again, since only its hash is kept."""

    invitation: ProjectInvitationResponse
    token: str


class ProjectInvitationToken(BaseModel):
    """Body of ``POST /api/project-invitations/preview`` and ``…/accept``.
    In a body rather than the address, which access logs keep."""

    token: str = Field(..., min_length=1, max_length=200)


class ProjectInvitationPreview(BaseModel):
    """What an invitation link offers, shown before joining."""

    project_id: UUID
    project_name: str
    role: ProjectRole
    # ``None`` once the inviter's account is gone.
    inviter_name: str | None
    # Already in the project: joining changes nothing.
    member: bool


class ProjectInvitationAccepted(BaseModel):
    project_id: UUID
    role: ProjectRole
    # False for someone already a member: nothing changed, and they are not
    # counted as joining through the link.
    joined: bool


_WORK_ITEM_TITLE_MAX_LENGTH = 500
_WORK_ITEM_ASSIGNEE_MAX_LENGTH = 100
_WORK_ITEM_DESCRIPTION_MAX_LENGTH = 20_000
_WORK_ITEM_TAGS_MAX = 10
_WORK_ITEM_TAG_MAX_LENGTH = 30

WorkItemTags = list[Annotated[str, Field(min_length=1, max_length=_WORK_ITEM_TAG_MAX_LENGTH)]]


def _checked_title(value: str | None) -> str | None:
    """A to-do's title, trimmed; one that shows nothing is refused."""
    if value is None:
        return None
    if "\x00" in value or not printable(value).strip():
        raise ValueError("title must contain visible text")
    return value.strip()


def _checked_tags(value: list[str] | None) -> list[str] | None:
    """Tags trimmed, blanks and repeats dropped, order kept."""
    if value is None:
        return None
    return list(dict.fromkeys(tag.strip() for tag in value if tag.strip()))


class WorkItemCreate(BaseModel):
    title: str = Field(..., min_length=1, max_length=_WORK_ITEM_TITLE_MAX_LENGTH)
    status: WorkItemStatus = WorkItemStatus.TODO
    assignee: str | None = Field(default=None, max_length=_WORK_ITEM_ASSIGNEE_MAX_LENGTH)
    priority: WorkItemPriority = WorkItemPriority.NONE
    due_date: date | None = None
    description: str | None = Field(default=None, max_length=_WORK_ITEM_DESCRIPTION_MAX_LENGTH)
    tags: WorkItemTags = Field(default_factory=list, max_length=_WORK_ITEM_TAGS_MAX)

    _check_title = field_validator("title")(_checked_title)
    _check_tags = field_validator("tags")(_checked_tags)


class WorkItemUpdate(BaseModel):
    """``None`` leaves a field alone; ``assignee: ""`` and
    ``description: ""`` clear theirs, and a due date is cleared by a null
    given. ``expected_version`` is the version the caller last read."""

    expected_version: int
    title: str | None = Field(default=None, min_length=1, max_length=_WORK_ITEM_TITLE_MAX_LENGTH)
    status: WorkItemStatus | None = None
    assignee: str | None = Field(default=None, max_length=_WORK_ITEM_ASSIGNEE_MAX_LENGTH)
    priority: WorkItemPriority | None = None
    due_date: date | None = None
    description: str | None = Field(default=None, max_length=_WORK_ITEM_DESCRIPTION_MAX_LENGTH)
    tags: WorkItemTags | None = Field(default=None, max_length=_WORK_ITEM_TAGS_MAX)

    _check_title = field_validator("title")(_checked_title)
    _check_tags = field_validator("tags")(_checked_tags)


class WorkItemResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    title: str
    status: WorkItemStatus
    assignee: str | None
    priority: WorkItemPriority
    due_date: date | None
    description: str | None
    tags: list[str]
    version: int
    created_at: datetime
    updated_at: datetime


class ProjectActivityResponse(BaseModel):
    id: int
    action: ProjectActivityAction
    subject: str
    actor_id: int | None
    # ``None`` once the actor's account is gone.
    actor_name: str | None
    created_at: datetime
