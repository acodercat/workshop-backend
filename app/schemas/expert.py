"""Experts as the experts page and the new-conversation page read them.

Text is resolved for the request's locale (``localized_text``); the
per-locale maps never leave the backend.
"""

from pydantic import BaseModel


class ExpertSkill(BaseModel):
    """A skill the expert carries, as the user finds it on the skills page."""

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
    # Every skill it carries is live. One that is not cannot be started
    # under or brought into a message: the page shows it, with why not.
    ready: bool
    # Its name, title, description and skills' names in every language, for
    # the page's search: a reader finds 「翻譯」 by typing 「翻译」 or "translat" too.
    search_text: str


class ExpertDetailResponse(ExpertResponse):
    # The role as the model reads it — shown collapsed in the detail view,
    # so a user can see what the expert was told.
    instructions: str
