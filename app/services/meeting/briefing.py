"""What the agent is told about the meetings a message points it at.

The user can pick meetings of theirs in the composer. The message carries
their ids; the agent is told, in a ``<system-reminder>`` carried on the turn
(``session_turn.reminders``), which they are and to read them — with the
worker's meeting tools — before it answers. The worker forwards the text
verbatim. English, like the rest of the agent's system-side text.

Pure: no I/O. The ids are the meeting workspace's (``meeting-<id>``), held to
a plain charset by the request schema; the tools take Meeting's own id.
"""

from app.schemas.meeting import HOSTED_PREFIX


def render_meeting_reminder(meeting_ids: list[str]) -> str:
    """The reminder for a message about ``meeting_ids``."""
    listed = ", ".join(
        f"meeting_id={meeting_id.removeprefix(HOSTED_PREFIX)}" for meeting_id in meeting_ids
    )
    return (
        f"The user's message is about these meetings of theirs: {listed}. "
        "Read what you need of each — read_meeting_minutes for the record of it, "
        "read_meeting_transcript for who said what — before you answer, rather "
        "than asking which meeting they mean."
    )
