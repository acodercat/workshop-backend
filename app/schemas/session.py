from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from pydantic import BaseModel, Field, StringConstraints, field_validator, model_validator

from app.common.filenames import validate_input_filename
from app.common.timezones import is_known_timezone
from app.integrations.im.protocol import Platform
from app.integrations.mail.protocol import MailProvider
from app.models.session import (
    DEFAULT_THINKING_EFFORT,
    AgentType,
    SessionStatus,
    ThinkingEffort,
    Tier,
)
from app.schemas.mail import EmailDraftOutcomeResponse, MailMessageId
from app.schemas.message_feedback import FeedbackResponse
from config import settings

# The cost is per configured Connector per turn — its tools enter the
# model's catalog on every step.
CONNECTORS_MAX = 20
# With the cap on *enabled* skills gone — turning one on lists it in the
# composer rather than loading it — an explicit pick is the only bound a
# user can push on how much skill metadata a turn puts in the model's
# context. The rest of it is the agent-only SYSTEM set, which only an
# operator adds to. Scheduled tasks pick from the same pool and pay the
# same per-turn cost, so ``app.schemas.schedule`` shares this bound.
SKILLS_MAX = 20
# How many messages may wait in one session's queue. A queue is what a user
# typed ahead of one running turn, so the bound only has to stop a runaway
# client; each waiting message still costs nothing until it goes out.
QUEUED_MESSAGES_MAX = 20
# How many of the user's meetings a message may point the agent at. Each is
# a full read the agent is asked to make before it answers.
MEETING_REFERENCES_MAX = 5
# How many of the user's emails a message may point the agent at: a page of
# the mail page's list. Each is a read the agent is asked to make.
MAIL_MESSAGE_REFERENCES_MAX = 10

# A meeting as the meeting workspace names it (``meeting-<id>``). Held to a
# plain charset: the id is written into what the model is told.
_MeetingId = Annotated[str, StringConstraints(pattern=r"^meeting-[A-Za-z0-9_-]{1,128}$")]


class MeetingReference(BaseModel):
    """A meeting of the user's a message points the agent at. The agent is
    told only the id; the title is kept on the message for the
    conversation to show."""

    id: _MeetingId
    title: Annotated[str, StringConstraints(strip_whitespace=True, max_length=240)]


class TeamSkillPick(BaseModel):
    """An explicit selection, checked against the catalogue on every send."""

    id: int = Field(gt=0)
    team_id: UUID
    name: str = Field(min_length=1, max_length=64)
    version: str = Field(min_length=64, max_length=64)


SkillPick = str | TeamSkillPick


class SkillReference(BaseModel):
    """A skill the user picked for a message, kept on the message for the
    conversation to show in place of the ``/name`` its text carries.
    Written by the backend from the skill's row, never taken from the
    client."""

    name: str
    display_name: str
    team_skill: TeamSkillPick | None = None


class ExpertReference(BaseModel):
    """The expert a message brought in, kept on the message for the
    conversation to show. Written by the backend from the expert's row,
    never taken from the client."""

    id: int
    display_name: str


class MailMessageReference(BaseModel):
    """An email in one of the user's mailboxes that a message points the
    agent at. The agent is told the mailbox's provider and the message id;
    the subject is kept on the message for the conversation to show."""

    account_id: int
    message_id: MailMessageId
    subject: Annotated[str, StringConstraints(strip_whitespace=True, max_length=300)]


