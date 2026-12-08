"""Expert — a role a conversation runs under: instructions plus skills.

A skill is one method the agent loads when it needs it; an expert is the
role that decides which methods to use. A user picks one when starting a
conversation (``session.expert_id``) and it stays for the conversation's
life — the composer offers no switching midway, so there is no "the role
changed" for the agent to be told about.

Every turn of such a conversation:

- the worker puts ``instructions`` in the system prompt, after the shared
  prefix, so the prefix stays cache-stable across conversations;
- the backend adds ``skills`` to the turn's skills at enqueue
  (``services.session.enqueue``), re-resolved each time the same way a
  project's are, so a skill retired since drops out with no write here.

Experts are platform rows only, authored as ``EXPERT.md`` files and loaded
by ``scripts/upload_expert.py``. There is no owner column: a user-made
expert is a later feature and arrives with its own migration.

Display text follows ``app.services.localized_text``: a canonical column
plus a ``{locale: text}`` map, resolved per request. ``instructions`` is
not localized — it is what the model reads, in one language.
"""

from datetime import datetime
from enum import StrEnum

from sqlalchemy import TIMESTAMP, Enum as SAEnum, Integer, String, Text, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.common.icon_name import ICON_NAME_MAX_LENGTH
from app.database import Base


class ExpertStatus(StrEnum):
    """Where the listing sits in its life.

    - ``STAGED`` — loaded, reaching nobody.
    - ``PUBLISHED`` — listed, and new conversations can start under it.
    - ``RETIRED`` — pulled. The row stays for the conversations that point
      at it, which go on as plain conversations: the worker reads only a
      published expert's instructions, and enqueue only its skills.
    """

    STAGED = "STAGED"
    PUBLISHED = "PUBLISHED"
    RETIRED = "RETIRED"


class Expert(Base):
    __tablename__ = "expert"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # The file's ``name``: an ASCII slug, the key a re-upload replaces by.
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    status: Mapped[ExpertStatus] = mapped_column(
        SAEnum(
            ExpertStatus,
            name="expert_status",
            values_callable=lambda cls: [member.value for member in cls],
        ),
        nullable=False,
        default=ExpertStatus.STAGED,
    )
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    display_name_i18n: Mapped[dict[str, str] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # What the expert does, in a few words — shown under the name.
    title: Mapped[str] = mapped_column(String(128), nullable=False, server_default="")
    title_i18n: Mapped[dict[str, str] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    description: Mapped[str] = mapped_column(Text, nullable=False, server_default="")
    description_i18n: Mapped[dict[str, str] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # A name from the client's icon catalog (``app.common.icon_name``).
    icon: Mapped[str | None] = mapped_column(String(ICON_NAME_MAX_LENGTH), nullable=True)
    # The role, as the model reads it: the file's body, verbatim.
    instructions: Mapped[str] = mapped_column(Text, nullable=False)
    # Skill *names* every turn carries — the shape ``project.skills`` stores.
    skills: Mapped[list[str]] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'::jsonb"), default=list
    )
    # Example requests per locale ``{locale: [text, ...]}``: clicking one
    # fills the composer. NULL when the file names none.
    starters_i18n: Mapped[dict[str, list[str]] | None] = mapped_column(
        JSONB(none_as_null=True), nullable=True
    )
    # Where the experts page lists it, ascending; ties by id. The file's
    # ``metadata.sort_order``.
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )

    def __repr__(self) -> str:
        return f"<Expert(id={self.id}, name='{self.name}', status='{self.status.value}')>"
