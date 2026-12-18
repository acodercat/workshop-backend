"""Skill — uploaded SKILL.md bundle (ZIP) metadata.

Four origins:
- ``SYSTEM`` — system-level, always-on skills for the agent, no owner
  (``user_id IS NULL``). **Hidden from users**: never returned by the
  user-facing ``/api/skills`` endpoints. Managed by operators.
- ``OFFICIAL`` — platform-published skills a user browses and opts into,
  no owner (``user_id IS NULL``). Managed by operators / seed scripts.
- ``CUSTOM`` — user-uploaded, scoped to one user (``user_id`` set).
  Managed via ``/api/skills`` endpoints.
- ``TEAM`` — a team's, scoped to its members (``team_id`` set, no
  ``user_id``). Published from a member's own skill once an admin of the
  team approves it (``app/services/team/skills.py``).

User-facing visibility is ``OFFICIAL``, the caller's own ``CUSTOM`` and the
``TEAM`` skills of the live teams they are in; ``SYSTEM`` is agent-only. ``SYSTEM`` and ``OFFICIAL`` are both
platform-owned (``user_id IS NULL``). The worker offers ``use_skill`` the
published ``SYSTEM`` skills plus the turn's explicit picks, and stages a
bundle into the sandbox when the model invokes it.

Whether a skill is offered to a given user is two independent questions,
answered in two places: :class:`SkillStatus` on this row says whether the
listing is live at all, and ``user_skill_preference`` says whether that
user keeps it in their composer picker. Neither column means something
different depending on ``origin`` — the one exemption is that ``SYSTEM``,
being agent-only, has no user side to consult, which only the worker ever
has to account for since nothing user-facing lists one.

Being offered is not being loaded. An ``OFFICIAL`` or ``CUSTOM`` skill
reaches a turn only because the user picked it there; only ``SYSTEM``
rides along unasked. The worker holds that rule in one place
(``agent_worker.infra.skill_repository``).
"""

import hashlib
import uuid
from datetime import datetime
from enum import StrEnum

