"""Wire shapes for the meeting workspace.

Two resources:

- **Meetings** (id ``meeting-<id>``) are hosted by the Meeting service and
  read and edited there as the user — :class:`MeetingDetail`.
- **Recordings** (a UUID) are made here, live or by upload, and archived to
  Meeting, after which they are a meeting like any other —
  :class:`RecordingDetail` names the meeting they became.
"""

from datetime import datetime
from typing import Annotated, Literal

from pydantic import AfterValidator, BaseModel, Field, StringConstraints

from app.models.meeting_recording import (
    CaptionTarget,
    RecordingError,
    RecordingKind,
    RecordingStatus,
)
from app.schemas.meeting_library import TemplateDraft

# A meeting Meeting hosts is ``meeting-<Meeting's id>`` here.
HOSTED_PREFIX = "meeting-"

# Whether Meeting has finished recognizing a meeting.
MeetingStatus = Literal["processing", "complete", "failed"]


def to_hosted_id(remote_id: str) -> str:
    """This deployment's id for the meeting Meeting knows as ``remote_id``."""
    return HOSTED_PREFIX + remote_id


def to_remote_id(meeting_id: str) -> str:
    """Meeting's own id for ``meeting_id``."""
    return meeting_id.removeprefix(HOSTED_PREFIX)


MeetingView = Literal["meetings", "favorites", "recycleBin"]
# The three languages minutes are kept in: Traditional, Simplified, English.
MinutesLanguage = Literal["tc", "sc", "en"]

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
        list[Annotated[str, StringConstraints(pattern=f"^{HOSTED_PREFIX}.+", max_length=520)]],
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


class MinutesUpdate(_Revisioned):
    content: Annotated[_Text, StringConstraints(max_length=200_000)]


class TranscriptLineUpdate(_Revisioned):
    content: Annotated[_Text, StringConstraints(max_length=100_000)]
    speaker_name: Annotated[_Text, StringConstraints(max_length=200)]


class GenerationRequest(BaseModel):
    """The language a generation — topics, a live summary — is written in."""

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


class GeneratedText(BaseModel):
    content: str


class MinutesDraftRequest(BaseModel):
    """Draft minutes, optionally to a template (which the model follows)."""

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


class LineTranslation(BaseModel):
    # ``None`` while Meeting has not translated it; the line is kept.
    translation: str | None


class RecordingFinish(BaseModel):
    # The number of audio windows the client sent. Must match what arrived,
    # or audio would be missing from what is archived.
    units: int = Field(ge=0)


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
