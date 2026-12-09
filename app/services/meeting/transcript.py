"""A hosted meeting's transcript as the model features read it."""

from app.errors import MeetingNoTranscriptError
from app.integrations.meeting.records import MeetingRecord


def require_transcript(record: MeetingRecord) -> None:
    if not record.transcript:
        raise MeetingNoTranscriptError("The meeting has no transcript yet.")


def format_transcript(record: MeetingRecord) -> str:
    """One line per transcript segment, speaker and text."""
    return "\n".join(
        f"{line.speaker}: {line.text}" if line.speaker else line.text for line in record.transcript
    )
