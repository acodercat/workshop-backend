"""Wire shapes for the meeting workspace.

Two resources:

- **Meetings** (id ``meeting-<id>``) are hosted by the Meeting service and
  read and edited there as the user — :class:`MeetingDetail`.
- **Recordings** (a UUID) are made here, live or by upload, and archived to
  Meeting, after which they are a meeting like any other —
  :class:`RecordingDetail` names the meeting they became.
"""

import uuid
from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from app.models.meeting_recording import (
    CaptionTarget,
    RecordingError,
    RecordingKind,
    RecordingStatus,
)
from app.schemas.meeting_library import (
    MinutesLanguage as MinutesLanguage,
    MinutesLogo,
    TemplateDraft,
)

# A meeting Meeting hosts is ``meeting-<Meeting's id>`` here.
HOSTED_PREFIX = "meeting-"

# Whether Meeting has finished recognizing a meeting.
MeetingStatus = Literal["processing", "complete", "failed"]


def to_hosted_id(remote_id: str) -> str:
    """This deployment's id for the meeting Meeting knows as ``remote_id``."""
    return HOSTED_PREFIX + remote_id


def is_hosted_id(meeting_id: str) -> bool:
    """Whether ``meeting_id`` is this deployment's id for a meeting."""
    return meeting_id.startswith(HOSTED_PREFIX) and meeting_id != HOSTED_PREFIX


def to_remote_id(meeting_id: str) -> str:
    """Meeting's own id for ``meeting_id``."""
    return meeting_id.removeprefix(HOSTED_PREFIX)


# A meeting's id in a request body.
HostedMeetingId = Annotated[str, StringConstraints(pattern=f"^{HOSTED_PREFIX}.+", max_length=520)]


MeetingView = Literal["meetings", "favorites", "recycleBin"]

_Text = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class MinutesVariants(BaseModel):
    tc: str
    sc: str
    en: str


class MeetingSummary(BaseModel):
    id: str
    title: str
    # ``None`` when Meeting gave no time it could be read from.
    time: datetime | None
    summary: str
    # The summary in each language, where Meeting provides it.
    summaries: MinutesVariants
    status: MeetingStatus
    favorite: bool
    trashed: bool
    # Whether the user's library holds the meeting, written out to a file
    # (``library_file.origin_meeting_id``) — the one fact here not read
    # from Meeting.
    saved_to_library: bool


class MeetingConversation(BaseModel):
    """The conversation a meeting's Q&A tab continues; none before the
    first question."""

    session_id: uuid.UUID | None


class MeetingPage(BaseModel):
    items: list[MeetingSummary]
    total: int
    page: int


class TranscriptLine(BaseModel):
    speaker: str
    text: str
    translation: str
    start_ms: int


class HostedRecord(BaseModel):
    overviews: MinutesVariants
    # Opaque fingerprint of the record as read. Every edit sends back the
    # one it was made against; a mismatch means someone else changed it.
    revision: str
    # False until Meeting has a recognition to write transcript edits and
    # minutes to.
    editable: bool


class MeetingDetail(MeetingSummary):
    transcript: list[TranscriptLine]
    remote: HostedRecord
    # Optional header logo bound to this meeting's minutes (stored locally).
    minutes_logo: MinutesLogo | None = None


class FlagUpdate(BaseModel):
    enabled: bool


def _distinct(ids: list[str]) -> list[str]:
    if len(set(ids)) != len(ids):
        raise ValueError("the same meeting is listed twice")
    return ids


class RecycleBinDeletion(BaseModel):
    """Permanently delete meetings from the recycle bin. ``page`` is the
    recycle-bin page the ids were chosen from; every id must still be on it,
    in the bin, or nothing is deleted."""

    ids: Annotated[
        list[HostedMeetingId],
        Field(min_length=1, max_length=20),
        AfterValidator(_distinct),
    ]
    page: int = Field(ge=1)


class RecycleBinDeletionResult(BaseModel):
    deleted: int


class AudioLink(BaseModel):
    # Empty when Meeting has no recording for the meeting.
    url: str


class _Revisioned(BaseModel):
    revision: Annotated[str, StringConstraints(min_length=1, max_length=64)]


class MeetingRename(_Revisioned):
    title: Annotated[_Text, StringConstraints(max_length=80)]


class _MinutesRevision(_Revisioned):
    # Meeting's revision covers the remote text, not the locally bound logo.
    # A client predating logos can write only when there is still no logo.
    expected_logo: MinutesLogo | None = None


