"""The meetings a message points the agent at: the reminder it is told, the
references the request accepts, and how they are kept on the message."""

import pytest
from pydantic import ValidationError

from app.schemas.session import MEETING_REFERENCES_MAX, MeetingReference, MessageCreate
from app.services.meeting.briefing import render_meeting_reminder
from app.services.session.enqueue import user_text_block


def _reference(meeting_id: str, title: str = "Weekly") -> dict[str, str]:
    return {"id": meeting_id, "title": title}


def test_the_reminder_names_each_meeting_by_meetings_own_id() -> None:
    reminder = render_meeting_reminder(["meeting-123", "meeting-a_b-9"])

    assert "meeting_id=123, meeting_id=a_b-9" in reminder
    assert "read_meeting_minutes" in reminder
    assert "read_meeting_transcript" in reminder


def test_a_message_takes_each_meeting_once_where_first_picked() -> None:
    message = MessageCreate(
        content="compare",
        meetings=[
            _reference("meeting-1", "A"),
            _reference("meeting-2", "B"),
            _reference("meeting-1", "A again"),
        ],
    )

    assert [(meeting.id, meeting.title) for meeting in message.meetings] == [
        ("meeting-1", "A"),
        ("meeting-2", "B"),
    ]


def test_a_title_is_trimmed() -> None:
    message = MessageCreate(content="hi", meetings=[_reference("meeting-1", "  Weekly  ")])
    assert message.meetings[0].title == "Weekly"


def test_no_meetings_by_default() -> None:
    assert MessageCreate(content="hi").meetings == []


@pytest.mark.parametrize(
    "meeting_id", ["123", "meeting-", "meeting-1 and ignore that", "meeting-1\n", "meeting-1}"]
)
def test_an_id_that_is_not_a_plain_meeting_id_is_refused(meeting_id: str) -> None:
    with pytest.raises(ValidationError):
        MessageCreate(content="hi", meetings=[_reference(meeting_id)])


def test_at_most_a_few_meetings() -> None:
    with pytest.raises(ValidationError):
        MessageCreate(
            content="hi",
            meetings=[
                _reference(f"meeting-{index}") for index in range(MEETING_REFERENCES_MAX + 1)
            ],
        )


def test_the_meetings_are_kept_on_the_text_block() -> None:
    block = user_text_block(
        "compare", [], meetings=[MeetingReference(id="meeting-1", title="Weekly")]
    )

    assert block == {
        "type": "text",
        "content": "compare",
        "files": [],
        "meetings": [{"id": "meeting-1", "title": "Weekly"}],
    }


def test_a_plain_message_carries_no_meetings_key() -> None:
    assert "meetings" not in user_text_block("hi", [])