class SessionCreate(BaseModel):
    title: str | None = None
    # Capability tier; the backend resolves it to a model_id (the model name
    # is never sent over the wire). The composer offers no choice, so it is
    # left out and the session runs at FAST.
    tier: Tier = Tier.FAST
    # FULL = sandbox agent (default, back-compat); LITE = Q&A + web search.
    agent_type: AgentType = AgentType.FULL
    # How hard the agent thinks (``null`` = not at all); see
    # ``session.thinking_effort``. The web client always sends it.
    thinking_effort: ThinkingEffort | None = DEFAULT_THINKING_EFFORT
    # What the session starts configured with; the ``?connector=`` deep
    # link is the one caller that arrives with any.
    connectors: list[int] = Field(default_factory=list, max_length=CONNECTORS_MAX)
    # The mailboxes the session starts with on — the new-session page's
    # switches. One per provider at most.
    mail_accounts: list[int] = Field(default_factory=list, max_length=len(MailProvider))
    # Start the session in this project. Membership is checked in the
    # endpoint.
    project_id: UUID | None = None
    # Start the session in this workspace folder; when omitted or null, it
    # belongs to the user's default workspace.
    workspace_id: UUID | None = None
    # The to-do in that project the session is started from — a task of
    # the project's plan. Checked to be in the project in the endpoint.
    work_item_id: UUID | None = None
    # Start the session under this expert, for its whole life (see
    # ``app/models/expert.py``). Checked to be ready in the endpoint.
    expert_id: int | None = None
    # Started on the mail page: it lists among that page's conversations.
    mail_conversation: bool = False

    @model_validator(mode="after")
    def _sandbox_sessions_are_full(self) -> "SessionCreate":
        # Only the sandbox harness reads a project's files and an expert's
        # instructions and skills; under LITE either would silently be a
        # plain chat. The composer never offers LITE with them, so this is
        # a client bug rather than a choice to honour.
        if self.agent_type is AgentType.LITE and (
            self.project_id is not None or self.expert_id is not None
        ):
            raise ValueError("A session in a project or under an expert runs as FULL")
        return self

    @model_validator(mode="after")
    def _work_items_are_in_a_project(self) -> "SessionCreate":
        if self.work_item_id is not None and self.project_id is None:
            raise ValueError("A to-do belongs to a project")
        return self


class SessionUpdate(BaseModel):
    """Body of ``PATCH /sessions/{id}``.

    ``title``: ``None`` leaves it alone. ``project_id`` is read through
    ``model_fields_set``, because ``null`` means something there: sent as
    ``null`` it moves the session out of its project, sent as an id it moves
    the session into that project, and left out it changes nothing.
    ``pinned``: ``True`` pins the session, ``False`` unpins it, ``None``
    leaves it alone. ``thinking_effort``: how hard the agent thinks from the
    next turn on; read through ``model_fields_set`` too, as ``null`` is
    thinking off.
    """

    title: str | None = None
    project_id: UUID | None = None
    workspace_id: UUID | None = None
    pinned: bool | None = None
    thinking_effort: ThinkingEffort | None = None


class SessionResponse(BaseModel):
    """Session metadata only — used by the list endpoint."""

    id: UUID
    user_id: int
    title: str | None
    status: SessionStatus
    tier: Tier
    agent_type: AgentType
    team_task: bool = False
    project_id: UUID | None
    workspace_id: UUID | None = None
    # The expert the session runs under; never changes.
    expert_id: int | None
    created_at: datetime
    updated_at: datetime
    # When the owner pinned the session; ``None`` = not pinned.
    pinned_at: datetime | None
    # The chat platform the session was opened from; ``None`` = the page.
    im_platform: Platform | None
    # Started on the mail page, and opened there.
    mail_conversation: bool
    # The session's latest thinking choice (``null`` = off).
    thinking_effort: ThinkingEffort | None
    # The to-do in its project the session was started from, if any.
    work_item_id: UUID | None = None
    # The owner's display name: a project's sessions are its members'.
    owner_name: str | None = None

    model_config = {"from_attributes": True}


class FileRef(BaseModel):
    """Reference to a file in storage.

    Frontend uploads bytes directly to storage (via a presigned URL) and
    posts only the resulting ``file_key`` here. Persisted inline on the
    user's text block under ``files[]``; also forwarded to the worker,
    which pulls bytes from storage into the sandbox before the agent runs.
    """

    file_key: str = Field(..., min_length=1, max_length=512)
    # Explicit team selections are checked by row and storage key on every send.
    team_file_id: int | None = Field(default=None, gt=0)
    filename: str = Field(..., min_length=1, max_length=255)
    # The width of every column a file's type is kept in.
    mime_type: str | None = Field(default=None, max_length=255)
    size_bytes: int | None = Field(default=None, ge=0, le=settings.max_file_bytes)

    @field_validator("filename")
    @classmethod
    def _filename_is_safe_basename(cls, value: str) -> str:
        return validate_input_filename(value)


