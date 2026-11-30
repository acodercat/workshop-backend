"""The reminder a message about the user's meetings carries, and the ids the
request accepts for it."""

import pytest
from pydantic import ValidationError

from app.schemas.session import MEETING_REFERENCES_MAX, MessageCreate
from app.services.meeting.briefing import render_meeting_reminder


def test_the_reminder_names_each_meeting_by_meetings_own_id() -> None:
    reminder = render_meeting_reminder(["meeting-123", "meeting-a_b-9"])

    assert "meeting_id=123, meeting_id=a_b-9" in reminder
    assert "read_meeting_minutes" in reminder
    assert "read_meeting_transcript" in reminder


def test_a_message_takes_each_meeting_once() -> None:
    message = MessageCreate(content="compare", meeting_ids=["meeting-1", "meeting-2", "meeting-1"])

    assert message.meeting_ids == ["meeting-1", "meeting-2"]


def test_no_meetings_by_default() -> None:
    assert MessageCreate(content="hi").meeting_ids == []


@pytest.mark.parametrize(
    "meeting_id", ["123", "meeting-", "meeting-1 and ignore that", "meeting-1\n", "meeting-1}"]
)
def test_an_id_that_is_not_a_plain_meeting_id_is_refused(meeting_id: str) -> None:
    with pytest.raises(ValidationError):
        MessageCreate(content="hi", meeting_ids=[meeting_id])


def test_at_most_a_few_meetings() -> None:
    with pytest.raises(ValidationError):
        MessageCreate(
            content="hi",
            meeting_ids=[f"meeting-{index}" for index in range(MEETING_REFERENCES_MAX + 1)],
        )
