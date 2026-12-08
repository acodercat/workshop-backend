"""Experts as the experts page and the new-conversation page read them.

Text is resolved for the request's locale (``localized_text``); the
per-locale maps never leave the backend.
"""

from pydantic import BaseModel


class ExpertSkill(BaseModel):
    """A skill the expert carries, as the user would find it on the skills
    page. Only listed OFFICIAL skills appear: the agent-only SYSTEM ones it
    names are always on anyway, and are not shown to users anywhere."""

    name: str
    display_name: str
    icon: str | None


class ExpertResponse(BaseModel):
    id: int
    name: str
    display_name: str
    title: str
    description: str
    icon: str | None
    skills: list[ExpertSkill]
    # Example requests in the reader's language; clicking one fills the
    # composer.
    starters: list[str]


class ExpertDetailResponse(ExpertResponse):
    # The role as the model reads it — shown collapsed in the detail view,
    # so a user can see what the expert was told.
    instructions: str