class EditedFileCreate(BaseModel):
    """A copy of a deliverable the user edited in the browser.

    ``upload`` is the copy, just PUT through ``/sessions/upload-url``;
    ``source_file_key`` is the session file they opened, the deliverable
    itself or an earlier copy of it. Sent again for a copy whose bytes were
    replaced (``edited-files/upload-url``), it records the new size."""

    source_file_key: str = Field(..., min_length=1, max_length=512)
    upload: FileRef


class EditedFileUploadUrlRequest(BaseModel):
    """Replace the bytes of the edited copy ``file_key`` with ``size_bytes``
    new ones. The per-file cap is checked where the URL is minted."""

    file_key: str = Field(..., min_length=1, max_length=512)
    size_bytes: int = Field(..., ge=0)


class EditedFileResponse(BaseModel):
    """An edited copy in its session, under the deliverable it was made
    from (``edited_from``, always the original)."""

    file_key: str
    filename: str
    mime_type: str | None
    size_bytes: int | None
    edited_from: str
    created_at: datetime

    model_config = {"from_attributes": True}


class AnsweredQuestion(BaseModel):
    """One question of an ``ask_user`` card with the user's answer to it.

    Persisted inline on the user's text block under ``answers[]``, so the
    conversation draws the reply as questions and answers rather than as
    the text the model reads. An empty ``answer`` is a skipped question.
    """

    question: str = Field(..., min_length=1, max_length=2000)
    # The options picked, then any answer typed in their place: at most
    # every option of a question (``ask_user`` offers four) and one typed.
    answer: list[Annotated[str, Field(min_length=1, max_length=2000)]] = Field(
        default_factory=list, max_length=5
    )


def _answers_text(answers: list[AnsweredQuestion]) -> str:
    """The reply as the model reads it: each question, then the answer. The
    model has its own questions in context, so restating each one ties an
    answer to it without relying on order."""
    return "\n\n".join(
        f"{item.question}\n→ {', '.join(item.answer) or '(skipped)'}" for item in answers
    )


class MessageInput(BaseModel):
    """What a user message carries, whether it starts a turn now
    (:class:`MessageCreate`) or waits for one to end
    (:class:`QueuedMessageCreate`)."""

    # No ``min_length``: an attachments-only message (files but no typed
    # text) is legal — e.g. the user attaches a document, or a long paste
    # was diverted to a ``.txt`` attachment, and sends without typing. Each
    # subclass rejects the truly-empty case (no text, no files) itself.
    # ``.strip()`` on the way in so whitespace-only isn't "content".
    content: str = Field(default="", max_length=100000)
    files: list[FileRef] = Field(
        default_factory=list,
        max_length=settings.max_message_files,
    )
    # Per-turn composer picks; see ``SKILLS_MAX`` for why this is bounded.
    skills: list[SkillPick] = Field(default_factory=list, max_length=SKILLS_MAX)
    # The IANA zone the client is in, for a task the agent schedules on the
    # user's own clock. ``None`` = not reported, or not a zone this
    # deployment can compute with; the agent then has no ``create_schedule``
    # tool this turn.
    timezone: str | None = None
    # How hard the agent thinks on this turn; ``null`` = off. Left out, the
    # session's ``thinking_effort``. Read through ``model_fields_set``.
    thinking_effort: ThinkingEffort | None = None

    @field_validator("content")
    @classmethod
    def _strip_content(cls, value: str) -> str:
        return value.strip()

    @field_validator("timezone")
    @classmethod
    def _drop_unknown_timezone(cls, value: str | None) -> str | None:
        # Dropped, not refused: where a message was sent from is no reason
        # to turn the message away.
        return value if value is not None and is_known_timezone(value) else None

    @field_validator("files")
    @classmethod
    def _files_have_declared_sizes(cls, value: list[FileRef]) -> list[FileRef]:
        if any(file_ref.size_bytes is None for file_ref in value):
            raise ValueError("Each file must include size_bytes")
        return value

    def _require_content(self) -> None:
        """A message must carry something to act on: typed text or at least
        one attachment. Called from each subclass's own validator rather
        than run here, because :class:`MessageCreate` derives its text
        first and a base class's validators run before a subclass's."""
        if not self.content and not self.files:
            raise ValueError("A message must have text or at least one file")


