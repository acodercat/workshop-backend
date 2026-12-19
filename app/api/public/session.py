"""HTTP adapters for session resources.

Auth policy — every session operation requires the caller to own the
session, except reading one: a member of the project a session is in may
read it too (detail, history, stream, files — :func:`_readable_or_404`),
but never write to it. Each handler injects an auth dependency that returns the
``User`` object: :func:`authenticate_and_get_user` for normal
request/response endpoints (request-scoped DB session), and
:func:`authenticate_for_streaming` for the SSE endpoint (short-lived
DB session that closes before the stream begins, avoiding
``idle_in_transaction_session_timeout`` on the held connection). SSE
clients still send ``Authorization`` because the frontend uses
``@microsoft/fetch-event-source``.

DB queries live inline in the handlers. What sits at module top is what more
than one handler needs (``_get_or_404``, ``_load_messages``) plus a guard a
single handler needs but that is long enough to name —
``_owned_connector_or_404``. Validating a whole Connector selection is shared
with the schedule endpoint, so it lives in :mod:`app.services.connector.ownership`.
Non-trivial logic — message enqueue with its ordering invariants and
SSE streaming — lives in :mod:`app.services.session`.
"""

import logging
import secrets
import uuid
from typing import Annotated, Any, Literal

import redis.asyncio as aioredis
import sqlalchemy as sa
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from openai import OpenAIError
from redis.exceptions import RedisError
from sqlalchemy import ColumnElement, UnaryExpression, delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sse_starlette.sse import EventSourceResponse

from app.api.dependencies import file_kind_filter, get_db, get_redis, get_redis_streaming
from app.auth import (
    authenticate_and_get_user,
    authenticate_for_streaming,
    get_password_hash,
)
from app.common.email import normalize_email
from app.common.file_kind import file_kind_case
from app.common.filenames import InvalidFilenameError, filename_from_key
from app.common.pagination import paginate
from app.common.search import ilike_contains
from app.database import AsyncSessionLocal, release_connection
from app.errors import (
    ConnectorNotFoundError,
    GenerationInProgressError,
    MessageNotFoundError,
    NotAssistantMessageError,
    QueuedMessageLimitError,
    QueuedMessageNotFoundError,
    SessionHasExpertError,
    SessionIdleError,
    SessionNotFoundError,
    ShareRecipientsError,
    ShareSnapshotChangedError,
    TeamTaskProjectError,
)
from app.models.library_file import LibraryFile
from app.models.mcp_server import MCPServer
from app.models.message import Message, MessageRole
from app.models.message_feedback import MessageFeedback
from app.models.project import Project
from app.models.project_activity import ProjectActivityAction
from app.models.project_member import ProjectMember, ProjectRole
from app.models.queued_message import QueuedMessage
from app.models.session import AgentType, Session, SessionStatus, ThinkingEffort
from app.models.session_files import SessionFile, SessionFileOrigin
from app.models.session_share import SessionShare, SessionShareRecipient
from app.models.session_site import SessionSite
from app.models.session_turn import TerminationReason
from app.models.user import User
from app.rate_limit import limiter
from app.schemas.collection_response import PaginatedResponse, PaginationMeta
from app.schemas.file import (
    DownloadUrlResponse,
    PreviewUrlResponse,
    SessionFileResponse,
    UploadUrlRequest,
    UploadUrlResponse,
)
from app.schemas.mail import EmailDraftDecision, EmailDraftOutcomeResponse
from app.schemas.message_feedback import FeedbackResponse, FeedbackUpsert
from app.schemas.session import (
    QUEUED_MESSAGES_MAX,
    CancelAcceptedResponse,
    EditedFileCreate,
    EditedFileResponse,
    EditedFileUploadUrlRequest,
    ExpertReference,
    MessageCreate,
    MessageInput,
    MessagePageResponse,
    MessageQueuedResponse,
    MessageResponse,
    QueuedMessageCreate,
    QueuedMessageOrder,
    QueuedMessageResponse,
    SessionCreate,
    SessionDetailResponse,
    SessionResponse,
    SessionUpdate,
    TitleGenerateRequest,
    TitleGenerateResponse,
    TurnPageResponse,
    TurnSummary,
)
from app.schemas.session_share import ShareCreate, ShareResponse, ShareSettings
from app.schemas.site import SessionSiteResponse
from app.services import credits, file_storage, workspace as workspace_service
from app.services.connector import ownership as connector_ownership
from app.services.expert import render_expert_reminder, require_ready_expert
from app.services.file_storage import (
    SESSION_FILE_POLICY,
    InlinePreviewNotAllowedError,
)
from app.services.localized_text import DEFAULT_LOCALE, normalize_locale, resolve
from app.services.mail import accounts as mail_accounts, email_drafts
from app.services.mail.briefing import render_mail_reminder
from app.services.meeting.briefing import render_meeting_reminder
from app.services.project import (
    access as project_access,
    activity as project_activity,
    work_items as project_work_items,
)
from app.services.redis import SESSION_STREAM_PREFIX, cancel_channel, stream_key
from app.services.session import (
    build_session,
    cancel_unclaimed_turn,
    connectors as session_connectors,
    edited_files,
    generate_title,
    mail_accounts as session_mail_accounts,
    pinning as session_pinning,
    queue_user_message,
    record_cancel_request,
    sharing,
    stream_events,
    upgrade_agent_type,
)
from app.services.session.enqueue import bind_session_files, resolve_team_picks
from app.services.session.files import (
    assert_file_belongs_to_session,
    assert_upload_quota,
)
from app.services.session.message_queue import (
    dispatch_queued_message,
    hold_queue,
    list_queued_messages,
    queue_is_moving,
    steer_open_turn,
    waiting,
)
from app.services.team.members import accounts_by_email
from app.services.user import publish_session_status, publish_session_update
from config import settings

logger = logging.getLogger(__name__)

#: Most turns one scroll-back request may ask for. A page is the next
#: screenful, and an unbounded one hands back the whole-history payload that
#: paging exists to avoid.
MAX_TURN_LIMIT = 50

#: Turns a scroll-back page carries when the caller does not say. Larger than
#: the handful a session opens on: by the time someone is scrolling back they
#: are looking for something, and one exchange per request is a grind.
DEFAULT_HISTORY_TURNS = 5

#: ``PATCH`` fields that are not activity on the session: sent on their own,
#: they leave its place among the recent ones alone.
_NOT_ACTIVITY = frozenset({"pinned", "thinking_effort", "workspace_id"})

router = APIRouter(tags=["sessions"])


async def _get_or_404(
    db: AsyncSession,
    session_id: str | uuid.UUID,
    user_id: int,
    *,
    for_update: bool = False,
) -> Session:
    """Return the session row iff it exists, is not soft-deleted, AND
    the caller owns it.

    404 (not 403) on an ownership miss so the existence of other users'
    session ids isn't leaked. ``deleted_at IS NULL`` is folded into the
    query so every endpoint funnelling through here treats a
    soft-deleted session as gone.

    ``for_update`` takes a row-level lock held until the transaction
    ends — used by ``delete_session`` so its status check and tombstone
    serialize against ``queue_user_message``'s own ``FOR UPDATE`` lock,
    by ``cancel_session`` so the queue it holds is held before the turn
    can end, by ``create_share`` so two rotations cannot both insert, and by
    ``update_session`` when it moves a session between projects, whose
    LITE → FULL upgrade runs under the lock enqueue takes.
    """
    stmt = select(Session).where(
        Session.id == session_id,
        Session.user_id == user_id,
        Session.deleted_at.is_(None),
    )
    if for_update:
        stmt = stmt.with_for_update()
    session = (await db.execute(stmt)).scalar_one_or_none()
    if session is None:
        raise SessionNotFoundError("Session not found.")
    return session


async def _readable_or_404(db: AsyncSession, session_id: str | uuid.UUID, user_id: int) -> Session:
    """:func:`_get_or_404` for reading: the caller's own session, or one in
    a project they are a member of. A project's members read one another's
    sessions; only the owner writes to one, so this guards reads alone.
    """
    member_of_its_project = (
        select(ProjectMember.project_id)
        .join(Project, Project.id == ProjectMember.project_id)
        .where(
            ProjectMember.project_id == Session.project_id,
            ProjectMember.user_id == user_id,
            Project.deleted_at.is_(None),
        )
        .exists()
    )
    session = await db.scalar(
        select(Session).where(
            Session.id == session_id,
            Session.deleted_at.is_(None),
            (Session.user_id == user_id) | member_of_its_project,
        )
    )
    if session is None:
        raise SessionNotFoundError("Session not found.")
    return session


async def _project_to_write_in(db: AsyncSession, user_id: int, project_id: uuid.UUID) -> Project:
    """The project a session is created in or moved into, locked so it
    cannot be deleted meanwhile (see ``app/models/project.py``): one the
    caller may edit, and in use."""
    project, _ = await project_access.require_project(
        db,
        user_id=user_id,
        project_id=project_id,
        role=ProjectRole.EDITOR,
        open=True,
        for_update=True,
    )
    return project


