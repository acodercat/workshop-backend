"""Enqueue a user message for the worker.

One load-bearing function, :func:`queue_user_message`, sequences
the steps in a specific order:

1. Lock the session row and reject if a live generation is in progress
   (:class:`GenerationInProgressError`). The lock serialises concurrent
   enqueue requests for the same session so the second one always sees
   the first's ``running`` status. Apply the one-way LITE → FULL
   ``agent_type`` upgrade here when the send carries one — under the
   same lock, committed atomically with the turn, so the worker's
   claim (which JOINs ``session.agent_type``) runs this very turn in
   the upgraded mode.
2. In one transaction:
   - Lazy-sweep this user's open credit reservations into terminal
      state (settles from durable ``session_turn`` usage, or refunds
      if usage is missing);
   - Bind uploaded files, confirming each size with a HEAD against
     storage — before the reservation, so that round trip never holds the
     user-row lock;
   - INSERT the ``session_turn`` row (status=``pending``) — its
     auto-generated id is the ``turn_id`` carried on the reservation;
   - Reserve credits for this turn (debits ``user.credit_balance``,
     inserts ``credit_ledger`` RESERVE row + ``credit_reservation``);
     raises :class:`~app.errors.InsufficientCreditsError` if the
     estimate would push the balance negative — the entire tx rolls
     back, no message stored;
   - INSERT the user ``message`` row + flip ``session.status`` to
     ``running``;
   - Take the newly bound files off the orphan-expiry rule
     (``file_storage.retain``), after every refusal;
   - DELETE the per-session output stream so the next turn's events
     don't tail onto stale history. Last, after every fallible step,
     so a failed enqueue never destroys replay history; best-effort,
     since the SSE reader drops a stale turn's entries anyway.
3. After the DB commits, ``PUBLISH notify:worker`` so an idle worker
   wakes immediately, and announce ``RUNNING`` on the user's
   notification channel. Both best-effort: a missed wake is recovered
   by the worker's poll fallback, a missed announcement by the next
   ``GET /sessions``.

Conversation history is **not** sent — the worker keeps its own
compacted context in ``session_context``.
"""

import logging
from collections.abc import Callable, Sequence
from typing import Any
from uuid import UUID

import redis.asyncio as aioredis
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.errors import (
    ConcurrentTaskLimitError,
    GenerationInProgressError,
    SessionNotFoundError,
    TeamSkillChangedError,
    TeamSkillConflictError,
)
from app.models.mail_account import MailAccount
from app.models.mcp_server import MCPServer
from app.models.message import Message, MessageRole
from app.models.project import Project
from app.models.project_member import ProjectMember
from app.models.queued_message import QueuedMessage
from app.models.session import AgentType, Session, SessionStatus, ThinkingEffort
from app.models.session_files import SessionFile, SessionFileOrigin
from app.models.session_mail_account import SessionMailAccount
from app.models.session_share import SessionShare
from app.models.session_turn import SessionTurn, SessionTurnStatus
from app.models.skill import Skill, SkillOrigin, SkillStatus
from app.schemas.session import (
    AnsweredQuestion,
    ExpertReference,
    FileRef,
    MailMessageReference,
    MeetingReference,
    SkillPick,
    SkillReference,
    TeamSkillPick,
)
from app.services import credits, file_storage
from app.services.expert import require_ready_expert
from app.services.localized_text import DEFAULT_LOCALE, resolve
from app.services.mail import email_drafts
from app.services.redis import (
    SESSION_STREAM_PREFIX,
    publish_wake,
    stream_key,
)
from app.services.session import connectors as session_connectors
from app.services.session.agent_type import upgrade_agent_type
from app.services.session.files import assert_files_owned_by, assert_team_file_refs
from app.services.skill_visibility import PRECEDENCE, visible_to
from app.services.user import publish_session_status
from config import settings

logger = logging.getLogger(__name__)