class MinutesUpdate(_MinutesRevision):
    content: Annotated[_Text, StringConstraints(max_length=200_000)]
    # A localized draft or translation: only that language's minutes are
    # replaced. Without it, the minutes themselves — the Traditional ones,
    # their translations cleared (``hosted.save_minutes``).
    language: Literal["sc", "en"] | None = None
    # Tri-state via ``model_fields_set``: omitted preserves the meeting's
    # current header logo; a logo binds it; explicit ``None`` clears it.
    logo: MinutesLogo | None = None


class MinutesRestore(_MinutesRevision):
    """Put back the minutes the user's last save replaced."""


class MinutesBackup(BaseModel):
    """Minutes a save replaced, there to restore."""

    replaced_at: datetime


class TranscriptLineUpdate(_Revisioned):
    content: Annotated[_Text, StringConstraints(max_length=100_000)]
    speaker_name: Annotated[_Text, StringConstraints(max_length=200)]
    # The speaker is renamed on every line of theirs, not only this one.
    rename_speaker: bool = False


class CorrectedPart(BaseModel):
    """A run of a corrected line; ``original`` is what was heard, where a
    term's variant was replaced."""

    text: str
    original: str | None = None


class TermCorrection(BaseModel):
    """A transcript line the user's terms would correct."""

    index: int
    speaker: str
    parts: list[CorrectedPart]


class TermCorrections(BaseModel):
    """What the user's terms would correct in a meeting's transcript, as of
    ``revision``."""

    revision: str
    lines: list[TermCorrection]


class TermCorrectionApply(_Revisioned):
    """The transcript lines, by index, to correct by the user's terms."""

    lines: Annotated[list[Annotated[int, Field(ge=0)]], Field(min_length=1, max_length=10_000)]


class GenerationRequest(BaseModel):
    """The language a live summary is written in."""

    language: MinutesLanguage


class MinutesRequest(BaseModel):
    """Which of a meeting's stored minutes to answer with, when it has them
    in several languages. Minutes not yet written are written in Meeting's
    own, Traditional Chinese, whatever this says."""

    language: MinutesLanguage


class Minutes(BaseModel):
    language: MinutesLanguage
    content: str
    revision: str
    # The same minutes in the other Chinese script, where it can be derived.
    variants: dict[MinutesLanguage, str]


class TranslationRequest(BaseModel):
    language: MinutesLanguage
    source_language: MinutesLanguage | None = None
    # Not needed when the record already holds minutes in ``language``.
    content: Annotated[str, StringConstraints(max_length=200_000)] = ""


class MinutesDraft(BaseModel):
    content: str
    language: MinutesLanguage


class MinutesDraftRequest(BaseModel):
    """The template as previewed, or no template."""

    template: TemplateDraft | None = None


_Title = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=240)]
_Notes = Annotated[str, StringConstraints(strip_whitespace=True, max_length=50_000)]


class RecordingSummary(BaseModel):
    """A recording as the list of those still on their way to becoming a
    meeting — recording, archiving, or failed and not yet dismissed — shows
    it."""

    id: str
    kind: RecordingKind
    status: RecordingStatus
    title: str
    time: datetime
    error: RecordingError | None
    # Whether retrying can help: a lost session can, no speech cannot.
    retryable: bool


class LiveSummary(BaseModel):
    """One version of a live recording's running summary, as Markdown."""

    version: int
    language: MinutesLanguage
    content: str
    created_at: datetime


class RecordingDetail(RecordingSummary):
    """One recording, read whole."""

    notes: str
    # Live: audio windows accepted so far; the next must be numbered this.
    units: int
    target: CaptionTarget | None
    # Live: the caption lines and their translations.
    transcript: list[TranscriptLine]
    # Live: the latest version of its running summary, if one was written.
    live_summary: LiveSummary | None
    # The meeting it became (``meeting-<id>``), once archived — when Meeting
    # said which. It does not on uploads, so an archived recording may have
    # none: the meeting is then in the list.
    archived_meeting_id: str | None


class RecordingList(BaseModel):
    items: list[RecordingSummary]


class LiveStart(BaseModel):
    title: _Title
    notes: _Notes = ""
    meeting_time: datetime | None = None
    target: CaptionTarget


class LiveStream(BaseModel):
    """Meeting's live interpretation stream, which the browser connects to
    directly for captions."""

    meeting_id: str
    websocket_url: str