def _response(session: Session, owner_name: str | None, viewer_id: int) -> SessionResponse:
    """A session as ``viewer_id`` reads it. A pin and workspace belong to
    its owner's own sidebar, so another member reads neither."""
    update: dict[str, object] = {"owner_name": owner_name}
    if session.user_id != viewer_id:
        update["pinned_at"] = None
        update["workspace_id"] = None
    return SessionResponse.model_validate(session).model_copy(update=update)


def _turn_effort(body: MessageInput, session: Session) -> ThinkingEffort | None:
    """How hard a message's turn thinks: its own pick, ``null`` included,
    else the session's. Only the turn takes it; the session is unchanged."""
    if "thinking_effort" in body.model_fields_set:
        return body.thinking_effort
    return session.thinking_effort


async def _owned_connector_or_404(db: AsyncSession, connector_id: int, user_id: int) -> None:
    """404 unless *connector_id* is one of this user's Connectors.

    404 rather than the 400 a whole selection gets (``ConnectorNotOwnedError``):
    there the id is one of several in a body the client composed, and naming
    it back is the useful answer; here it is the path, and a 404 keeps the
    existence of other users' Connectors unsaid — the rule :func:`_get_or_404`
    already follows.
    """
    exists = await db.execute(
        select(MCPServer.id).where(
            MCPServer.id == connector_id,
            MCPServer.user_id == user_id,
        )
    )
    if exists.scalar_one_or_none() is None:
        raise ConnectorNotFoundError("Connector not found.")


async def _turn_start_id(
    db: AsyncSession,
    session_id: uuid.UUID,
    turn_limit: int,
    before: int | None,
) -> int | None:
    """Id of the USER message that opens the oldest turn of a page.

    A turn is a USER message plus every ASSISTANT message answering it, so
    the page boundary is the ``turn_limit``-th USER row counting back from
    ``before`` (or from the end). ``None`` means the session does not have
    that many turns left and the page therefore runs to its start.

    Paging by turn rather than by row is what keeps a page from opening on
    half an answer: a row-counted window lands mid-turn as often as not,
    and the question that produced the visible reply is then the first thing
    the reader has to go fetch.

    Ordered by id alone though the detail sort is ``(created_at, id)``. The
    two agree — ids are handed out in insert order and ``created_at`` is
    transaction-scoped, which is exactly why id is already the tiebreaker —
    and only a single scalar can serve as a cursor.
    """
    stmt = (
        select(Message.id)
        .where(Message.session_id == session_id, Message.role == MessageRole.USER)
        .order_by(Message.id.desc())
        .limit(1)
        .offset(turn_limit - 1)
    )
    if before is not None:
        stmt = stmt.where(Message.id < before)
    return (await db.execute(stmt)).scalar_one_or_none()


async def _has_messages_before(
    db: AsyncSession,
    session_id: uuid.UUID,
    message_id: int,
) -> bool:
    stmt = (
        select(Message.id).where(Message.session_id == session_id, Message.id < message_id).limit(1)
    )
    return (await db.execute(stmt)).scalar_one_or_none() is not None


async def _load_messages(
    db: AsyncSession,
    session_id: uuid.UUID,
    user_id: int,
    *,
    turn_limit: int | None = None,
    start_id: int | None = None,
    before: int | None = None,
) -> tuple[list[MessageResponse], bool]:
    """Load a session's messages, projected into the response shape.

    Returns the rows and whether older ones exist above them.

    LEFT JOINs ``message_feedback`` filtered by ``user_id`` so each
    message ships with the current user's feedback (or ``None`` if
    they haven't voted). The filter goes *into* the join condition,
    not a WHERE clause — otherwise messages without a feedback row
    would be dropped from the result.

    History pages count back ``turn_limit`` turns; a focused window already
    knows its inclusive ``start_id``. With neither bound, read from the start.
    """
    if turn_limit is not None:
        start_id = await _turn_start_id(db, session_id, turn_limit, before)
        # Fewer turns left than asked for: the page runs to the start of the
        # session. Assistant rows preceding the first USER row come with it —
        # they belong to no turn and would otherwise be unreachable.
        if start_id is None and before is None:
            turn_limit = None

    stmt = (
        select(Message, MessageFeedback)
        .outerjoin(
            MessageFeedback,
            sa.and_(
                MessageFeedback.message_id == Message.id,
                MessageFeedback.user_id == user_id,
            ),
        )
        .where(Message.session_id == session_id)
        # Secondary sort on id: ``now()`` is transaction-scoped, so a USER
        # row and the worker's ASSISTANT row committed in one transaction
        # share a ``created_at`` — id breaks the tie in insert order.
        .order_by(Message.created_at.asc(), Message.id.asc())
    )
    if start_id is not None:
        stmt = stmt.where(Message.id >= start_id)
    if before is not None:
        stmt = stmt.where(Message.id < before)

    rows = (await db.execute(stmt)).all()
    messages = [
        MessageResponse(
            id=message.id,
            role=message.role.value,
            blocks=message.blocks,
            created_at=message.created_at,
            feedback=(FeedbackResponse.model_validate(feedback) if feedback is not None else None),
        )
        for message, feedback in rows
    ]
    has_more = (
        await _has_messages_before(db, session_id, messages[0].id)
        if messages and (start_id is not None or before is not None)
        else False
    )
    return messages, has_more


def _usage_unlimited() -> bool:
    """The message rate limit is off with the rest of the usage limits."""
    return not settings.usage_limits_enabled