def user_text_block(
    content: str,
    files: list[dict[str, Any]],
    *,
    answers: list[AnsweredQuestion] | None = None,
    meetings: list[MeetingReference] | None = None,
    mail_messages: list[MailMessageReference] | None = None,
    expert: ExpertReference | None = None,
    skills: list[SkillReference] | None = None,
) -> dict[str, Any]:
    """The user message's one text block: its text and files, and what the
    conversation draws besides — the answers it replies with, the meetings
    and emails it points at, the expert it brought in, the skills it picked
    — each only when there are some."""
    block: dict[str, Any] = {"type": "text", "content": content, "files": files}
    if expert is not None:
        block["expert"] = expert.model_dump()
    if skills:
        block["skills"] = [skill.model_dump(mode="json", exclude_none=True) for skill in skills]
    if answers:
        block["answers"] = [answer.model_dump() for answer in answers]
    if meetings:
        block["meetings"] = [meeting.model_dump() for meeting in meetings]
    if mail_messages:
        block["mail_messages"] = [message.model_dump() for message in mail_messages]
    return block


async def queue_user_message(
    db: AsyncSession,
    redis: aioredis.Redis,
    session: Session,
    *,
    content: str,
    files: list[FileRef],
    thinking_effort: ThinkingEffort | None,
    skills: Sequence[SkillPick] | None = None,
    agent_type: AgentType | None = None,
    reminders: list[str] | None = None,
    timezone: str | None = None,
    answers: list[AnsweredQuestion] | None = None,
    meetings: list[MeetingReference] | None = None,
    mail_messages: list[MailMessageReference] | None = None,
    expert: ExpertReference | None = None,
    expert_skills: list[str] | None = None,
    locale: str = DEFAULT_LOCALE,
    turn_connector_ids: list[int] | None = None,
    turn_mail_account_ids: list[int] | None = None,
    stage_turn: Callable[[int], None] | None = None,
) -> None:
    """Persist the user message + session_turn, flip status, wake worker.

    ``locale`` is only for the skill names stored on the user message (what
    the conversation shows instead of ``/name``). Non-UI callers leave the
    default.

    Order is load-bearing:

    1. ``SELECT ... FOR UPDATE`` the session row to serialise concurrent
       enqueues for the same session, then reject if status is already
       ``running``. PostgreSQL holds the lock until the transaction
       commits, so two racing requests pass through one at a time and
       the second sees the first's ``running`` status. ``agent_type``
       (the send's one-way LITE → FULL mode upgrade; ``None`` = keep)
       is applied here so the flip and the turn commit atomically —
       the worker's claim JOINs ``session.agent_type`` post-commit, so
       this very turn runs in the upgraded mode.
    2. Lazy-sweep this user's open credit reservations into terminal
       state. Settle reads durable ``session_turn.input_tokens`` /
       ``output_tokens`` / ``terminated_at`` written by the worker,
       not the Redis stream.
    3. Bind uploaded files to the session — before the reservation,
       so the storage size checks never run under the user-row lock.
    4. INSERT the ``session_turn`` (status=``pending``) and flush so
       its auto-generated id is the ``turn_id`` carried on the new
       reservation.
    5. Reserve credits for this turn — raises
       :class:`~app.errors.InsufficientCreditsError` (→ HTTP 402) if
       the estimate would push the balance negative. The entire tx
       rolls back; no message stored, no worker wake.
    6. INSERT the user ``message`` row, flip
       ``session.status='RUNNING'``, release the session's held message
       queue (the queue now waits on this turn), then DELETE the
       previous turn's output stream — all before one commit so a
       refetch can't see a half-applied state, and so a 402/skills
       failure above can't destroy replay history for a turn that
       never enqueues. The DELETE is best-effort: a Redis outage
       must not refuse the message.
    7. ``publish_wake`` so an idle worker doesn't have to wait for
       its poll cycle. **After commit** so the worker's claim sees
       the row. Best-effort; poll fallback covers a publish failure.

    ``files`` are bound to the session at step 3; ``skills`` (the
    composer's per-turn selection) is persisted on the ``session_turn``
    row at step 4 and rides along to the worker through the claim
    query — no separate binding needed (skill rows are already
    user-scoped, the worker re-checks ownership at lookup time).
    ``reminders`` are model-facing context strings a server-side caller
    rendered (a scheduled run's briefing, the meetings a message points at);
    they are stored on the turn as given and the worker appends them to the
    run's system reminders. Never pass client-supplied text here — a
    client-picked id only once the schema has validated it and the backend
    has rendered the text around it. ``timezone`` is the zone the user's
    client reported with the message, stored on the turn for the worker's
    ``create_schedule`` tool; a server-side caller has none to give.
    ``answers`` are the questions and answers of a reply to an
    ``ask_user`` card, of which ``content`` is the model's rendering;
    they are kept on the user message for the conversation to draw.
    ``meetings`` and ``mail_messages`` are the user's meetings and emails
    the message points at, kept on it the same way; what the agent is told
    of them is a reminder. ``expert`` is the expert the message brings in,
    kept the same way; the caller has put its instructions in ``reminders``
    and passes its skills as ``expert_skills``, which — like the session's
    own expert's — are resolved OFFICIAL-only (see the skill step below).
    ``thinking_effort`` is how hard the agent thinks on this turn (``None`` =
    not at all), snapshotted onto the turn. The caller resolves it (a send
    that names none takes the session's); the session itself is not touched.
    For scheduled turns the server supplies the task's connector and mailbox
    picks. ``None`` uses the session's switches; an empty list grants nothing.
    Neither override changes the switches for subsequent manual messages.
    ``stage_turn`` lets a server-side caller record the new turn id in this
    same transaction, before clearing the previous turn's stream or committing.

    Sandbox ownership lives on ``sandbox.session_id``. The worker
    resumes the latest non-TERMINATED sandbox for this session, or
    creates a fresh one when none exists.

    Raises:
        GenerationInProgressError: a turn is already streaming.
        SessionNotFoundError: the session was deleted between the
            endpoint's ownership check and this lock.
        InsufficientCreditsError: user's balance is below the
            estimated max cost.
        ConcurrentTaskLimitError: the user is already at
            ``settings.max_concurrent_running_tasks`` running tasks.
        AgentTypeDowngradeError: ``agent_type`` asked for FULL → LITE.
        ExpertUnavailableError: the session's expert can no longer run.
    """
    session = await _lock_session(db, session.id)
    if session.status == SessionStatus.RUNNING:
        raise GenerationInProgressError("A completion is already in progress for this session")
    upgrade_agent_type(session, agent_type)

    # Lazy sweep: settle any of this user's reservations from prior
    # turns whose session is already terminal. Source of truth is
    # ``session_turn.input_tokens`` / ``output_tokens`` (V2 durable
    # storage), so ordering against the Redis stream ``DELETE`` below
    # doesn't matter.
    await credits.settle_open_for_user(db, session.user_id)

    # Drop ``skills`` the user can't reach: someone else's CUSTOM, a
    # hidden SYSTEM row, or a listing an operator has retired. The user's
    # own toggle is deliberately not consulted — it governs which skills
    # the composer offers, and an explicit per-turn pick is its own
    # authorization however the request came by the name. The project's
    # skills follow the turn's own picks and pass the same filter: putting
    # the session in the project was the owner's pick too.
    picked_skills = await filter_invokable_skills(
        db,
        session.user_id,
        [*(skills or []), *await _project_skills(db, session)],
    )
    # The same row lock serializes first sends, share creation and project moves.
    # Adding a team skill to an existing conversation leaves its readers intact.
    if session.project_id is None and any("team_id" in item for item in picked_skills):
        existing = await db.scalar(
            select(
                select(Message.id).where(Message.session_id == session.id).exists()
                | select(SessionShare.id).where(SessionShare.session_id == session.id).exists()
            )
        )
        if not existing:
            session.team_task = True
    # An expert's skills are the OFFICIAL ones it was checked ready with —
    # never a same-named CUSTOM skill of the user's — and stand in for a
    # pick of the same name: the expert is the role the user chose.
    expert_snapshots = await filter_invokable_skills(
        db,
        session.user_id,
        [*await _expert_skills(db, session.expert_id), *(expert_skills or [])],
        official_only=True,
    )
    carried = {snapshot["name"] for snapshot in expert_snapshots}
    if any("team_id" in skill and skill["name"] in carried for skill in picked_skills):
        raise TeamSkillConflictError("An expert already uses this skill name.")
    accepted_skills = [
        *(snapshot for snapshot in picked_skills if snapshot["name"] not in carried),
        *expert_snapshots,
    ]
    skill_references = await _skill_references(db, picked_skills, skills or [], locale=locale)

    # Both sources go through the same ownership and liveness checks.
    if turn_connector_ids is None:
        turn_connector_ids = await session_connectors.configured_ids(db, session.id)
    accepted_connectors = await _resolve_mcp_servers(db, session.user_id, turn_connector_ids)
    readable_mailboxes = await _resolve_mail_accounts(
        db, session.user_id, session.id, turn_mail_account_ids
    )
    # What became of the emails the agent drafted since it was last told:
    # sending them was the user's click, between turns, with no turn to say
    # it on but this one.
    email_draft_reports = await email_drafts.report_outcomes(db, session.id)

    # Before the reservation, which locks the user row: binding confirms each
    # file's size with a HEAD against object storage, and that round trip must not hold
    # the lock every other write for this user — their other enqueues, settle,
    # top-ups — waits on. The session lock already serializes this session.
    bound_keys = await bind_session_files(
        db,
        session_id=session.id,
        user_id=session.user_id,
        files=files,
    )

    file_dicts = [attachment.model_dump() for attachment in files]
    # Insert the session_turn first so we have a stable ``turn_id`` to
    # attach to the credit reservation. The flush below populates
    # ``session_turn.id`` without committing.
    session_turn = SessionTurn(
        session_id=session.id,
        query=content,
        files=file_dicts,
        skills=accepted_skills,
        mcp_servers=accepted_connectors,
        mail_accounts=readable_mailboxes,
        reminders=[*(reminders or []), *email_draft_reports],
        timezone=timezone,
        thinking_effort=thinking_effort,
        status=SessionTurnStatus.PENDING,
    )
    db.add(session_turn)
    await db.flush()
    if stage_turn is not None:
        stage_turn(session_turn.id)
        await db.flush()

    # Reserve credits using the model_id stamped on the session.
    # Raises InsufficientCreditsError if the estimate would push the
    # balance negative — the whole transaction rolls back, including
    # the session_turn we just inserted, so no message is stored and
    # the worker never sees the turn.
    await credits.reserve_for_turn(
        db,
        user_id=session.user_id,
        session_id=session.id,
        turn_id=session_turn.id,
        model_id=session.model_id,
    )
    if settings.max_concurrent_running_tasks is not None:
        await _enforce_concurrent_task_limit(
            db, session.user_id, settings.max_concurrent_running_tasks
        )

    user_msg = Message(
        session_id=session.id,
        role=MessageRole.USER,
        blocks=[
            user_text_block(
                content,
                file_dicts,
                answers=answers,
                meetings=meetings,
                mail_messages=mail_messages,
                expert=expert,
                skills=skill_references,
            )
        ],
    )
    session.status = SessionStatus.RUNNING
    db.add(user_msg)
    await _release_held_queue(db, session.id)
    # After every refusal above, so a refused message leaves its uploads to
    # expire; before the commit, so a stored one never loses them. That puts
    # the untagging under the user-row lock, unlike the HEADs in
    # ``bind_session_files``: one tagging call per new upload, against the
    # storage that answered those HEADs a moment ago.
    await file_storage.retain(file_storage.SESSION_FILE_POLICY, bound_keys)

    # Clear the prior turn's output stream (it lingers post-``agent.stopped``
    # for late SSE replay) here, after every fallible step (see the step
    # list above). ``DELETE`` is a no-op on a missing key; before commit so
    # the stream is clean before the worker (woken post-commit) writes the
    # new turn's first event.
    #
    # Best-effort, like ``publish_wake``: a Redis that cannot take it must
    # not refuse the message. A stream left behind is harmless — the SSE
    # reader drops entries stamped with another turn's id — and at worst
    # its leftover TTL lapses mid-turn, costing a reconnecting client the
    # replay of the events before; the turn's result is persisted anyway.
    try:
        await redis.delete(stream_key(SESSION_STREAM_PREFIX, session.id))
    except Exception:
        logger.warning(
            "stream delete failed for session %s — the SSE reader drops the stale turn",
            session.id,
            exc_info=True,
        )

    await db.commit()  # releases the FOR UPDATE lock + makes session_turn visible

    # Wake any idle worker — fire-and-forget; if it fails the worker's
    # poll fallback (5s) catches the row anyway. Logging only, no raise:
    # the user-visible effect (message stored, session running) already
    # committed.
    try:
        await publish_wake(redis, session.id)
    except Exception:
        logger.warning(
            "publish_wake failed for session %s — worker poll fallback will catch it",
            session.id,
            exc_info=True,
        )
    # The user's other tabs learn the session is running; the worker
    # announces the terminal the same way.
    await publish_session_status(
        redis,
        user_id=session.user_id,
        session_id=session.id,
        status=SessionStatus.RUNNING,
    )