class LiveSession(BaseModel):
    id: str
    stream: LiveStream


class CaptionLine(BaseModel):
    start_ms: int = Field(ge=0)
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=10_000)]


TopicStatus = Literal["decided", "open"]
# A view or proposal, an objection, what was agreed, a task taken on, a
# question left unanswered.
PointKind = Literal["point", "disagreement", "decision", "action", "question"]


class TopicPoint(BaseModel):
    """A point made on a topic, and the transcript lines it rests on —
    positions from 0, the first being its speaker's own words."""

    kind: PointKind
    text: str
    lines: list[int]
    # Actions only: who takes it on and by when, as the meeting said.
    owner: str | None = None
    due: str | None = None


class Topic(BaseModel):
    """One matter a meeting discussed: decided there, or left open."""

    title: str
    status: TopicStatus
    summary: str
    points: list[TopicPoint]


class TopicList(BaseModel):
    """A meeting's topics in the order discussed, and when and in which
    language they were written."""

    language: MinutesLanguage
    created_at: datetime
    items: list[Topic]


# The most meetings one matter holds.
MATTER_LIMIT = 20


def _hosted_id(meeting_id: str) -> str:
    if not is_hosted_id(meeting_id):
        raise ValueError("not a meeting id")
    return meeting_id


def _distinct_refs(meetings: list["MeetingRef"]) -> list["MeetingRef"]:
    _distinct([meeting.id for meeting in meetings])
    return meetings


class MeetingLabel(BaseModel):
    """What a matter shows for a meeting: its title, and when it was."""

    title: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    time: datetime | None = None


class MeetingRef(MeetingLabel):
    """A meeting as a matter lists it: enough to show and open it."""

    id: Annotated[str, StringConstraints(max_length=520), AfterValidator(_hosted_id)]


class Matter(BaseModel):
    """Meetings the user linked as being about the same matter, earliest
    first."""

    id: int
    title: str
    meetings: list[MeetingRef]


class MatterList(BaseModel):
    """The matters a meeting is in."""

    items: list[Matter]


class TopicMatch(BaseModel):
    """One of a meeting's topics, found in another meeting: ``note`` is the
    line of that meeting's minutes saying so."""

    topic: str
    note: str


class MatterSuggestion(BaseModel):
    """A meeting that looks to be about some of a meeting's topics."""

    meeting: MeetingRef
    matches: Annotated[list[TopicMatch], Field(min_length=1)]


class MatterSuggestions(BaseModel):
    """Meetings to link to a meeting, from one page of the user's recent
    meetings: ``scanned`` is how many were looked at, and ``next_page`` the
    page to read next — ``null`` once the recent ones are all read."""

    items: list[MatterSuggestion]
    scanned: int
    next_page: int | None


class MatterLink(BaseModel):
    """Link ``meetings`` to the meeting the path names, as the matter
    ``title`` — joining the user's matter of that name when there is one.
    ``meeting`` is how that meeting is shown, as its page has it."""

    title: Annotated[_Text, StringConstraints(max_length=200)]
    meeting: MeetingLabel
    meetings: Annotated[
        list[MeetingRef],
        Field(min_length=1, max_length=MATTER_LIMIT - 1),
        AfterValidator(_distinct_refs),
    ]


class StoredLine(BaseModel):
    """A caption line as stored: its text as the user's terms spell it,
    and its translation."""

    text: str
    # ``None`` while Meeting has not translated it; the line is kept.
    translation: str | None


class RecordingFinish(BaseModel):
    # The number of audio windows the client sent. Must match what arrived,
    # or audio would be missing from what is archived.
    units: int = Field(ge=0)


class RecordingUpdate(BaseModel):
    # What the lines from now on are translated into; those already
    # translated keep theirs.
    target: CaptionTarget


class MediaUploadUrlRequest(BaseModel):
    filename: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    size_bytes: int = Field(gt=0)


class MediaRegistration(BaseModel):
    file_key: Annotated[str, StringConstraints(min_length=1, max_length=512)]
    filename: Annotated[str, StringConstraints(min_length=1, max_length=255)]
    title: _Title
    notes: _Notes = ""
    meeting_time: datetime | None = None
    # Read by the browser from the media itself; Meeting files a recording
    # with its length.
    duration_seconds: int = Field(gt=0, le=24 * 3600)


class RecordingCreated(BaseModel):
    id: str