from sqlalchemy import (
    TIMESTAMP,
    BigInteger,
    CheckConstraint,
    Enum as SAEnum,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    Uuid,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.common.icon_name import ICON_NAME_MAX_LENGTH
from app.database import Base


class SkillOrigin(StrEnum):
    SYSTEM = "SYSTEM"
    OFFICIAL = "OFFICIAL"
    CUSTOM = "CUSTOM"
    TEAM = "TEAM"


class SkillStatus(StrEnum):
    """Where the listing sits in its life, independent of any user.

    - ``STAGED`` — uploaded and validated, exposed to nobody. Where an
      operator parks a platform bundle before it goes live.
    - ``PUBLISHED`` — live. The only state a skill can be reached in, by
      ambient discovery and by an explicit composer pick alike.
    - ``RETIRED`` — pulled. The row survives (session snapshots point at
      its id and bundle key) but every route to it is closed, including
      for the users who had turned it on.

    Only ``PUBLISHED`` is reachable; the other two differ in what they
    say about a row, not in what they do to it, and an operator moves
    between them freely. A ``CUSTOM`` skill is ``PUBLISHED`` from birth
    and stays there — it has no review to wait for and no audience to be
    pulled from, and its owner removes it by deleting it. A ``TEAM`` skill
    is ``PUBLISHED`` when an approval puts it up and ``RETIRED`` when an
    admin of the team takes it down; the next approval of its name puts it
    back up.

    Orthogonal to ``user_skill_preference``, which answers a different
    question: not *is this listing live* but *does this user keep it in
    their composer picker*. Member values match the Postgres ``skill_status``
    enum and the Python member names — same convention as
    :class:`SkillOrigin`.
    """

    STAGED = "STAGED"
    PUBLISHED = "PUBLISHED"
    RETIRED = "RETIRED"


class Skill(Base):
    __tablename__ = "skill"

    id: Mapped[int] = mapped_column(
        Integer,
        primary_key=True,
        autoincrement=True,
    )
    user_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("user.id", ondelete="CASCADE"),
        nullable=True,
    )
    # The team whose skill it is; set exactly for ``TEAM``.
    team_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid,
        ForeignKey("team.id", ondelete="CASCADE"),
        nullable=True,
    )
    origin: Mapped[SkillOrigin] = mapped_column(
        SAEnum(
            SkillOrigin,
            name="skill_origin",
            values_callable=lambda cls: [member.value for member in cls],
        ),
        nullable=False,
        server_default=text("'CUSTOM'"),
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    # Canonical display name + the API fallback (CUSTOM skills, and OFFICIAL
    # skills with no translation for the request locale).
    display_name: Mapped[str] = mapped_column(String(128), nullable=False)
    # Optional per-locale overrides ``{locale: name}``, populated when the
    # bundle's SKILL.md ships a ``metadata.display_name`` map (the platform
    # catalog's localization path; a CUSTOM bundle may carry one too). NULL
    # otherwise. The API resolves it against the request locale (see
    # ``localized_text``); a PATCH rename clears it so explicit edits win.
    # ``none_as_null`` so a Python ``None`` persists as SQL ``NULL`` (the
    # "no map" state) instead of a JSONB ``'null'`` literal, keeping
    # ``IS NULL`` filters honest.
    display_name_i18n: Mapped[dict[str, str] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )
    description: Mapped[str] = mapped_column(Text, nullable=False)
    # Per-locale picker copy ``{locale: text}``, from the bundle's
    # ``metadata.description`` map; NULL otherwise. Not a translation of
    # ``description``: that column is what the worker shows the model to
    # decide when to use the skill, so it stays the bundle's own trigger
    # text, and only the picker reads this map — first, falling back to
    # the column (``localized_text.resolve``). Same invalidation rule as
    # ``display_name_i18n``: a PATCH of ``description`` clears it.
    description_i18n: Mapped[dict[str, str] | None] = mapped_column(
        JSONB(none_as_null=True),
        nullable=True,
    )

    @property
    def version(self) -> str:
        """Opaque identity of the immutable bundle. A replacement reuses the row id."""
        return hashlib.sha256(self.bundle_key.encode()).hexdigest()

    bundle_key: Mapped[str] = mapped_column(String, nullable=False, unique=True)
    bundle_size: Mapped[int] = mapped_column(BigInteger, nullable=False)
    # Deliberately no default, in either layer. A new ``CUSTOM`` row is
    # ``PUBLISHED`` (its owner can use it at once) and a new platform row
    # is ``STAGED`` (an operator decides when it goes live), so there is
    # no one value a forgotten write should fall back to — and the column
    # this one replaces is the cautionary tale: its ``server_default`` of
    # ``true`` was the opposite of what uploads wanted, which is why the
    # insert had to spell out the opposite and why rows predating that
    # fix are still on.
    status: Mapped[SkillStatus] = mapped_column(
        SAEnum(
            SkillStatus,
            name="skill_status",
            values_callable=lambda cls: [member.value for member in cls],
        ),
        nullable=False,
    )
    # Browsing taxonomy — a tab on the skills page. Only OFFICIAL rows are
    # browsed that way: a CUSTOM upload lives behind 「个人」 and a SYSTEM
    # skill is never listed at all, so both are left NULL. Not constrained
    # to OFFICIAL, because a category on either is unread data rather than
    # a row that could pass for something it is not. ``SET NULL`` rather
    # than CASCADE, the same choice as ``mcp_server.catalog_id``: retiring
    # a category must not take the skills in it with it.
    category_id: Mapped[int | None] = mapped_column(
        Integer,
        ForeignKey("skill_category.id", ondelete="SET NULL"),
        nullable=True,
    )
    # The icon the client draws for the skill, by name (see
    # ``app.common.icon_name``). Part of the listing, like ``display_name``:
    # read from the bundle's ``SKILL.md`` ``metadata.icon`` and editable on
    # the console. NULL draws the client's default.
    icon: Mapped[str | None] = mapped_column(String(ICON_NAME_MAX_LENGTH), nullable=True)
    # Where the skills page lists it, ascending; ties newest first. Set on
    # the console for the official catalogue; 0 — every upload's — puts a
    # skill nobody has placed yet at the top, where it gets noticed.
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("0"))
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    __table_args__ = (
        # CUSTOM skills: per-user name uniqueness.
        UniqueConstraint("user_id", "name", name="uq_skill_user_id_name"),
        # Platform skills (SYSTEM/OFFICIAL): no user nor team → the
        # composite unique above won't prevent duplicates (NULL ≠ NULL in
        # SQL). This partial index enforces name uniqueness across the
        # whole platform-owned set.
        Index(
            "uq_skill_platform_name",
            "name",
            unique=True,
            postgresql_where=text("user_id IS NULL AND team_id IS NULL"),
        ),
        # TEAM skills: per-team name uniqueness.
        Index(
            "uq_skill_team_id_name",
            "team_id",
            "name",
            unique=True,
            postgresql_where=text("team_id IS NOT NULL"),
        ),
        # ``origin`` and the owner — ``user_id`` or ``team_id`` — must
        # agree. Worker/API visibility uses ``(user_id = $1 OR team_id IN
        # (their teams) OR origin IN ('SYSTEM', 'OFFICIAL'))``, so an
        # orphan row with a platform origin AND an owner would be visible
        # to *every* user — letting one customer's CUSTOM bundle leak as a
        # platform default. The reverse (``origin='CUSTOM' AND user_id IS
        # NULL``) is invisible to everyone. Both are nonsense; reject at
        # the DB so neither code nor manual SQL can introduce them.
        CheckConstraint(
            "(origin IN ('SYSTEM', 'OFFICIAL') AND user_id IS NULL AND team_id IS NULL) "
            "OR (origin = 'CUSTOM' AND user_id IS NOT NULL AND team_id IS NULL) "
            "OR (origin = 'TEAM' AND user_id IS NULL AND team_id IS NOT NULL)",
            name="ck_skill_origin_owner_consistent",
        ),
    )

    def __repr__(self) -> str:
        return f"<Skill(id={self.id}, origin={self.origin}, name={self.name!r})>"