async def _release_held_queue(db: AsyncSession, session_id: UUID) -> None:
    """Release the session's message queue if the dispatcher held it.

    A held queue waits for the session's next turn to start, which is this
    one; it now waits on this turn and moves on if it completes. See
    ``app/workers/message_queue_dispatcher.py``.
    """
    await db.execute(
        update(QueuedMessage)
        .where(QueuedMessage.session_id == session_id, QueuedMessage.held_at.is_not(None))
        .values(held_at=None)
    )


async def _enforce_concurrent_task_limit(db: AsyncSession, user_id: int, cap: int) -> None:
    """Reject if the user already has ``cap`` tasks running.

    Must be called **after** ``reserve_for_turn`` so it runs under the
    reservation's user-row ``FOR UPDATE`` lock: two concurrent enqueues for
    the same user then serialize on that lock, so the count can't overshoot
    (the second sees the first's committed ``RUNNING`` flip). The session
    being enqueued isn't ``RUNNING`` yet, so ``>=`` rejects the would-be
    (cap+1)-th; raising rolls the whole transaction back (turn +
    reservation), leaving no trace.
    """
    running_count = await db.scalar(
        select(func.count())
        .select_from(Session)
        .where(
            Session.user_id == user_id,
            Session.status == SessionStatus.RUNNING,
            Session.deleted_at.is_(None),
        )
    )
    # ``or 0``: ``COUNT`` never answers NULL, but ``scalar`` is typed as if
    # any query might return nothing.
    if (running_count or 0) >= cap:
        raise ConcurrentTaskLimitError(cap)


