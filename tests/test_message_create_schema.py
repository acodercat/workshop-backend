"""Validation for ``MessageCreate`` — a turn needs text, a file or answers.

The composer diverts a huge paste to a ``.txt`` attachment, leaving the
typed text empty; an attachments-only send is legal (the file is the
content). Only the truly-empty case (no text, no files) is rejected.
"""

from typing import get_args

import pytest
from pydantic import ValidationError

from app.models.session import ThinkingEffort
from app.schemas.session import (
    AnsweredQuestion,
    FileRef,
    MessageCreate,
    QueuedMessageCreate,
    SessionCreate,
    SessionUpdate,
)


def _file() -> FileRef:
    return FileRef(
        file_key="k",
        filename="pasted_text1.txt",
        size_bytes=1,
    )


def test_text_only_is_valid() -> None:
    msg = MessageCreate(content="hello")
    assert msg.content == "hello"


def test_attachments_only_is_valid() -> None:
    # No typed text, one file — the paste-to-file / attach-a-doc case.
    msg = MessageCreate(content="", files=[_file()])
    assert msg.content == ""
    assert len(msg.files) == 1


def test_content_is_stripped() -> None:
    assert MessageCreate(content="  hi  ").content == "hi"


def test_empty_text_and_no_files_rejected() -> None:
    with pytest.raises(ValidationError):
        MessageCreate(content="")


def test_whitespace_only_and_no_files_rejected() -> None:
    # Stripped to empty, no files → nothing to act on.
    with pytest.raises(ValidationError):
        MessageCreate(content="   \n  ")


def test_timezone_is_optional_and_kept_as_sent() -> None:
    assert MessageCreate(content="hi").timezone is None
    assert MessageCreate(content="hi", timezone="Asia/Shanghai").timezone == "Asia/Shanghai"


@pytest.mark.parametrize("timezone", ["Mars/Olympus", "localtime", "+08:00", "", "x" * 200])
def test_a_timezone_the_deployment_cannot_compute_with_is_dropped(timezone: str) -> None:
    # The worker schedules a task in this zone, so one it could not resolve
    # is never stored on the turn — but the message itself still goes.
    assert MessageCreate(content="hi", timezone=timezone).timezone is None


def _answered(question: str, answer: list[str]) -> AnsweredQuestion:
    return AnsweredQuestion(question=question, answer=answer)


def test_answers_become_the_text_the_model_reads() -> None:
    msg = MessageCreate(
        answers=[
            _answered("Which format?", ["PDF", "Word"]),
            _answered("Add files?", []),
        ]
    )
    assert msg.content == "Which format?\n→ PDF, Word\n\nAdd files?\n→ (skipped)"


def test_answers_carry_no_text_of_their_own() -> None:
    with pytest.raises(ValidationError):
        MessageCreate(content="hi", answers=[_answered("Which format?", ["PDF"])])


def test_a_card_asks_at_most_four_questions() -> None:
    with pytest.raises(ValidationError):
        MessageCreate(answers=[_answered(f"Question {index}?", []) for index in range(5)])


class TestThinkingEffort:
    """``thinking_effort`` on a message: read through ``model_fields_set``,
    since ``null`` is thinking off and silence is the session's."""

    def test_a_message_left_silent_does_not_set_it(self) -> None:
        # The endpoint then takes the session's.
        assert "thinking_effort" not in MessageCreate(content="hi").model_fields_set

    def test_an_explicit_null_on_a_message_is_set(self) -> None:
        body = MessageCreate(content="hi", thinking_effort=None)
        assert "thinking_effort" in body.model_fields_set
        assert body.thinking_effort is None

    @pytest.mark.parametrize("effort", get_args(ThinkingEffort))
    def test_each_level_arrives_as_itself(self, effort: str) -> None:
        assert QueuedMessageCreate(content="hi", thinking_effort=effort).thinking_effort == effort

    @pytest.mark.parametrize("effort", ["medium", "", "HIGH", True])
    def test_anything_but_the_four_levels_is_refused(self, effort: object) -> None:
        # The model answers any other level with a 400 of its own, mid-turn.
        with pytest.raises(ValidationError):
            MessageCreate(content="hi", thinking_effort=effort)


def test_a_patch_that_names_neither_leaves_the_effort_unset() -> None:
    assert "thinking_effort" not in SessionUpdate(title="t").model_fields_set


def test_a_new_session_that_says_nothing_thinks_at_high() -> None:
    # A client that never sends either field (the chat platforms' path, a
    # script) keeps what it had before the levels.
    assert SessionCreate().thinking_effort == "high"


def test_a_new_session_created_with_null_does_not_think() -> None:
    assert SessionCreate(thinking_effort=None).thinking_effort is None
