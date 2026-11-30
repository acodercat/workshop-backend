"""A hosted meeting's transcript as the model features read it."""

from app.errors import MeetingNoTranscriptError
from app.integrations.meeting.records import MeetingRecord


def require_transcript(record: MeetingRecord) -> None:
    if not record.transcript:
        raise MeetingNoTranscriptError("The meeting has no transcript yet.")


def numbered_transcript(record: MeetingRecord) -> str:
    """One line per transcript line, numbered from 1 for the model to cite
    as ``[Ln]``: ``[L1] speaker text``."""
    return "\n".join(
        f"[L{number}] {line.speaker} {line.text}"
        for number, line in enumerate(record.transcript, start=1)
    )