async def _lock_session(db: AsyncSession, session_id: UUID) -> Session:
    """Re-fetch the live session under a row-level lock.

    Returns the locked row whose ``status`` is the authoritative answer
    to "is a generation running for this session"; the lock is held
    until the surrounding transaction commits or rolls back. The
    caller-supplied ``Session`` object may be a stale snapshot (read
    in a different transaction at endpoint dispatch); the lock is what
    makes the subsequent status check race-free.

    ``deleted_at IS NULL`` is part of the locked predicate so a
    ``delete_session`` that committed between the endpoint's
    ``_get_or_404`` and this lock leaves no row to match — we raise
    :class:`SessionNotFoundError` rather than enqueue a turn (+ user message
    + credit reservation) against a tombstoned session. ``delete_session``
    takes the same row lock before tombstoning, so the two serialize:
    whichever commits first, the other sees the committed state.
    """
    result = await db.execute(
        select(Session)
        .where(Session.id == session_id, Session.deleted_at.is_(None))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    session = result.scalar_one_or_none()
    if session is None:
        raise SessionNotFoundError("Session not found.")
    return session


async def bind_session_files(
    db: AsyncSession,
    *,
    session_id: UUID,
    user_id: int,
    files: list[FileRef],
) -> list[str]:
    """Bind uploaded file keys to this session exactly once, and return the
    keys newly bound — the caller retains them (:func:`file_storage.retain`)
    once nothing else can refuse the message. A queued message's files were
    bound when it was queued, so sending it binds nothing new.

    Each new row records ``user_id`` (the session owner) denormalized from
    the session for per-user queries.

    Reusing a file already bound to this same session is idempotent.
    Reusing one bound to a **different owner** is rejected; reusing one of
    your own in another session is allowed.

    That ownership test is load-bearing, and it is the whole reason it is
    spelled out rather than left to the schema. Until ``d8a4f1c6e290`` the
    column-level UNIQUE on ``file_key`` made *any* rebind fail, which
    happened to shut a real door: a share viewer legitimately holds the
    ``file_key`` of a file in the session shared with them (``share.py``
    passes it as a query parameter), so without this they could bind it to
    a session of their own and keep minting download URLs long after the
    share was revoked. Widening the constraint without widening this check
    would have re-opened exactly that.
    """
    # Keep the first FileRef per key — it carries the presentation metadata
    # (filename / mime_type / size_bytes) denormalized onto the row.
    unique_files: dict[str, FileRef] = {}
    for file_ref in files:
        unique_files.setdefault(file_ref.file_key, file_ref)
    if not unique_files:
        return []

    await assert_team_file_refs(db, user_id, files)
    await assert_files_owned_by(db, user_id=user_id, file_keys=unique_files.keys())

    bound_here = set(
        (
            await db.execute(
                select(SessionFile.file_key).where(
                    SessionFile.session_id == session_id,
                    SessionFile.file_key.in_(unique_files.keys()),
                )
            )
        ).scalars()
    )
    to_insert = [ref for key, ref in unique_files.items() if key not in bound_here]
    if not to_insert:
        return []

    # ``size_bytes`` is client-declared and untrusted: a low declaration
    # slips past the per-file cap AND the per-user quota (which SUMs this
    # column). The object provably exists in storage only now, at bind, so
    # reconcile against its true size here — the one place the persisted
    # value becomes trustworthy.
    sizes = await file_storage.confirmed_sizes(
        file_storage.SESSION_FILE_POLICY, [session_file.file_key for session_file in to_insert]
    )

    for file_ref, size in zip(to_insert, sizes):
        db.add(
            SessionFile(
                session_id=session_id,
                user_id=user_id,
                file_key=file_ref.file_key,
                origin=SessionFileOrigin.UPLOAD,
                filename=file_ref.filename,
                mime_type=file_ref.mime_type,
                size_bytes=size,
            )
        )
    return [file_ref.file_key for file_ref in to_insert]


async def resolve_team_picks(
    db: AsyncSession, user_id: int, requested: Sequence[SkillPick]
) -> dict[str, dict[str, str | int]]:
    """Resolve explicit picks strictly. A stale team pick must never fall back by name."""
    picks = [item for item in requested if isinstance(item, TeamSkillPick)]
    if not picks:
        return {}
    rows = await db.scalars(
        select(Skill).where(
            Skill.id.in_([pick.id for pick in picks]),
            Skill.status == SkillStatus.PUBLISHED,
            Skill.origin == SkillOrigin.TEAM,
            visible_to(user_id),
        )
    )
    live = {row.id: row for row in rows}
    selected: dict[str, dict[str, str | int]] = {}
    for pick in picks:
        skill = live.get(pick.id)
        if (
            skill is None
            or skill.team_id != pick.team_id
            or skill.name != pick.name
            or skill.version != pick.version
        ):
            raise TeamSkillChangedError("Select a current team skill.")
        if skill.name in selected:
            if selected[skill.name]["id"] == skill.id:
                continue
            raise TeamSkillConflictError("Pick one source per skill name.")
        selected[skill.name] = {
            "id": skill.id,
            "name": skill.name,
            "team_id": str(skill.team_id),
            "version": skill.version,
            "bundle_key": skill.bundle_key,
            "description": skill.description,
        }
    return selected


async def filter_invokable_skills(
    db: AsyncSession,
    user_id: int,
    requested: Sequence[SkillPick],
    *,
    official_only: bool = False,
) -> list[dict[str, str | int]]:
    """Pin one visible, published skill per command when sending or steering.

    Explicit team selections require a matching team, ID and version and
    override a bare name from the project's defaults. Resolve other names
    in backend precedence order (personal, team, official), or use
    only official rows for an expert. Unknown bare names are ignored. Composer
    toggles govern the picker and do not affect an explicit selection.

    The worker rechecks access by ID. Keeping the description with the bundle
    key prevents a later replacement from changing what the model reads.
    """
    if not requested:
        return []
    # De-duplicate while preserving order — duplicates would noise both
    # the snapshot list and the LLM reminder.
    by_name = {} if official_only else await resolve_team_picks(db, user_id, requested)
    requested_unique = list(
        dict.fromkeys(item if isinstance(item, str) else item.name for item in requested)
    )
    unresolved = [name for name in requested_unique if name not in by_name]
    if not unresolved:
        return [by_name[name] for name in requested_unique]

    stmt = (
        select(Skill.id, Skill.name, Skill.bundle_key, Skill.description)
        .where(
            Skill.name.in_(unresolved),
            Skill.status == SkillStatus.PUBLISHED,
            Skill.origin == SkillOrigin.OFFICIAL if official_only else visible_to(user_id),
        )
        .order_by(*PRECEDENCE)
    )
    result = await db.execute(stmt)
    # The first row of a name is the one that wins it.
    for skill_id, name, bundle_key, description in result:
        by_name.setdefault(
            name,
            {"id": skill_id, "name": name, "bundle_key": bundle_key, "description": description},
        )
    return [by_name[name] for name in requested_unique if name in by_name]


async def _skill_references(
    db: AsyncSession,
    snapshots: list[dict[str, str | int]],
    picked: Sequence[SkillPick],
    *,
    locale: str,
) -> list[SkillReference]:
    """The skills of ``snapshots`` the message itself picked (``picked``,
    not the project's), named for ``locale`` from the rows the snapshots
    pinned."""
    names = {item if isinstance(item, str) else item.name for item in picked}
    team_picks = {item.id: item for item in picked if isinstance(item, TeamSkillPick)}
    ids = [int(snapshot["id"]) for snapshot in snapshots if snapshot["name"] in names]
    if not ids:
        return []
    result = await db.execute(
        select(Skill.id, Skill.name, Skill.display_name, Skill.display_name_i18n).where(
            Skill.id.in_(ids)
        )
    )
    rows = {row.id: row for row in result.all()}
    return [
        SkillReference(
            name=rows[skill_id].name,
            team_skill=team_picks.get(skill_id),
            display_name=resolve(
                rows[skill_id].display_name,
                rows[skill_id].display_name_i18n,
                locale,
            ),
        )
        for skill_id in ids
        if skill_id in rows
    ]


async def _project_skills(db: AsyncSession, session: Session) -> list[str]:
    """The skill names the session's project has every turn carry, or none.

    Read per turn rather than copied onto the session, so editing the
    project reaches the conversations already in it. A live session never
    points at a deleted project (deleting one moves its sessions out), so
    no ``deleted_at`` check is needed. Only while the session's owner is
    still a member: one removed since keeps their session, outside what the
    project gives — the rule the worker's claim applies to its instructions
    and files.
    """
    if session.project_id is None:
        return []
    names = await db.scalar(
        select(Project.skills)
        .join(ProjectMember, ProjectMember.project_id == Project.id)
        .where(Project.id == session.project_id, ProjectMember.user_id == session.user_id)
    )
    return list(names or [])


async def _expert_skills(db: AsyncSession, expert_id: int | None) -> list[str]:
    """The skill names the session's expert has every turn carry, or none.

    Read per turn, like a project's, so a reloaded expert reaches the
    conversations already under it.

    Raises:
        ExpertUnavailableError: the expert was retired, or lost a skill —
            the conversation stops rather than go on as something else.
    """
    if expert_id is None:
        return []
    return list((await require_ready_expert(db, expert_id)).skills)


async def _resolve_mail_accounts(
    db: AsyncSession, user_id: int, session_id: UUID, requested: list[int] | None = None
) -> list[dict[str, str | int]]:
    """Snapshot what the worker needs to read this turn's mailboxes.

    Filter by owner for both scheduled and manual turns. A disconnected
    account is already gone. The ids are the authorizer's names for the
    grant and its owner — not secrets, so they ride on the turn and the
    worker never reads ``mail_account``.
    """
    if requested == []:
        return []
    query = select(
        MailAccount.id,
        MailAccount.provider,
        MailAccount.external_account_id,
        MailAccount.external_user_id,
    ).where(MailAccount.user_id == user_id)
    if requested is None:
        query = query.join(
            SessionMailAccount, SessionMailAccount.mail_account_id == MailAccount.id
        ).where(SessionMailAccount.session_id == session_id)
    else:
        query = query.where(MailAccount.id.in_(requested))
    rows = await db.execute(query.order_by(MailAccount.id))
    return [
        {
            "id": account_id,
            "provider": provider.value,
            "external_account_id": external_account_id,
            "external_user_id": external_user_id,
        }
        for account_id, provider, external_account_id, external_user_id in rows.all()
    ]


async def _resolve_mcp_servers(
    db: AsyncSession,
    user_id: int,
    requested: list[int],
) -> list[dict[str, str | int]]:
    """Snapshot ``{"id", "name"}`` for each of the session's live Connectors.

    ``requested`` is the session's or schedule's configured Connector ids, whose
    ownership was validated when it was written. Liveness cannot be: one
    disconnected since is dropped here rather than raising, so it costs the
    turn that Connector and not the message.

    Credentials are deliberately not snapshotted — the worker re-reads each
    row by id at connect time, so a rotation is picked up and secrets never
    sit on the ``session_turn`` row. ``name`` only keeps a queued row
    legible in psql; the worker must not use it either, or a Connector
    renamed between enqueue and claim would expose its tools under a name
    that no longer exists. (Contrast the skills snapshot, whose
    ``bundle_key`` *is* load-bearing.)
    """
    if not requested:
        return []
    # ``requested`` comes from a binding table whose primary key rules
    # out a duplicate; the worker connects by its own rule (failed-last), so
    # the snapshot's order carries no meaning.
    stmt = select(MCPServer.id, MCPServer.name).where(
        MCPServer.id.in_(requested),
        MCPServer.user_id == user_id,
        MCPServer.connected.is_(True),
    )
    result = await db.execute(stmt)
    return [{"id": row_id, "name": name} for row_id, name in result.all()]