class MessageCreate(MessageInput):
    # One-way LITE → FULL mode upgrade, committed atomically with this
    # send (the composer's mode pick is local until the user actually
    # sends). ``None`` = keep the session's current mode; FULL → LITE
    # is rejected. Unlike ``skills`` (a per-turn selection) this persists
    # on the session.
    agent_type: AgentType | None = None
    # A reply to an ``ask_user`` card, one entry per question (a card asks
    # at most four). The answers are the message: ``content`` is derived
    # from them for the model, so a reply carries no text of its own.
    answers: list[AnsweredQuestion] = Field(default_factory=list, max_length=4)
    # The user's meetings the message is about, picked in the composer. The
    # agent is told to read them (``meeting.briefing``), and they are kept
    # on the message for the conversation to show.
    meetings: list[MeetingReference] = Field(
        default_factory=list, max_length=MEETING_REFERENCES_MAX
    )

    # The user's emails the message is about, ticked on the mail page. Their
    # mailboxes are switched on for the session, the agent is told to read
    # them (``mail.briefing``), and they are kept on the message to show.
    mail_messages: list[MailMessageReference] = Field(
        default_factory=list, max_length=MAIL_MESSAGE_REFERENCES_MAX
    )
    # An expert brought into this one message, picked in the composer: the
    # agent answers it in the expert's role, with its skills. Only in a
    # session not already under an expert — a conversation has one role.
    expert_id: int | None = None

    @field_validator("mail_messages")
    @classmethod
    def _distinct_mail_messages(
        cls, value: list[MailMessageReference]
    ) -> list[MailMessageReference]:
        # Each email once, where it was first ticked.
        distinct: dict[tuple[int, str], MailMessageReference] = {}
        for message in value:
            distinct.setdefault((message.account_id, message.message_id), message)
        return list(distinct.values())

    @field_validator("meetings")
    @classmethod
    def _distinct_meetings(cls, value: list[MeetingReference]) -> list[MeetingReference]:
        # Each meeting once, where it was first picked.
        distinct: dict[str, MeetingReference] = {}
        for meeting in value:
            distinct.setdefault(meeting.id, meeting)
        return list(distinct.values())

    @model_validator(mode="after")
    def _answers_are_the_text(self) -> "MessageCreate":
        if self.answers:
            if self.content:
                raise ValueError("A reply to questions carries no text of its own")
            self.content = _answers_text(self.answers)
        return self

    @model_validator(mode="after")
    def _has_content(self) -> "MessageCreate":
        self._require_content()
        return self


class QueuedMessageCreate(MessageInput):
    """Body of ``POST /sessions/{id}/queued-messages``: a message sent
    while a turn runs or a queue is about to go out, to go out after
    them."""

    @model_validator(mode="after")
    def _has_content(self) -> "QueuedMessageCreate":
        self._require_content()
        return self


class QueuedMessageOrder(BaseModel):
    """Body of ``PUT /sessions/{id}/queued-messages/order``: the queue's
    message ids in the order they should go out."""

    ids: list[int] = Field(..., max_length=QUEUED_MESSAGES_MAX)


class QueuedMessageResponse(BaseModel):
    """One waiting message, as the conversation lists it."""

    id: int
    content: str
    files: list[FileRef]
    skills: list[SkillPick]
    # Set while the queue is held: the dispatcher declined to send it on,
    # and nothing goes out until the session's next turn starts.
    held_at: datetime | None
    # The owner asked for it to reach the running turn, which takes it before
    # the agent's next model call. For that turn alone: false again once it
    # ends without taking the message.
    steer: bool

    model_config = {"from_attributes": True}