@router.post("/sessions", status_code=status.HTTP_201_CREATED)
@limiter.limit("30/minute")
async def create_session(
    request: Request,
    body: SessionCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> SessionResponse:
    # Ownership-filter the requested Connectors here: they are this
    # request's untrusted input, and the shared builder takes ids that have
    # already been vetted.
    configured = await connector_ownership.require_owned_connectors(
        db, user_id=current_user.id, ids=body.connectors
    )
    mailboxes = await mail_accounts.require_owned(db, current_user.id, body.mail_accounts)
    project = (
        await _project_to_write_in(db, current_user.id, body.project_id)
        if body.project_id is not None
        else None
    )
    if body.work_item_id is not None:
        assert project is not None  # ``SessionCreate`` names a to-do only with its project.
        # Safe to point at once read: deleting a to-do locks the project
        # first, and this request holds that lock to its commit. The to-do
        # itself is locked as an edit locks it, since starting may move it
        # from 待办 to 进行中.
        work_item = await project_work_items.get(db, project.id, body.work_item_id, for_update=True)
        if project_work_items.start(work_item):
            project_activity.record(
                db,
                project.id,
                current_user.id,
                ProjectActivityAction.WORK_ITEM_UPDATED,
                work_item.title,
            )
    if body.expert_id is not None:
        await require_ready_expert(db, body.expert_id)
    if body.workspace_id is not None:
        await workspace_service.require_workspace(
            db, user_id=current_user.id, workspace_id=body.workspace_id, for_update=True
        )
    session = await build_session(
        db,
        user_id=current_user.id,
        title=body.title,
        tier=body.tier,
        agent_type=body.agent_type,
        thinking_effort=body.thinking_effort,
        connector_ids=configured,
        mail_account_ids=mailboxes,
        project_id=body.project_id,
        workspace_id=body.workspace_id,
        expert_id=body.expert_id,
        mail_conversation=body.mail_conversation,
    )
    if project is not None:
        session.work_item_id = body.work_item_id
        project.updated_at = func.now()
        project_activity.record(
            db, project.id, current_user.id, ProjectActivityAction.TASK_CREATED, session.title
        )
    await db.commit()
    await db.refresh(session)
    return _response(session, current_user.name, current_user.id)


@router.get("/sessions")
async def list_sessions(
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    search: Annotated[str | None, Query()] = None,
    project_id: Annotated[uuid.UUID | None, Query()] = None,
    source: Annotated[Literal["work_item", "direct"] | None, Query()] = None,
    mail_conversation: Annotated[bool | None, Query()] = None,
    workspace_id: Annotated[uuid.UUID | None, Query()] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[SessionResponse]:
    """List the caller's non-deleted sessions: pinned ones first, the most
    recently pinned on top, then the rest, most recently updated first.
    Project lists use update order alone. Only the caller's own sessions
    carry their pin and workspace.

    ``search`` is an optional substring match on the session title,
    applied server-side (like ``GET /sessions/files``) so the client can
    search the caller's whole history rather than whichever pages it
    happens to have loaded. A session with no title never matches — SQL
    ``NULL ILIKE`` is NULL — which is the wanted answer: an untitled row
    has nothing to match against.

    ``project_id`` lists all members' sessions in that project and requires
    membership (404 otherwise). There ``source`` narrows them to the ones
    started from a to-do (``work_item``) or not (``direct``).

    ``workspace_id`` requires an owned workspace (404 otherwise) and limits
    results to the caller's sessions in it, including legacy unassigned
    sessions for the default workspace. With both filters, only the caller's
    sessions in both the project and the workspace are returned.

    ``mail_conversation`` narrows the list to the sessions started on the
    mail page (``true``) or the rest (``false``).
    """
    conditions: list[ColumnElement[bool]] = [Session.deleted_at.is_(None)]
    # Keep project ordering even when filtering down to the caller's tasks.
    order: list[UnaryExpression[Any]] = [Session.updated_at.desc()]
    if project_id is None:
        order.insert(0, Session.pinned_at.desc().nulls_last())
    else:
        await project_access.require_project(db, user_id=current_user.id, project_id=project_id)
        conditions.append(Session.project_id == project_id)
        if source == "work_item":
            conditions.append(Session.work_item_id.is_not(None))
        elif source == "direct":
            conditions.append(Session.work_item_id.is_(None))
    if workspace_id is not None:
        workspace = await workspace_service.require_workspace(
            db, user_id=current_user.id, workspace_id=workspace_id
        )
        conditions.append(workspace_service.session_filter(workspace))
    elif project_id is None:
        conditions.append(Session.user_id == current_user.id)
    if mail_conversation is not None:
        conditions.append(Session.mail_conversation.is_(mail_conversation))
    if search:
        conditions.append(ilike_contains(Session.title, search))
    filter_clause = sa.and_(*conditions)
    base = (
        select(Session, User.name)
        .join(User, User.id == Session.user_id)
        .where(filter_clause)
        .order_by(*order)
    )
    total = (await db.execute(select(func.count(Session.id)).where(filter_clause))).scalar() or 0
    rows = (await db.execute(paginate(base, page, page_size))).tuples().all()
    return PaginatedResponse(
        items=[_response(session, owner_name, current_user.id) for session, owner_name in rows],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


# Registered BEFORE ``/sessions/{session_id}`` as a route-match-order
# guard. ``{session_id}`` is typed ``uuid.UUID`` now, so a literal like
# ``upload-url`` no longer validates as a session_id (it 422s instead of
# dispatching to a session handler) — but keeping the literal route first
# is the explicit, order-independent guarantee.
@router.post("/sessions/upload-url")
@limiter.limit(settings.rate_limit_upload_url)
async def create_session_upload_url(
    request: Request,
    body: UploadUrlRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> UploadUrlResponse:
    """Mint a presigned PUT URL for an attachment the user is about to
    send with a session message.

    Validates filename extension (whitelist in
    :mod:`app.services.file_storage`) and rejects oversize requests
    before the URL is issued. While use is limited
    (``usage_limits_enabled``), also enforces a per-user upload quota
    (total size, with a file-count backstop) so a single account can't
    squat storage by accumulating files across sessions. The eventual
    file→session binding happens when the message is enqueued
    (``services/session/enqueue.py`` inserts the ``session_files`` row);
    this endpoint is purely the "mint me a presigned URL" step.
    """
    if settings.usage_limits_enabled:
        await assert_upload_quota(db, user_id=current_user.id, incoming_size_bytes=body.size_bytes)
    try:
        return file_storage.generate_upload_url(
            body.filename,
            body.size_bytes,
            SESSION_FILE_POLICY,
        )
    except InvalidFilenameError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.get("/sessions/files")
async def list_files(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    origin: Literal["all", "upload", "deliverable"] = Query("all"),
    kind: str | None = Depends(file_kind_filter),
    search: str | None = Query(None),
    file_key: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[SessionFileResponse]:
    """List the caller's files across all their sessions, newest first.

    Declared before ``/sessions/{session_id}`` so the literal ``files``
    segment isn't parsed as a session id. Paginated server-side like
    ``GET /sessions``.

    Always scoped to the caller's non-deleted sessions and to user-facing
    files (``origin IN (UPLOAD, DELIVERABLE)`` — ``INTERNAL`` agent
    artifacts stay hidden). Optional filters, all applied server-side so
    paging stays correct: ``origin`` (``all`` / ``upload`` /
    ``deliverable``), ``kind`` (a file-type bucket classified from
    ``mime_type`` / ``filename`` via :func:`file_kind_case`), and
    ``search`` (substring match on filename or session title), and
    ``file_key`` (that one file, for its own page). ``filename``
    falls back to a key-derived name for any row not yet backfilled. Each row
    says whether the caller has saved that file to their library.
    """
    if origin == "upload":
        origin_clause = SessionFile.origin == SessionFileOrigin.UPLOAD
    elif origin == "deliverable":
        origin_clause = SessionFile.origin == SessionFileOrigin.DELIVERABLE
    else:
        origin_clause = SessionFile.origin.in_(
            (SessionFileOrigin.UPLOAD, SessionFileOrigin.DELIVERABLE)
        )

    kind_expr = file_kind_case(SessionFile.mime_type, SessionFile.filename)

    conditions = [
        Session.user_id == current_user.id,
        Session.deleted_at.is_(None),
        origin_clause,
    ]
    if kind is not None:
        conditions.append(kind_expr == kind)
    if file_key is not None:
        conditions.append(SessionFile.file_key == file_key)
    if search:
        conditions.append(
            sa.or_(
                ilike_contains(SessionFile.filename, search),
                ilike_contains(Session.title, search),
            )
        )
    filter_clause = sa.and_(*conditions)

    deduped = (
        select(
            SessionFile.id,
            SessionFile.file_key,
            SessionFile.filename,
            SessionFile.mime_type,
            SessionFile.size_bytes,
            SessionFile.created_at,
            SessionFile.origin,
            kind_expr.label("kind"),
            Session.id.label("session_id"),
            Session.title,
        )
        .join(Session, Session.id == SessionFile.session_id)
        .where(filter_clause)
        # One row per *file*, not per binding. A file can be bound to several
        # of its owner's sessions, and listing one object once per session is
        # not a library. The most recent binding wins, so the entry is
        # attributed to the session its owner is most likely looking for.
        .distinct(SessionFile.file_key)
        .order_by(
            SessionFile.file_key,
            SessionFile.created_at.desc(),
            SessionFile.id.desc(),
        )
        .subquery()
    )
    # The caller's library row for the same object, if they saved it there —
    # a library file references its object by key, as a session's does. One
    # object can be saved under two names; either row answers "is it saved".
    library_file_id = (
        select(func.min(LibraryFile.id))
        .where(
            LibraryFile.user_id == current_user.id,
            LibraryFile.team_id.is_(None),
            LibraryFile.file_key == deduped.c.file_key,
            LibraryFile.deleted_at.is_(None),
        )
        .scalar_subquery()
    )
    # ``DISTINCT ON`` dictates its own leading sort, so the page's order has
    # to be applied outside it.
    listing = select(deduped, library_file_id.label("library_file_id")).order_by(
        deduped.c.created_at.desc(),
        # Secondary sort on id keeps paging stable when timestamps tie.
        deduped.c.id.desc(),
    )
    total = (
        await db.execute(
            select(func.count(func.distinct(SessionFile.file_key)))
            .join(Session, Session.id == SessionFile.session_id)
            .where(filter_clause)
        )
    ).scalar() or 0
    rows = (await db.execute(paginate(listing, page, page_size))).all()
    return PaginatedResponse(
        items=[
            SessionFileResponse(
                file_key=row.file_key,
                filename=row.filename or filename_from_key(row.file_key),
                mime_type=row.mime_type,
                size_bytes=row.size_bytes,
                kind=row.kind,
                session_id=row.session_id,
                session_title=row.title,
                created_at=row.created_at,
                origin=row.origin,
                library_file_id=row.library_file_id,
            )
            for row in rows
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.get("/sessions/sites")
async def list_sites(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    search: str | None = Query(None),
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> PaginatedResponse[SessionSiteResponse]:
    """List the caller's published sites across all their sessions, newest first.

    A sibling of ``GET /sessions/files`` for ``publish_site`` results.
    Declared before ``/sessions/{session_id}`` so the literal ``sites``
    segment isn't parsed as a session id. Paginated server-side like
    ``GET /sessions/files``.

    Scoped to the caller's non-deleted sessions. ``search`` is an optional
    substring match on the site title or its session title, applied
    server-side so paging stays correct. Each row's public ``url`` is
    derived from its ``slug`` and the configured preview domain.
    """
    conditions = [
        SessionSite.user_id == current_user.id,
        Session.deleted_at.is_(None),
    ]
    if search:
        conditions.append(
            sa.or_(
                ilike_contains(SessionSite.title, search),
                ilike_contains(Session.title, search),
            )
        )
    filter_clause = sa.and_(*conditions)

    base = (
        select(
            SessionSite.slug,
            SessionSite.title,
            SessionSite.created_at,
            Session.id.label("session_id"),
            Session.title.label("session_title"),
        )
        .join(Session, Session.id == SessionSite.session_id)
        .where(filter_clause)
        # Secondary sort on id keeps paging stable when timestamps tie.
        .order_by(SessionSite.created_at.desc(), SessionSite.id.desc())
    )
    total = (
        await db.execute(
            select(func.count(SessionSite.id))
            .join(Session, Session.id == SessionSite.session_id)
            .where(filter_clause)
        )
    ).scalar() or 0
    rows = (await db.execute(paginate(base, page, page_size))).all()
    return PaginatedResponse(
        items=[
            SessionSiteResponse(
                url=f"{settings.site_base_url}/{row.slug}/",
                slug=row.slug,
                title=row.title,
                session_id=row.session_id,
                session_title=row.session_title,
                created_at=row.created_at,
            )
            for row in rows
        ],
        meta=PaginationMeta(total=total, page_size=page_size, page=page),
    )


@router.get("/sessions/{session_id}/history", response_model=MessagePageResponse)
async def get_session_history(
    session_id: uuid.UUID,
    before: Annotated[int, Query(gt=0)],
    turn_limit: Annotated[int, Query(ge=1, le=MAX_TURN_LIMIT)] = DEFAULT_HISTORY_TURNS,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Return the ``turn_limit`` turns immediately before message ``before``.

    The scroll-back half of ``GET /sessions/{id}?turn_limit=…``: that one
    opens a session on its last turns, this one walks further up. Ownership
    is re-checked per page — the cursor is client-supplied and names nothing
    the caller has been shown to own.

    Not ``/messages``: that path is held by the deprecated whole-list route
    below, and two GETs on one path resolve by registration order rather than
    by intent — the loser disappears from the API with nothing to say so.
    """
    await _readable_or_404(db, session_id, current_user.id)
    messages, has_more = await _load_messages(
        db, session_id, current_user.id, turn_limit=turn_limit, before=before
    )
    return MessagePageResponse(messages=messages, has_more_messages=has_more)


@router.get("/sessions/{session_id}/turns")
async def list_session_turns(
    session_id: uuid.UUID,
    before: Annotated[int, Query(gt=0)],
    offset: Annotated[int, Query(ge=0)] = 0,
    limit: Annotated[int, Query(ge=1, le=100)] = 60,
    q: str | None = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> TurnPageResponse:
    """Index user prompts strictly before the oldest live message, newest first."""
    await _readable_or_404(db, session_id, current_user.id)
    # A USER row has one text block. MessageCreate renders structured answers
    # into this same content, so the search includes them but not file metadata.
    prompt = func.coalesce(Message.blocks[0]["content"].as_string(), "")
    ranked = (
        select(
            Message.id,
            func.row_number().over(order_by=Message.id).label("position"),
            (ilike_contains(prompt, q) if q else sa.true()).label("matches"),
        )
        .where(
            Message.session_id == session_id,
            Message.role == MessageRole.USER,
            Message.id < before,
        )
        .subquery()
    )
    # Filter *after* numbering. Share only ids and ordinals between the count
    # and the page; fetch titles for the bounded page alone. The outer join
    # preserves the total even when offset is past the last match.
    hits = select(ranked.c.id, ranked.c.position).where(ranked.c.matches).cte("hits")
    count = select(func.count().label("total")).select_from(hits).subquery()
    page = select(hits).order_by(hits.c.id.desc()).offset(offset).limit(limit).subquery()
    stmt = (
        select(
            count.c.total,
            page.c.id,
            page.c.position,
            func.substr(prompt, 1, 160).label("title"),
            Message.created_at,
        )
        .select_from(count)
        .outerjoin(page, sa.true())
        .outerjoin(Message, Message.id == page.c.id)
        .order_by(page.c.id.desc())
    )
    rows = (await db.execute(stmt)).all()
    return TurnPageResponse(
        total=rows[0].total,
        items=[
            TurnSummary(
                id=row.id, position=row.position, title=row.title, created_at=row.created_at
            )
            for row in rows
            if row.id is not None
        ],
    )


@router.get("/sessions/{session_id}/turns/{message_id}")
async def get_session_turn(
    session_id: uuid.UUID,
    message_id: int,
    before: Annotated[int, Query(gt=0)],
    radius: Annotated[int, Query(ge=0, le=5)] = 2,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> MessagePageResponse:
    """The selected user turn and up to ``radius`` turns on either side.

    ``before`` excludes the live tail. As in history, ``has_more_messages``
    refers only to messages older than the returned window.
    """
    await _readable_or_404(db, session_id, current_user.id)
    turns = select(Message.id).where(
        Message.session_id == session_id,
        Message.role == MessageRole.USER,
        Message.id < before,
    )
    earlier = (
        await db.scalars(
            turns.where(Message.id <= message_id).order_by(Message.id.desc()).limit(radius + 1)
        )
    ).all()
    if not earlier or earlier[0] != message_id:
        raise MessageNotFoundError("Message not found.")

    # Stop at the first USER outside the window, not at the last one in it:
    # all replies to that last prompt still belong to the page.
    stop = await db.scalar(
        turns.where(Message.id > message_id).order_by(Message.id).offset(radius).limit(1)
    )
    messages, has_more = await _load_messages(
        db, session_id, current_user.id, start_id=earlier[-1], before=stop or before
    )
    return MessagePageResponse(messages=messages, has_more_messages=has_more)


@router.get("/sessions/{session_id}", response_model=SessionDetailResponse)
async def get_session(
    session_id: uuid.UUID,
    turn_limit: Annotated[int | None, Query(ge=1, le=MAX_TURN_LIMIT)] = None,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Return the session payload: metadata + status + structured messages.

    Single endpoint the frontend uses to render a session on open. If the
    response's ``status == "RUNNING"``, the client should additionally
    open ``/sessions/{id}/stream`` to watch the in-flight turn; otherwise
    the detail response is complete on its own.

    ``turn_limit`` returns only that many trailing turns, for sessions long
    enough that shipping the whole transcript to paint the last exchange is
    the wrong trade; ``has_more_messages`` then says whether
    ``GET /sessions/{id}/history`` has more above. Omitting it returns the
    whole history, which is what callers that have not adopted paging get.
    """
    session = await _readable_or_404(db, session_id, current_user.id)
    messages, has_more = await _load_messages(
        db, session_id, current_user.id, turn_limit=turn_limit
    )
    # Another member reads what was done, not the owner's own settings and
    # pending work: their Connectors and mailboxes, their queue, what
    # became of the emails they were drafted.
    own = session.user_id == current_user.id
    owner_name = (
        current_user.name
        if own
        else await db.scalar(select(User.name).where(User.id == session.user_id))
    )
    # Senders in the loaded page win over the same id read on an older one.
    older_reply_senders = (
        await email_drafts.list_reply_senders(db, session_id, before_message_id=messages[0].id)
        if has_more and messages
        else {}
    )
    email_draft_reply_senders = older_reply_senders | email_drafts.reply_senders_from_messages(
        message.blocks for message in messages if message.role == MessageRole.ASSISTANT.value
    )
    return SessionDetailResponse(
        id=session.id,
        user_id=session.user_id,
        owner_name=owner_name,
        work_item_id=session.work_item_id,
        title=session.title,
        status=session.status,
        tier=session.tier,
        agent_type=session.agent_type,
        project_id=session.project_id,
        workspace_id=session.workspace_id if own else None,
        team_task=session.team_task,
        expert_id=session.expert_id,
        connectors=await session_connectors.configured_ids(db, session_id) if own else [],
        mail_accounts=(await session_mail_accounts.configured_ids(db, session_id) if own else []),
        thinking_effort=session.thinking_effort,
        created_at=session.created_at,
        updated_at=session.updated_at,
        messages=messages,
        has_more_messages=has_more,
        queued_messages=await list_queued_messages(db, session_id) if own else [],
        edited_files=(
            [
                EditedFileResponse.model_validate(copy)
                for copy in await edited_files.list_for_session(db, session_id)
            ]
            if own
            else []
        ),
        email_draft_outcomes=(
            [
                EmailDraftOutcomeResponse.of(outcome)
                for outcome in await email_drafts.list_outcomes(db, session_id)
            ]
            if own
            else []
        ),
        email_draft_reply_senders=email_draft_reply_senders,
    )


@router.patch("/sessions/{session_id}")
@limiter.limit("30/minute")
async def update_session(
    request: Request,
    session_id: uuid.UUID,
    body: SessionUpdate,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
) -> SessionResponse:
    """Rename a session, move it into a project or out of one, pin or unpin
    it (:mod:`app.services.session.pinning`; 403 past the pin cap), or set
    how hard the agent thinks from the next turn (``thinking_effort``,
    ``null`` = off). The user's other tabs and devices are told
    (``session.updated``).

    ``workspace_id`` moves the session to an owned workspace, ``null`` to
    the default. Omit it to leave the workspace alone. Moving between
    workspaces alone does not change the session's recent activity time.

    A move into a project locks the project before the session — the order
    every write that changes what a project holds takes, so a move cannot
    land in a project being deleted. The session is locked for any move,
    because moving in also applies the one-way LITE → FULL upgrade, which
    runs under the lock enqueue takes.
    """
    moving = "project_id" in body.model_fields_set
    moving_workspace = "workspace_id" in body.model_fields_set
    target = (
        await _project_to_write_in(db, current_user.id, body.project_id)
        if moving and body.project_id is not None
        else None
    )
    target_workspace_id: uuid.UUID | None = None
    if moving_workspace:
        if body.workspace_id is not None:
            target_ws = await workspace_service.require_workspace(
                db, user_id=current_user.id, workspace_id=body.workspace_id, for_update=True
            )
            target_workspace_id = target_ws.id
        else:
            default_ws = await workspace_service.ensure_default_workspace(db, current_user.id)
            target_workspace_id = default_ws.id
    session = await _get_or_404(
        db, session_id, current_user.id, for_update=moving or moving_workspace
    )
    if body.title is not None:
        session.title = body.title
    if moving and session.project_id != body.project_id:
        if target is not None:
            if session.team_task:
                raise TeamTaskProjectError("A team task cannot inherit project readers.")
            # The agent reads a project's files from its sandbox.
            upgrade_agent_type(session, AgentType.FULL)
            target.updated_at = func.now()
            # A session moved into a project is a task there too.
            project_activity.record(
                db, target.id, current_user.id, ProjectActivityAction.TASK_CREATED, session.title
            )
        session.project_id = body.project_id
        # A to-do is in one project; the session has left it.
        session.work_item_id = None
    if moving_workspace:
        session.workspace_id = target_workspace_id
    if body.pinned is not None:
        await session_pinning.set_pinned(db, session, body.pinned)
    if "thinking_effort" in body.model_fields_set:
        session.thinking_effort = body.thinking_effort
    if body.model_fields_set <= _NOT_ACTIVITY:
        # Set to itself, or ``onupdate`` would stamp now() and lift the
        # session to the top of the recent ones.
        session.updated_at = Session.updated_at
    await db.commit()
    await db.refresh(session)
    response = _response(session, current_user.name, current_user.id)
    await publish_session_update(redis, user_id=current_user.id, session=response)
    return response


@router.put(
    "/sessions/{session_id}/connectors/{connector_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit("30/minute")
async def add_session_connector(
    request: Request,
    session_id: uuid.UUID,
    connector_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Switch one Connector on for this session. Idempotent.

    One Connector per request rather than a whole set on ``PATCH /sessions``:
    that is what the composer's switch does, and it is what keeps two tabs
    toggling different Connectors from overwriting each other. It also keeps
    the session's *capabilities* off the endpoint that renames it.
    """
    await _get_or_404(db, session_id, current_user.id)
    await _owned_connector_or_404(db, connector_id, current_user.id)
    await session_connectors.add(db, session_id, connector_id)
    await db.commit()


@router.delete(
    "/sessions/{session_id}/connectors/{connector_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit("30/minute")
async def remove_session_connector(
    request: Request,
    session_id: uuid.UUID,
    connector_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Switch one Connector off. Idempotent — a no-op when it was not on.

    Owning the session is the whole authorization: the delete is scoped to
    this session's row, so an id that is not the caller's reaches nothing.
    Requiring the Connector to still exist — as the PUT does, because it
    writes a reference to it — would make the one case this must handle a
    404: a Connector deleted in another tab is already gone from here by
    cascade, and a client that has not caught up would be told its attempt
    to switch off something it can still see had failed.
    """
    await _get_or_404(db, session_id, current_user.id)
    await session_connectors.remove(db, session_id, connector_id)
    await db.commit()


@router.put(
    "/sessions/{session_id}/mail-accounts/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit("30/minute")
async def add_session_mail_account(
    request: Request,
    session_id: uuid.UUID,
    account_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Let this session's agent read one of the caller's mailboxes, from the
    next turn on. Idempotent. One mailbox per request, like the Connector
    switches, so two tabs flipping different mailboxes do not collide."""
    await _get_or_404(db, session_id, current_user.id)
    await mail_accounts.get_account(db, current_user.id, account_id)
    await session_mail_accounts.add(db, session_id, account_id)
    await db.commit()


@router.delete(
    "/sessions/{session_id}/mail-accounts/{account_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit("30/minute")
async def remove_session_mail_account(
    request: Request,
    session_id: uuid.UUID,
    account_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> None:
    """Stop this session's agent reading a mailbox. Idempotent, and like the
    Connector switch it does not require the mailbox to still exist: one
    disconnected in another tab is already off here by cascade."""
    await _get_or_404(db, session_id, current_user.id)
    await session_mail_accounts.remove(db, session_id, account_id)
    await db.commit()


@router.post("/sessions/{session_id}/email-drafts/{tool_use_id}")
@limiter.limit(settings.rate_limit_email_draft)
async def act_on_email_draft(
    request: Request,
    session_id: uuid.UUID,
    tool_use_id: str,
    body: EmailDraftDecision,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> EmailDraftOutcomeResponse:
    """Send an email the agent drafted, or save it to the mailbox's drafts,
    as the caller approved it. The only way mail leaves a user's mailbox:
    the agent drafts, and this is the user's click. Once per draft."""
    await _get_or_404(db, session_id, current_user.id)
    outcome = await email_drafts.act_on_draft(db, current_user.id, session_id, tool_use_id, body)
    return EmailDraftOutcomeResponse.of(outcome)


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT)
@limiter.limit("30/minute")
async def delete_session(
    request: Request,
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Soft-delete a session (sets ``deleted_at``); 409 while RUNNING.

    The row + children are retained (credit_reservation back-link
    stays intact for billing/audit); the session just vanishes from
    the user's list and 404s on direct access. RUNNING is refused to
    avoid racing the worker — the caller retries once terminal.

    Any still-``OPEN`` reservation (a rare sweeper-lag artifact, since
    the session is terminal here) is closed by
    ``settle_open_for_session`` from durable ``session_turn`` usage —
    settle if the turn was used, refund if not, atomic with the
    tombstone. We do NOT blanket-refund: refunding a used turn just
    because the user tidied their list would be a revenue bug.

    Redis stream cleanup is best-effort; failure is logged, not
    raised — the worker's ``expire_stream`` TTL reaps the orphan.

    The row is locked (``for_update``) so the status check + tombstone is
    atomic against ``queue_user_message``: a concurrent enqueue either
    commits first (we then see ``RUNNING`` and 409) or blocks on our lock
    and finds the session gone afterward — never a turn on a deleted row.
    """
    session = await _get_or_404(
        db,
        session_id,
        current_user.id,
        for_update=True,
    )
    if session.status == SessionStatus.RUNNING:
        raise GenerationInProgressError("Cannot delete a session while a generation is in progress")
    await credits.settle_open_for_session(db, session.id)
    session.deleted_at = func.now()
    copies = await sharing.remove_share(db, session.id) if session.share_snapshot_required else {}
    await db.commit()
    await sharing.discard_snapshot_files(copies)

    try:
        await redis.delete(stream_key(SESSION_STREAM_PREFIX, str(session_id)))
    except Exception:
        logger.warning(
            "Failed to delete Redis stream for session %s — TTL will reap it",
            session_id,
            exc_info=True,
        )


@router.post(
    "/sessions/{session_id}/messages",
    response_model=MessageQueuedResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(settings.rate_limit_message_create, exempt_when=_usage_unlimited)
async def create_message(
    request: Request,
    session_id: uuid.UUID,
    body: MessageCreate,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
    locale: str = Query(default=DEFAULT_LOCALE),
):
    """Create a user message and enqueue LLM generation to the worker.

    ``locale`` is the sender's: an expert brought in, and skills picked,
    are named on the message in that language — as the composer showed.

    Every refusal ``queue_user_message`` can make is a typed ``AppError``
    that reaches the client as its own ``error_type``. The DB-lease design
    has no Redis-enqueue failure path: ``publish_wake`` is best-effort and
    never raises into this handler.
    """
    session = await _get_or_404(db, session_id, current_user.id)
    locale = normalize_locale(locale)
    # Ids only: titles and subjects are the client's, and stay out of what
    # the model is told.
    reminders: list[str] = []
    agent_type = body.agent_type
    expert_reference: ExpertReference | None = None
    expert_skills: list[str] = []
    if body.expert_id is not None:
        if session.expert_id is not None:
            raise SessionHasExpertError(f"Session {session_id} already runs under an expert.")
        expert = await require_ready_expert(db, body.expert_id)
        reminders.append(render_expert_reminder(expert))
        expert_skills = expert.skills
        expert_reference = ExpertReference(
            id=expert.id,
            display_name=resolve(expert.display_name, expert.display_name_i18n, locale),
        )
        # Its skills run in the sandbox, as a project's do.
        agent_type = AgentType.FULL
    if body.meetings:
        reminders.append(render_meeting_reminder([meeting.id for meeting in body.meetings]))
    if body.mail_messages:
        providers = await mail_accounts.owned_providers(
            db, current_user.id, (message.account_id for message in body.mail_messages)
        )
        # An email's mailbox is switched on with it, in this transaction: the
        # turn reads only the mailboxes on when it is enqueued.
        for account_id in providers:
            await session_mail_accounts.add(db, session_id, account_id)
        reminders.append(
            render_mail_reminder(
                [
                    (providers[message.account_id], message.message_id)
                    for message in body.mail_messages
                ]
            )
        )
    await queue_user_message(
        db,
        redis,
        session,
        content=body.content,
        files=body.files,
        skills=body.skills,
        agent_type=agent_type,
        timezone=body.timezone,
        thinking_effort=_turn_effort(body, session),
        answers=body.answers,
        meetings=body.meetings,
        mail_messages=body.mail_messages,
        expert=expert_reference,
        expert_skills=expert_skills,
        reminders=reminders or None,
        locale=locale,
    )
    return MessageQueuedResponse()


async def _queued_message_or_404(
    db: AsyncSession, session_id: uuid.UUID, queued_message_id: int
) -> QueuedMessage:
    """The waiting message, in a session already resolved as the caller's.

    Every queue endpoint takes the session's row lock first, which is the
    lock a dispatch holds: a message read here cannot go out as a turn
    before the caller commits. The worker's take holds no such lock, so the
    running turn may still take it in between — a write that must not land
    on a taken message states the condition itself, as the delete does.
    """
    queued = (
        await db.execute(
            select(QueuedMessage).where(
                QueuedMessage.id == queued_message_id,
                QueuedMessage.session_id == session_id,
                waiting(),
            )
        )
    ).scalar_one_or_none()
    if queued is None:
        raise QueuedMessageNotFoundError("Queued message not found.")
    return queued


@router.post(
    "/sessions/{session_id}/queued-messages",
    response_model=QueuedMessageResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(settings.rate_limit_message_create, exempt_when=_usage_unlimited)
async def create_queued_message(
    request: Request,
    session_id: uuid.UUID,
    body: QueuedMessageCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
    locale: str = Query(default=DEFAULT_LOCALE),
):
    """Queue a message behind the session's running turn, or behind the
    queued messages about to go out once it has completed.

    ``locale`` is the sender's, kept for when it goes out: the skills it
    picks are named on the message in that language, as ``create_message``
    names a message sent by hand.

    See ``app/workers/message_queue_dispatcher.py`` for what carries a queue
    on and what holds it. The state is read under the row lock the worker's
    terminal write and the dispatcher also take, so a session with nothing
    to wait on answers 409 ``session_idle`` — the message is then an
    ordinary one for the client to send — rather than leaving it queued
    behind nothing.
    """
    session = await _get_or_404(db, session_id, current_user.id, for_update=True)
    queue = await list_queued_messages(db, session_id)
    if session.status != SessionStatus.RUNNING and not queue_is_moving(session, queue):
        raise SessionIdleError("Nothing in this session to wait for.")
    if len(queue) >= QUEUED_MESSAGES_MAX:
        raise QueuedMessageLimitError(QUEUED_MESSAGES_MAX)
    await resolve_team_picks(db, current_user.id, body.skills)
    # Bound now, as a sent message's are: the queue can wait for days, and the
    # orphan rule reaps an unbound upload after one.
    bound_keys = await bind_session_files(
        db, session_id=session_id, user_id=current_user.id, files=body.files
    )
    queued = QueuedMessage(
        session_id=session_id,
        position=queue[-1].position + 1 if queue else 0,
        content=body.content,
        files=[file_ref.model_dump() for file_ref in body.files],
        skills=[
            item if isinstance(item, str) else item.model_dump(mode="json") for item in body.skills
        ],
        timezone=body.timezone,
        locale=normalize_locale(locale),
        thinking_effort=_turn_effort(body, session),
    )
    db.add(queued)
    await file_storage.retain(file_storage.SESSION_FILE_POLICY, bound_keys)
    await db.flush()
    # ``steer`` is derived, so the database answers it — before the commit,
    # while the row is still this transaction's alone.
    await db.refresh(queued, ["steer"])
    await db.commit()
    return queued


@router.put(
    "/sessions/{session_id}/queued-messages/order",
    response_model=list[QueuedMessageResponse],
)
async def reorder_queued_messages(
    session_id: uuid.UUID,
    body: QueuedMessageOrder,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Put the session's queue in the order of ``body.ids``.

    The client orders the queue it last saw, which may no longer be the
    queue: a message can have gone out since. So the request is read as an
    ordering rather than checked as a permutation — ids no longer waiting
    are ignored, and a waiting message the client did not name keeps its
    place after the ones it did. The answer is the queue as it now stands.
    """
    await _get_or_404(db, session_id, current_user.id, for_update=True)
    queue = await list_queued_messages(db, session_id)
    rank = {queued_message_id: index for index, queued_message_id in enumerate(body.ids)}
    # A stable sort: unnamed messages all rank last and keep their order.
    queue.sort(key=lambda queued: rank.get(queued.id, len(rank)))
    for position, queued in enumerate(queue):
        queued.position = position
    await db.commit()
    # Read back: ``steer`` is derived, and a row's flush expires it.
    return await list_queued_messages(db, session_id)


@router.delete(
    "/sessions/{session_id}/queued-messages/{queued_message_id}",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def delete_queued_message(
    session_id: uuid.UUID,
    queued_message_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Take a waiting message back. Nothing was reserved for it; its files,
    bound when it was queued, stay the session's, as any file sent to the
    session does.

    One statement, waiting or not decided by the delete itself: a message
    the running turn took a moment ago is the agent's, and a 404 here, never
    deleted under it — the owner would be told it was taken back, and
    editing it would send it twice.
    """
    await _get_or_404(db, session_id, current_user.id, for_update=True)
    deleted = await db.execute(
        delete(QueuedMessage)
        .where(
            QueuedMessage.id == queued_message_id,
            QueuedMessage.session_id == session_id,
            waiting(),
        )
        .returning(QueuedMessage.id)
    )
    if deleted.scalar_one_or_none() is None:
        raise QueuedMessageNotFoundError("Queued message not found.")
    await db.commit()


@router.post(
    "/sessions/{session_id}/queued-messages/{queued_message_id}/dispatch",
    response_model=MessageQueuedResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit(settings.rate_limit_message_create, exempt_when=_usage_unlimited)
async def dispatch_queued_message_now(
    request: Request,
    session_id: uuid.UUID,
    queued_message_id: int,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Send a waiting message now, whichever place it holds in the queue.

    For a queue that is not moving on its own — its last turn was stopped
    or failed, or the queue is held. Refused exactly as ``POST /messages``
    would be, ``generation_in_progress`` included, and the message stays
    queued.
    """
    session = await _get_or_404(db, session_id, current_user.id, for_update=True)
    queued = await _queued_message_or_404(db, session_id, queued_message_id)
    await dispatch_queued_message(db, redis, session, queued)
    return MessageQueuedResponse()


@router.post(
    "/sessions/{session_id}/queued-messages/{queued_message_id}/steer",
    response_model=QueuedMessageResponse,
)
@limiter.limit(settings.rate_limit_message_create, exempt_when=_usage_unlimited)
async def steer_with_queued_message(
    request: Request,
    session_id: uuid.UUID,
    queued_message_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Have a waiting message reach the session's open turn instead of
    waiting for it to end: the worker takes it before the agent's next model
    call, and it leaves the queue then. Its files and skills go with it. The
    request is for that turn alone; one that ends first leaves the message
    waiting as any other.

    409 ``session_idle`` when no turn runs: there is nothing to steer, and
    the queue sends it on as it is.
    """
    session = await _get_or_404(db, session_id, current_user.id, for_update=True)
    queued = await _queued_message_or_404(db, session_id, queued_message_id)
    await steer_open_turn(db, session, queued)
    return queued


@router.post(
    "/sessions/{session_id}/cancel",
    status_code=status.HTTP_202_ACCEPTED,
    response_model=CancelAcceptedResponse,
)
@limiter.limit("30/minute")
async def cancel_session(
    request: Request,
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    redis: aioredis.Redis = Depends(get_redis),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Request cancellation of an in-progress session.

    Returns 202 immediately — the cancel is asynchronous. The worker
    holding the session picks up the pub/sub signal, fires
    :meth:`axon.Agent.cancel`, and the final ``agent.stopped`` event
    (with ``stop_reason="cancelled"``) arrives to the client via the
    existing SSE stream.

    **A session that is already terminal is a no-op, not an error.** What
    the caller asked for — this turn not running — already holds, so 202
    is the honest answer; it used to be a 409, which reported a failure
    for a request whose outcome was already true. The case is not rare
    and not a race the client can win: the stop button is driven by the
    live stream, and that stream can die in a way the browser never
    surfaces (a suspend, a Wi-Fi handover, an idle timeout at the load
    balancer), so the button outlives the turn and the next click landed
    on a session the worker had finished minutes ago. The client-side
    half of that is fixed separately (the frontend cross-checks the
    per-user channel and stands the stream down), but a button that is
    briefly wrong must not produce a red error when pressed.

    Nothing is published for a terminal session: there is no worker
    listening, and ``cancel_unclaimed_turn`` only matches a ``PENDING``
    turn, which a terminal session does not have. That case answers
    ``already_stopped: true`` — accepting the request quietly is not
    enough on its own, because a caller's running state is normally
    released by the ``agent.stopped`` a signalled worker sends, and here
    no event is ever coming. The flag is what lets the client stand its
    own state down instead of waiting for one that never arrives.


    The payload is the :class:`TerminationReason` the worker stamps on
    the turn — ``user_cancelled`` here; the budget enforcer publishes
    ``insufficient_credits`` on the same channel. The worker treats an
    empty/unknown payload as ``user_cancelled``, so the two sides can
    deploy independently.

    A turn still ``PENDING`` in the queue has no worker listening on the
    cancel channel, so the pub/sub signal would be dropped and the turn
    later claimed and billed. :func:`cancel_unclaimed_turn` hard-cancels
    (and refunds) that case directly in the DB; only a claimed/``RUNNING``
    turn takes the pub/sub path for graceful mid-turn shutdown.

    A ``RUNNING`` turn's stop is recorded on it as well
    (:func:`record_cancel_request`), in the same commit, and its worker
    reads it with its next lease renewal. The publish only makes it
    immediate, so one that fails is logged, not answered with an error:
    the stop is already on its way.

    **The session's queue is held** (:func:`hold_queue`), before either
    path: a stop is not followed by the next queued message going out on
    its own, even when it lands as the answer finishes and the turn ends
    ``COMPLETE`` after all. The queue moves again as any held one does.
    The session's row is locked for it, so the turn's terminal write and
    the queue's dispatcher come wholly before this stop or wholly after:
    a turn that ended first reads as already stopped, and one that ends
    after finds its queue held.
    """
    session = await _get_or_404(db, session_id, current_user.id, for_update=True)
    if session.status != SessionStatus.RUNNING:
        logger.info(
            "cancel: session %s is already %s — nothing to stop",
            session_id,
            session.status.value,
        )
        return CancelAcceptedResponse(already_stopped=True)
    await hold_queue(db, session_id)
    if await cancel_unclaimed_turn(db, session_id=session_id):
        await db.commit()
        # Hard-cancelled in the DB with no worker in the picture, so no
        # ``agent.stopped`` follows this one either, and no worker announces
        # it to the user's other tabs.
        await publish_session_status(
            redis,
            user_id=current_user.id,
            session_id=session_id,
            status=SessionStatus.CANCELLED,
        )
        return CancelAcceptedResponse(already_stopped=True)
    await record_cancel_request(db, session_id=session_id, reason=TerminationReason.USER_CANCELLED)
    await db.commit()
    try:
        await redis.publish(
            cancel_channel(str(session_id)),
            TerminationReason.USER_CANCELLED.value,
        )
    except RedisError:
        logger.warning(
            "cancel: publish failed for session %s; the worker reads the stop "
            "with its next lease renewal",
            session_id,
            exc_info=True,
        )
    return CancelAcceptedResponse()


@router.get("/sessions/{session_id}/stream")
async def stream_session(
    session_id: uuid.UUID,
    redis: aioredis.Redis = Depends(get_redis_streaming),
    current_user: User = Depends(authenticate_for_streaming),
    last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
):
    """Stream live SSE events for an in-flight generation.

    Cold history (completed turns) is served exclusively by
    ``GET /sessions/{id}``; this endpoint is only meaningful while a
    generation is actively running. Clients should call it iff the
    session payload reports ``status == "RUNNING"``.

    Both auth and ownership check use short-lived DB sessions that close
    before the SSE stream begins — see :func:`authenticate_for_streaming`
    for the rationale. The stream itself reads from Redis only.

    ``Last-Event-ID`` is sent automatically by the browser's
    ``EventSource`` on reconnect; passing it through resumes the
    stream after that entry instead of re-replaying everything (the
    reducer is not idempotent on chunked events — see
    :func:`stream_events` for the full rationale).
    """
    async with AsyncSessionLocal() as db:
        await _readable_or_404(db, session_id, current_user.id)
    return EventSourceResponse(stream_events(redis, str(session_id), last_event_id=last_event_id))


@router.get(
    "/sessions/{session_id}/messages",
    response_model=list[MessageResponse],
    deprecated=True,
)
async def list_messages(
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Deprecated — use ``GET /sessions/{id}`` for the structured payload,
    or ``GET /sessions/{id}/history`` to page back through a long one."""
    await _readable_or_404(db, session_id, current_user.id)
    messages, _ = await _load_messages(db, session_id, current_user.id)
    return messages


@router.post("/sessions/titles", response_model=TitleGenerateResponse)
@limiter.limit("10/minute")
async def generate_session_title(
    request: Request,
    body: TitleGenerateRequest,
    _user: User = Depends(authenticate_and_get_user),
) -> TitleGenerateResponse:
    """Stateless LLM-backed title generator for a conversation.

    Takes the user's first-message content and returns a short title.
    No session_id required and no DB writes — the frontend persists
    the result via ``PATCH /sessions/{id}`` once the session row
    exists. Splitting the two lets the sidebar show a real title as
    soon as the user hits send, without waiting for the agent turn.

    Auth: any logged-in user can call it. The ``_user`` dependency
    is what enforces that — without it, an anonymous attacker could
    burn the LLM's billing by spamming this endpoint. No further
    scoping is meaningful since no resource is read or written.
    """
    try:
        title = await generate_title(body.content)
    except OpenAIError:
        logger.exception("Title generation failed")
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Title generation failed",
        )
    return TitleGenerateResponse(title=title)


#
# Singleton sub-resource of the session: one share per session.
# Read-only recipient access is checked in app.api.public.share.


@router.post(
    "/sessions/{session_id}/share",
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("10/minute")
async def create_share(
    request: Request,
    session_id: uuid.UUID,
    body: ShareCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ShareResponse:
    """Create or rotate the share for ``session_id``.

    Idempotent at the URL level (the resource at
    ``/sessions/{id}/share`` is replaced) but not at the token level —
    each call mints a fresh token, which is the point of "rotate":
    the previous URL stops working. The replace happens in one
    transaction under the session row lock, so two concurrent rotations
    serialize and the second deletes the first's row instead of both
    surviving. bcrypt runs before the lock is taken, so it never holds it.
    """
    password_hash = await get_password_hash(body.password) if body.password else None
    session = await _get_or_404(db, session_id, current_user.id, for_update=True)

    recipients: dict[str, int] = {}
    if session.team_task:
        if not body.recipient_emails or body.password is not None:
            raise ShareRecipientsError("Team tasks require specific accounts.")
        matches = await accounts_by_email(db, body.recipient_emails)
        for email, users in matches.items():
            if len(users) != 1 or users[0].id == current_user.id:
                raise ShareRecipientsError("Each address must name one other active account.")
            recipients[email] = users[0].id
    elif body.recipient_emails:
        raise ShareRecipientsError("This session does not use account sharing.")

    share = SessionShare(
        session_id=session.id,
        token=secrets.token_urlsafe(32),
        password_hash=password_hash,
    )
    copies: dict[str, str] = {}
    current_link = select(SessionShare.id).where(SessionShare.session_id == session_id)
    previous_id = None
    if session.share_snapshot_required:
        boundary = await sharing.confirm_snapshot(db, session, body.expected_message_id)
        share.snapshot_message_id = boundary
        share.snapshot_title = session.title
        share.snapshot_status = session.status
        keys = await sharing.snapshot_file_keys(db, session_id, boundary)
        if keys:
            # Never hold the enqueue lock or a pooled connection across S3.
            previous_id = await db.scalar(current_link)
            await release_connection(db)
            db.expire(session)
            copies = await sharing.copy_snapshot_files(keys)
        share.snapshot_files = copies

    try:
        if copies:
            session = await _get_or_404(db, session_id, current_user.id, for_update=True)
            await sharing.confirm_snapshot(db, session, body.expected_message_id)
            # A later revoke or rotation wins over this in-flight copy.
            if await db.scalar(current_link) != previous_id:
                raise ShareSnapshotChangedError("The share changed while saving the snapshot.")
        previous_files = await sharing.remove_share(db, session_id)
        db.add(share)
        if recipients:
            await db.flush()
            db.add_all(
                SessionShareRecipient(share_id=share.id, user_id=uid) for uid in recipients.values()
            )
        await db.commit()
    except BaseException:
        await db.rollback()
        await sharing.discard_snapshot_files(copies)
        raise
    await sharing.discard_snapshot_files(previous_files)
    return ShareResponse.model_validate(share).model_copy(
        update={"recipient_emails": sorted(recipients)}
    )


async def _owner_share(db: AsyncSession, session: Session) -> tuple[ShareResponse | None, bool]:
    """The current owner-visible link and whether a live link was revoked."""
    stmt = select(SessionShare).where(SessionShare.session_id == session.id)
    share = (await db.execute(stmt)).scalar_one_or_none()
    if share is None:
        return None, False
    if session.share_snapshot_required and not share.is_snapshot:
        return None, True
    response = ShareResponse.model_validate(share)
    if session.team_task:
        emails = await db.scalars(
            select(User.email)
            .join(SessionShareRecipient, User.id == SessionShareRecipient.user_id)
            .where(SessionShareRecipient.share_id == share.id)
        )
        response.recipient_emails = sorted({normalize_email(email) for email in emails if email})
    return response, False


@router.get("/sessions/{session_id}/share/settings")
async def get_share_settings(
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ShareSettings:
    """The owner confirms this message boundary; it never selects the policy."""
    session = await _get_or_404(db, session_id, current_user.id)
    share, revoked = await _owner_share(db, session)
    required = session.share_snapshot_required
    latest = await sharing.latest_message_id(db, session_id) if required else None
    return ShareSettings(
        team_task=session.team_task,
        in_project=session.project_id is not None,
        share=share,
        snapshot_required=required,
        latest_message_id=str(latest) if latest is not None else None,
        status=session.status,
        previous_link_revoked=revoked,
    )


@router.get("/sessions/{session_id}/share")
async def get_session_share(
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> ShareResponse | None:
    """Return the session's current share, or ``null`` if there isn't one —
    a session never shared is a normal state for its owner, not an error."""
    session = await _get_or_404(db, session_id, current_user.id)
    share, _ = await _owner_share(db, session)
    return share


@router.delete(
    "/sessions/{session_id}/share",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit("30/minute")
async def delete_share(
    request: Request,
    session_id: uuid.UUID,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Delete the session's share. No-op if none exists, so retries
    from a flaky client are safe."""
    await _get_or_404(db, session_id, current_user.id, for_update=True)
    copies = await sharing.remove_share(db, session_id)
    await db.commit()
    await sharing.discard_snapshot_files(copies)


#
# Authorization is a single ``session_files`` lookup —
# ``(session_id, file_key)`` is the FK invariant set up at write time
# (user uploads in ``services/session/enqueue.py``, edited copies in
# ``services/session/edited_files.py``, tool outputs in the worker before
# its SSE emit). Upload (``/sessions/upload-url``)
# lives at the top of this module.


@router.post(
    "/sessions/{session_id}/edited-files",
    response_model=EditedFileResponse,
    status_code=status.HTTP_201_CREATED,
)
@limiter.limit("60/minute")
async def create_edited_file(
    request: Request,
    session_id: uuid.UUID,
    body: EditedFileCreate,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> EditedFileResponse:
    """Keep a copy of a deliverable the user edited in the browser.

    The copy is a new file of the session, listed under the deliverable it
    was made from; the deliverable itself is never changed. The owner's
    alone: a project member reads the session but does not write to it.
    """
    copy = await edited_files.save(db, user_id=current_user.id, session_id=session_id, body=body)
    response = EditedFileResponse.model_validate(copy)
    await db.commit()
    return response


@router.post("/sessions/{session_id}/edited-files/upload-url")
@limiter.limit("60/minute")
async def create_edited_file_upload_url(
    request: Request,
    session_id: uuid.UUID,
    body: EditedFileUploadUrlRequest,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
) -> UploadUrlResponse:
    """Mint a presigned PUT that replaces an edited copy's bytes — the
    browser saving it again. ``POST /edited-files`` with the same copy then
    records its new size. No quota check: the copy is already counted, and
    the per-file cap still applies."""
    return await edited_files.overwrite_url(
        db, user_id=current_user.id, session_id=session_id, body=body
    )


@router.get(
    "/sessions/{session_id}/files/download-url",
    response_model=DownloadUrlResponse,
)
@limiter.limit("60/minute")
async def get_download_url(
    request: Request,
    session_id: uuid.UUID,
    file_key: Annotated[str, Query(description="File key returned from the upload step")],
    filename: Annotated[str, Query(description="Filename for Content-Disposition")],
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Mint a presigned GET URL for a file referenced by ``session_id``.

    URL is intentionally **not** ``/files/{file_key}``: the response is
    a download-URL string, not the file's bytes. Putting ``file_key``
    in the path would advertise "GET this URI returns the file" which
    is a lie — what we actually return is a presigned URL the caller
    must follow. ``download-url`` is the resource being minted;
    ``file_key`` and ``filename`` are parameters to that minting.

    Two-step authorization: ``_readable_or_404`` verifies the caller may
    read the session, then a ``session_files`` lookup verifies the
    ``file_key`` actually belongs to it. Refuses with 403 on the
    second check so a probe can't use someone else's file_key against
    their own session.
    """
    session = await _readable_or_404(db, session_id, current_user.id)
    await assert_file_belongs_to_session(
        db,
        session_id=session.id,
        file_key=file_key,
    )
    url, expires_in = file_storage.generate_download_url(
        file_storage.SESSION_FILE_POLICY,
        file_key,
        filename,
    )
    return DownloadUrlResponse(
        download_url=url,
        file_key=file_key,
        expires_in=expires_in,
    )


@router.get(
    "/sessions/{session_id}/files/preview-url",
    response_model=PreviewUrlResponse,
)
@limiter.limit("60/minute")
async def get_preview_url(
    request: Request,
    session_id: uuid.UUID,
    file_key: Annotated[str, Query(description="File key of the HTML file to preview")],
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Mint a presigned GET URL that renders one of the session's HTML files inline.

    Parallel to :func:`get_download_url`, but the minted URL carries
    ``inline`` disposition so it loads as a page inside an ``<iframe
    src>`` instead of triggering a save-as — the frontend uses it to
    preview HTML on the storage origin, where its relative links can't
    navigate back into the app (the iframe-nesting fix). No ``filename``
    param: there's no save-as name for an inline render.

    ``preview-url`` is the resource being minted; ``file_key`` is a
    parameter to it (same path-vs-bytes reasoning as ``download-url``).
    Same two-step authorization as the download variant, and like it any
    file of the session — an upload as much as a deliverable, since the
    agent can be asked to deliver any HTML verbatim. What keeps a page from
    acting as the app is the origin it renders on (``s3_public_endpoint``),
    not who wrote it.
    """
    session = await _readable_or_404(db, session_id, current_user.id)
    await assert_file_belongs_to_session(
        db,
        session_id=session.id,
        file_key=file_key,
    )
    try:
        url, expires_in = file_storage.generate_inline_url(
            file_storage.SESSION_FILE_POLICY,
            file_key,
        )
    except InlinePreviewNotAllowedError as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
            detail=str(exc),
        )
    return PreviewUrlResponse(
        preview_url=url,
        file_key=file_key,
        expires_in=expires_in,
    )


#
# One vote per user per message, enforced by ``UNIQUE(message_id,
# user_id)``. PUT does upsert (rating + comment in one call); DELETE
# clears the row. ``GET /sessions/{id}`` already round-trips the
# current user's feedback via the LEFT JOIN in ``_load_messages``,
# so there's no separate read endpoint.


async def _resolve_assistant_message(
    db: AsyncSession,
    session_id: uuid.UUID,
    message_id: int,
    user_id: int,
) -> Message:
    """Verify session ownership + the message belongs to it AND is
    an assistant message. Two 404s and one 400 — the same shape we
    use elsewhere so we don't leak existence of unrelated rows."""
    await _get_or_404(db, session_id, user_id)
    stmt = select(Message).where(Message.id == message_id, Message.session_id == session_id)
    message = (await db.execute(stmt)).scalar_one_or_none()
    if message is None:
        raise MessageNotFoundError("Message not found.")
    if message.role != MessageRole.ASSISTANT:
        raise NotAssistantMessageError("Feedback is only supported on assistant messages.")
    return message


@router.put(
    "/sessions/{session_id}/messages/{message_id}/feedback",
    response_model=FeedbackResponse,
)
@limiter.limit("30/minute")
async def upsert_feedback(
    request: Request,
    session_id: uuid.UUID,
    message_id: int,
    body: FeedbackUpsert,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Upsert the caller's feedback on an assistant message.

    PUT semantics — idempotent. Look up an existing row by
    ``(message_id, user_id)``: present → mutate fields, absent →
    insert a new row. ``UNIQUE(message_id, user_id)`` is the backstop
    if a concurrent request from the same user races us through the
    SELECT-then-INSERT window — the second one IntegrityErrors,
    which only happens if the frontend's submit-disable state has
    been bypassed (impossible from our own UI).
    """
    await _resolve_assistant_message(
        db,
        session_id,
        message_id,
        current_user.id,
    )
    # Schema validator already stripped + rejected blank — ``body.comment``
    # is either ``None`` or a non-empty trimmed string here.

    stmt = select(MessageFeedback).where(
        MessageFeedback.message_id == message_id,
        MessageFeedback.user_id == current_user.id,
    )
    feedback = (await db.execute(stmt)).scalar_one_or_none()
    if feedback is None:
        feedback = MessageFeedback(
            message_id=message_id,
            user_id=current_user.id,
            rating=body.rating,
            comment=body.comment,
        )
        db.add(feedback)
    else:
        feedback.rating = body.rating
        feedback.comment = body.comment
        # ``MessageFeedback.updated_at`` has ``onupdate=func.now()``;
        # SQLAlchemy fires it on real UPDATE flushes (which this is),
        # so no explicit bump needed here.
    await db.commit()
    await db.refresh(feedback)
    return FeedbackResponse.model_validate(feedback)


@router.delete(
    "/sessions/{session_id}/messages/{message_id}/feedback",
    status_code=status.HTTP_204_NO_CONTENT,
)
@limiter.limit("30/minute")
async def delete_feedback(
    request: Request,
    session_id: uuid.UUID,
    message_id: int,
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(authenticate_and_get_user),
):
    """Clear the caller's feedback. No-op if none exists."""
    await _resolve_assistant_message(
        db,
        session_id,
        message_id,
        current_user.id,
    )
    await db.execute(
        delete(MessageFeedback).where(
            MessageFeedback.message_id == message_id,
            MessageFeedback.user_id == current_user.id,
        )
    )
    await db.commit()
