"""Reading a meeting's topics from the model's answer, and what is asked."""

import json
from typing import get_args
from unittest.mock import MagicMock

import pytest

from app.errors import MeetingGenerationFailedError, MeetingNoTranscriptError
from app.schemas.meeting import PointKind
from app.services.meeting import topics
from tests.meeting_fakes import FakeMeeting, meeting_context_for


def _answer(*points: dict, status: str = "decided") -> str:
    return json.dumps(
        {
            "topics": [
                {"title": "計費", "status": status, "summary": "延到十月", "points": list(points)}
            ]
        }
    )


def _point(lines: list[int], kind: str = "point", **fields: str) -> dict:
    return {"kind": kind, "text": "t", "lines": lines, **fields}


def test_lines_are_cited_by_position_in_the_order_cited() -> None:
    [topic] = topics.read_answer(_answer(_point([3, 1, 3])), line_count=3)

    # From 1 to from 0; once each; the speaker's own words still first.
    assert topic.points[0].lines == [2, 0]


def test_what_cites_no_line_the_transcript_has_is_dropped() -> None:
    read = topics.read_answer(_answer(_point([2, 9]), _point([0, 9])), line_count=2)

    assert [point.lines for point in read[0].points] == [[1]]
    # A topic left with no point goes too.
    assert topics.read_answer(_answer(_point([9])), line_count=2) == []


def test_only_an_action_has_an_owner_and_a_due_date() -> None:
    action, view = topics.read_answer(
        _answer(
            _point([1], "action", owner="李四", due="九月底"),
            _point([1], "point", owner="張三", due="明天"),
        ),
        line_count=1,
    )[0].points

    assert (action.owner, action.due) == ("李四", "九月底")
    assert (view.owner, view.due) == (None, None)


def test_no_more_is_kept_than_the_instructions_allow() -> None:
    topic = {"title": "t", "status": "open", "summary": "s", "points": [_point([1])] * 9}
    answer = json.dumps({"topics": [topic] * 12})

    read = topics.read_answer(answer, line_count=1)

    assert (len(read), len(read[0].points)) == (8, 6)


def test_text_around_the_json_is_ignored() -> None:
    fenced = f"```json\n{_answer(_point([1]))}\n```"

    assert topics.read_answer(fenced, line_count=1)[0].title == "計費"


@pytest.mark.parametrize(
    "answer",
    ["", "no topics here", '{"topics": [{"title": "x"}]}', _answer(_point([1]), status="maybe")],
)
def test_an_answer_that_is_not_the_json_asked_for_fails(answer: str) -> None:
    with pytest.raises(MeetingGenerationFailedError) as raised:
        topics.read_answer(answer, line_count=1)

    assert raised.value.details == {"reason": "unreadable"}


def test_the_topics_are_asked_for_in_their_language_with_lines_to_cite() -> None:
    asked = topics.topics_instructions("tc")

    assert "Traditional Chinese" in asked
    assert "[L12] is 12" in asked
    assert "'decided'" in asked and "'open'" in asked
    # Who said what is the page's to show, by the names the user gave.
    assert "speaker label exactly as written" in asked


def test_every_kind_of_point_is_explained_to_the_model() -> None:
    # The answer shape and the explanations are built from one table; a kind
    # added to the schema but not to it would be one the model never writes.
    asked = topics.topics_instructions("en")

    for kind in get_args(PointKind):
        assert f"'{kind}' for " in asked


async def test_a_meeting_with_no_transcript_is_refused_before_anything_starts() -> None:
    fake = FakeMeeting()
    fake.record["list"][0]["recognition_message"] = []

    async with meeting_context_for(fake) as ctx:
        with pytest.raises(MeetingNoTranscriptError):
            # Refused before the database is read.
            await anext(topics.stream_topics(ctx, MagicMock(), "m1", language="tc"))