class MessageQueuedResponse(BaseModel):
    status: str = "queued"


class CancelAcceptedResponse(BaseModel):
    """Body of ``POST /sessions/{id}/cancel``.

    ``already_stopped`` is the whole point of having a body here: the
    request is accepted either way, but the caller cannot tell from the
    status code whether a worker was actually signalled or the turn had
    already finished. It needs to know, because the two cases end
    differently — a signalled worker sends ``agent.stopped`` over the
    stream and that is what releases the UI's running state, while a turn
    that was already over sends nothing ever again. Without this flag a
    client that had lost the stream would sit on a stop button that
    answers 202 and then does nothing.
    """

    already_stopped: bool = False


class MessageResponse(BaseModel):
    """One message in the ``GET /sessions/{id}`` payload.

    ``feedback`` is the *current user's* feedback on this message
    (loaded by left-joining ``message_feedback`` filtered by the
    requesting ``user_id``). ``None`` means the user hasn't voted —
    not that no feedback exists in the table from anyone, since this
    is owner-only and there's only ever one voter per session anyway.
    Always ``None`` for user messages."""

    id: int
    role: str
    blocks: list[dict[str, Any]]
    created_at: datetime
    feedback: FeedbackResponse | None = None

    model_config = {"from_attributes": True}


class SessionDetailResponse(BaseModel):
    """Full session payload: metadata + status + structured message history."""

    id: UUID
    # The owner. A project's members read one another's sessions; only the
    # owner writes to one.
    user_id: int
    owner_name: str | None = None
    title: str | None
    status: SessionStatus
    tier: Tier
    agent_type: AgentType
    team_task: bool = False
    project_id: UUID | None
    workspace_id: UUID | None = None
    work_item_id: UUID | None = None
    # The expert the session runs under; never changes.
    expert_id: int | None
    # What the composer renders its switches from on open.
    connectors: list[int]
    mail_accounts: list[int]
    thinking_effort: ThinkingEffort | None
    created_at: datetime
    updated_at: datetime
    messages: list[MessageResponse]
    # Older messages exist above ``messages[0]``. Always False unless the
    # caller asked for a page: without ``turn_limit`` the payload is the
    # whole history and there is nothing above it.
    has_more_messages: bool = False
    # Messages sent while a turn was running, in the order they go out.
    queued_messages: list[QueuedMessageResponse] = Field(default_factory=list)
    # Copies of the session's deliverables the user edited, oldest first.
    # The owner's alone, like the queue.
    edited_files: list[EditedFileResponse] = Field(default_factory=list)
    # What the user did with the emails the agent drafted, by the call that
    # drafted each; a draft not here is still waiting for them.
    email_draft_outcomes: list[EmailDraftOutcomeResponse] = Field(default_factory=list)
    # Original sender addresses for emails read or searched in this session,
    # keyed by the provider's message id. Covers turns older than the loaded
    # page so reply draft cards display who the reply goes to.
    email_draft_reply_senders: dict[str, str] = Field(default_factory=dict)

    model_config = {"from_attributes": True}


class MessagePageResponse(BaseModel):
    """One page of older messages, for scrolling back through a session.

    Same row shape as the detail payload so the client folds both through
    one path; ``has_more_messages`` reports whether the scroll can go
    further still."""

    messages: list[MessageResponse]
    has_more_messages: bool


class TurnSummary(BaseModel):
    """A user message and its one-based position before any search filter."""

    id: int
    position: int
    title: str
    created_at: datetime


class TurnPageResponse(BaseModel):
    """Matching turns before the live tail, newest first."""

    total: int
    items: list[TurnSummary]


class TitleGenerateRequest(BaseModel):
    """Body for ``POST /sessions/titles`` — content of the user's
    first message."""

    content: str = Field(..., min_length=1, max_length=200000)


class TitleGenerateResponse(BaseModel):
    """Response for ``POST /sessions/titles`` — LLM-generated
    conversation title."""

    title: str
