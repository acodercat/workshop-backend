import uuid
from datetime import datetime
from enum import StrEnum
from typing import Final, Literal, get_args

from sqlalchemy import (
    TIMESTAMP,
    Boolean,
    CheckConstraint,
    Enum as SAEnum,
    ForeignKey,
    Index,
    Integer,
    String,
    Uuid,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.sql import func

from app.database import Base
from app.integrations.im.protocol import Platform


class SessionStatus(StrEnum):
    """Lifecycle status of a session.

    Five values, three lifecycle layers:

    - ``IDLE`` — initial state stamped by ``build_session`` on a fresh
      row that hasn't had any turn queued yet. Backend's only "start"
      state; the worker never writes IDLE. Stays IDLE until the first
      ``queue_user_message`` flips it to ``RUNNING``.
    - ``RUNNING`` — backend flipped here when a turn was enqueued. The
      worker is (or will be) processing the agent loop.
    - One of three terminals, written by the worker atomically with
      the assistant row insert (or with no row, on the error path) —
      bar the two recovery paths in ``app/services/session/recovery.py``,
      which write ``CANCELLED`` / ``FAILED`` for turns no worker holds:
        - ``COMPLETE`` — agent finished naturally (any non-cancel
          ``stop_reason`` from axon).
        - ``CANCELLED`` — user invoked ``POST /sessions/{id}/cancel``
          and axon's ``stop_reason`` came back ``"cancelled"``. The
          truncated assistant message (whatever was generated before
          the cancel) is still saved.
        - ``FAILED`` — error path or recovery sweep on a dead lease.

    Member values match the Postgres ``session_status`` enum and the
    worker's ``agent_worker.infra.database.SessionStatus`` — closed
    three-way contract over Python / DB / wire.

    ``StrEnum`` (not ``str + Enum``) so ``str(SessionStatus.RUNNING)``
    returns ``"RUNNING"``. The plain ``str + Enum`` mixin inherits
    ``Enum.__str__`` which returns ``"SessionStatus.RUNNING"`` —
    invisible until something stringifies the value into raw SQL or
    a wire payload.
    """

    IDLE = "IDLE"
    RUNNING = "RUNNING"
    COMPLETE = "COMPLETE"
    CANCELLED = "CANCELLED"
    FAILED = "FAILED"


class AgentType(StrEnum):
    """Which kind of agent a session runs.

    - ``FULL`` — sandbox-backed agent (code execution, file tools, skills).
    - ``LITE`` — sandbox-free Q&A + web search.

    Stamped at ``build_session``; the only mutation is the one-way
    LITE → FULL upgrade riding a message send (``queue_user_message``,
    committed atomically with the turn — never the reverse, which would
    strand the session's sandbox and files). Safe to flip between turns
    because the worker re-reads it at every claim to pick the agent
    harness, and the stored conversation context is mode-agnostic.
    Member values match the Postgres ``agent_type`` enum and the
    worker's ``agent_worker.infra.database.AgentType`` — a closed
    Python / DB contract. UPPERCASE matches the ``session_status`` /
    ``sandbox_status`` convention.
    """

    FULL = "FULL"
    LITE = "LITE"


#: How hard the agent thinks, one of the model's reasoning-effort levels in
#: increasing depth; ``None`` where it is stored means not thinking. A Literal
#: plus a CHECK rather than a StrEnum and PG enum like its neighbours: the
#: levels are the serving model's, not ours, and the next model may drop one,
#: which a PG enum cannot do without rebuilding the type under four tables.
ThinkingEffort = Literal["low", "high", "xhigh", "max"]
THINKING_EFFORT_LENGTH: Final = 8
#: The level a session or schedule gets when its create request names none,
#: and the one chat-platform sessions run at, having no selector. It is the
#: level the models ran at before levels existed.
DEFAULT_THINKING_EFFORT: Final[ThinkingEffort] = "high"


def thinking_effort_check(name: str) -> CheckConstraint:
    """The CHECK each table holding a ``thinking_effort`` column carries:
    one of :data:`ThinkingEffort`, or NULL. Same expression as the
    migration that added the columns (``26a7264ba061``)."""
    levels = ", ".join(f"'{level}'" for level in get_args(ThinkingEffort))
    return CheckConstraint(f"thinking_effort IS NULL OR thinking_effort IN ({levels})", name=name)


class Tier(StrEnum):
    """Capability tier of a session — the product-facing "how powerful"
    choice, decoupled from any vendor model name.

    - ``FAST`` — the default, and the only tier a new session is created at
      now that the composer offers no model choice.
    - ``STANDARD`` — balanced speed and capability.
    - ``ADVANCED`` — strongest reasoning / long-task capability.

    Stamped at ``build_session`` alongside the resolved ``model_id``
    (``settings.session_tier_models[tier]``); the tier round-trips to the
    UI while ``model_id`` stays the server-side execution / billing truth.
    UPPERCASE matches the ``agent_type`` / ``session_status`` convention.
    """

    FAST = "FAST"
    STANDARD = "STANDARD"
    ADVANCED = "ADVANCED"


class Session(Base):
    __tablename__ = "session"

    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    # ``ON DELETE CASCADE`` so deleting a user wipes their sessions (and,
    # via the session cascade, the derived message / file / site rows) —
    # matching the owned-content user FKs.
    user_id: Mapped[int] = mapped_column(
        Integer, ForeignKey("user.id", ondelete="CASCADE"), nullable=False
    )
    # Sandbox association lives on the inverse side: each ``sandbox`` row
    # carries the session_id it serves. Look up the current sandbox via
    # ``WHERE session_id=? AND status<>'TERMINATED' ORDER BY created_at
    # DESC LIMIT 1`` (worker's ``claim_next_turn`` does exactly that).
    title: Mapped[str | None] = mapped_column(String(255), nullable=True)
    # A new, standalone task started with an explicit team skill. It stays
    # personal after changes to team membership or the original skill.
    team_task: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default=text("false"))
    # The project the session belongs to, or NULL. Never points at a
    # soft-deleted project: deleting one moves its sessions out (see
    # ``app/models/project.py``). ``SET NULL`` only matters when a user's
    # hard delete cascades through ``project``.
    project_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("project.id", ondelete="SET NULL"), nullable=True
    )
    # The workspace folder this session belongs to in the sidebar, or NULL
    # (legacy rows or sessions before default workspace assignment, which
    # resolve to the owner's default workspace). Deleting a non-default
    # workspace reassigns its sessions to the default workspace.
    workspace_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("workspace.id", ondelete="SET NULL"), nullable=True
    )
    # The to-do in the session's project it was started from, or NULL — a
    # task started directly. Cleared when the session leaves the project.
    work_item_id: Mapped[uuid.UUID | None] = mapped_column(
        Uuid, ForeignKey("project_work_item.id", ondelete="SET NULL"), nullable=True
    )
    # The expert the session runs under, or NULL. Set at creation and never
    # changed (see ``app/models/expert.py``). Experts are retired, not
    # deleted, so ``SET NULL`` is only a backstop.
    expert_id: Mapped[int | None] = mapped_column(
        Integer, ForeignKey("expert.id", ondelete="SET NULL"), nullable=True
    )
    # Model id used for this session's agent turns. Resolved at creation
    # from the picked ``tier`` via ``settings.session_tier_models``; never
    # mutated. No Python-side ``default=`` — the endpoint passes it
    # explicitly so forgetting to wire config surfaces as an IntegrityError
    # immediately rather than silently writing a stale model name. Read by
    # the worker (agent build) and credits (billing); the UI never sees it.
    model_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # Capability tier the user picked (FAST / STANDARD / ADVANCED). Stamped
    # at creation like ``model_id`` and round-tripped to the UI for the
    # session badge; ``model_id`` above is the tier resolved through
    # ``settings.session_tier_models``. No Python-side ``default=`` —
    # ``build_session`` sets it explicitly (migration backfilled existing
    # rows to STANDARD).
    tier: Mapped[Tier] = mapped_column(
        SAEnum(
            Tier,
            name="session_tier",
            values_callable=lambda enum_cls: [member.value for member in enum_cls],
        ),
        nullable=False,
    )
    # How hard the agent thinks (``ThinkingEffort``; NULL = not thinking).
    # Set at creation and by ``PATCH /sessions/{id}`` only; a send that names
    # no effort takes this, and each send snapshots its own onto
    # ``session_turn.thinking_effort`` — the value the worker runs the turn
    # with. The composer reopens on it.
    thinking_effort: Mapped[ThinkingEffort | None] = mapped_column(
        String(THINKING_EFFORT_LENGTH), nullable=True
    )
    # Which agent kind this session runs (FULL = sandbox agent, LITE =
    # Q&A + web search). Stamped at creation like ``model_id``; the only
    # mutation is the one-way LITE → FULL upgrade riding a message send
    # (see the ``AgentType`` docstring). The worker reads it at claim
    # time (JOINed onto the turn) to pick the harness. No Python-side
    # ``default=`` — ``build_session`` sets it explicitly (the migration
    # backfilled existing rows to FULL).
    agent_type: Mapped[AgentType] = mapped_column(
        SAEnum(
            AgentType,
            name="agent_type",
            values_callable=lambda enum_cls: [member.value for member in enum_cls],
        ),
        nullable=False,
    )
    # No ``default=`` / ``server_default=`` — every INSERT site has to
    # set status explicitly. There is exactly one INSERT site
    # (``build_session``, shared by the endpoint and the schedule
    # dispatcher) and it picks ``IDLE``. A fresh-session
    # default of ``COMPLETE`` (the prior shape, only there to satisfy
    # NOT NULL) was dishonest: a session with zero turns is not
    # "complete". The IDLE state plus an explicit set at the call site
    # makes every row's status describe what actually happened.
    status: Mapped[SessionStatus] = mapped_column(
        # ``values_callable`` keeps the Postgres enum holding the
        # ``.value`` strings (default would use Python member names,
        # which here are identical but the explicit form documents the
        # contract and survives any future enum rename).
        SAEnum(
            SessionStatus,
            name="session_status",
            values_callable=lambda enum_cls: [member.value for member in enum_cls],
        ),
        nullable=False,
    )
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )
    # When the owner pinned the session; NULL = not pinned. A time rather
    # than a flag, so pinned sessions keep the order they were pinned in.
    # Pinning keeps ``updated_at`` — see ``app/services/session/pinning.py``.
    pinned_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)
    # The chat platform the session was opened from (``app/services/im``);
    # NULL for one opened on the page. Written once, when the chat's first
    # message opens it, and kept when the chat moves on or is disconnected:
    # it says where the session came from, not where it is answered.
    im_platform: Mapped[Platform | None] = mapped_column(
        SAEnum(Platform, name="im_platform", create_type=False), nullable=True
    )
    # Started on the mail page, so it lists among that page's conversations
    # and opens there. Written once, at creation.
    mail_conversation: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # A dedicated automation conversation stays snapshot-only even after
    # its schedule is detached or deleted.
    share_snapshot_required: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    # Soft-delete tombstone. NULL = live; non-NULL = deleted (row kept
    # for billing/audit, invisible to the user). Only ever tested
    # ``IS NULL``. Like every timestamp column in this schema, tz-aware
    # (the legacy naive created_at/updated_at were migrated to
    # ``timestamptz`` in revision c7d2f9a4e1b8).
    deleted_at: Mapped[datetime | None] = mapped_column(TIMESTAMP(timezone=True), nullable=True)

    # The session's ``/workspace`` storage, by generation — owned entirely
    # by the worker (its sandbox reaper writes these, its turn claim reads
    # them); the backend declares them so the model matches the schema and
    # touches none of them. A fresh container mounts storage named for
    # ``workspace_generation``; the reaper moves an idle session to the next
    # generation in the statement that selects its storage for deletion, so
    # the storage being deleted is one no turn can reach. Generation 0 is the
    # pre-generation layout. ``workspace_reclaimed_generation`` is the
    # generation up to which (exclusive) the older storage is confirmed gone
    # — behind ``workspace_generation`` while a deletion is still pending;
    # ``workspace_reclaim_attempted_at`` orders those retries fairly.
    # Migration ``a3f9c1d7e2b4``.
    workspace_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    workspace_reclaimed_generation: Mapped[int] = mapped_column(
        Integer, nullable=False, server_default=text("0")
    )
    workspace_reclaim_attempted_at: Mapped[datetime | None] = mapped_column(
        TIMESTAMP(timezone=True), nullable=True
    )

    __table_args__ = (
        CheckConstraint("NOT team_task OR project_id IS NULL", name="ck_session_team_task_private"),
        # Backs the public ``GET /sessions`` (a user's own list: filter
        # by user_id, ORDER BY updated_at DESC). Postgres does not
        # auto-index foreign keys, so without this both the page query
        # and its count fall back to seq scans. Partial on ``deleted_at
        # IS NULL`` — that list always hides soft-deleted rows. The list
        # puts pinned sessions ahead of this order: a top-N sort over one
        # user's live rows, which this index still finds.
        # Migrations ``b74c1e2f9a30`` (original) and the soft-delete rev
        # (partial swap) build it CONCURRENTLY in prod.
        Index(
            "ix_session_user_id_updated_at",
            "user_id",
            text("updated_at DESC"),
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # Backs the console's platform-wide list (ORDER BY updated_at
        # DESC, id DESC, no user filter, soft-deleted included) — which
        # the partial index above cannot serve on either count. Not
        # partial for the same reason: support is asked about exactly
        # the sessions a user deleted. Migration ``f4c8a2b91d63``.
        Index(
            "ix_session_updated_at",
            text("updated_at DESC"),
            text("id DESC"),
        ),
        # Backs ``GET /sessions?project_id=`` (one project's sessions,
        # ORDER BY updated_at DESC) and moving a deleted project's sessions
        # out. Partial on ``project_id IS NOT NULL`` — most sessions belong
        # to no project. Built CONCURRENTLY by migration ``d3a8f5c1e7b2``.
        Index(
            "ix_session_project_id_updated_at",
            "project_id",
            text("updated_at DESC"),
            postgresql_where=text("project_id IS NOT NULL"),
        ),
        Index(
            "ix_session_workspace_id_updated_at",
            "workspace_id",
            text("updated_at DESC"),
            postgresql_where=text("workspace_id IS NOT NULL"),
        ),
        # Deleting a to-do clears ``work_item_id`` from its sessions, a
        # reference check that would otherwise seq-scan this table.
        Index(
            "ix_session_work_item_id",
            "work_item_id",
            postgresql_where=text("work_item_id IS NOT NULL"),
        ),
        thinking_effort_check("ck_session_thinking_effort"),
    )

    def __repr__(self) -> str:
        return f"<Session(id={self.id}, status='{self.status.value}')>"
