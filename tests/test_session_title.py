"""A session's title: what is taken from the model's output, when a
completion is no title at all, and the first-line title a session gets
where no summary is written.

No network — the client is replaced where ``generate_title`` is driven.
"""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from openai import OpenAIError

from app.services.session import title as title_module
from app.services.session.title import (
    FIRST_LINE_TITLE_CHARS,
    generate_title,
    title_from_first_line,
    title_from_output,
)


def test_a_plain_title_is_kept_as_written():
    assert title_from_output("季度销售报告整理") == "季度销售报告整理"


def test_only_the_first_non_empty_line_is_the_title():
    output = "\n\nComparing database engines\n\nThis title reflects the request."

    assert title_from_output(output) == "Comparing database engines"


@pytest.mark.parametrize(
    "output",
    [
        '"Fix the login bug"',
        "「Fix the login bug」",
        "**Fix the login bug**",
        "*Fix the login bug*",
    ],
)
def test_quotes_and_emphasis_around_the_title_are_dropped(output):
    assert title_from_output(output) == "Fix the login bug"


def test_emphasis_inside_the_title_is_not_wrapping():
    assert title_from_output("*a* and *b*") == "*a* and *b*"


def test_control_and_invisible_characters_are_dropped():
    output = "Weekly\N{ZERO WIDTH SPACE} \N{RIGHT-TO-LEFT OVERRIDE}report\N{ESCAPE}"

    assert title_from_output(output) == "Weekly report"


def test_a_long_title_is_cut_to_length():
    assert title_from_output("字" * 50) == "字" * 30


def test_output_with_no_text_gives_no_title():
    assert title_from_output("") == ""
    assert title_from_output(" \n\t\n") == ""
    assert title_from_output('""') == ""


def _completion(content, finish_reason="stop"):
    message = SimpleNamespace(content=content)
    return SimpleNamespace(choices=[SimpleNamespace(message=message, finish_reason=finish_reason)])


@pytest.fixture
def create(monkeypatch):
    """The client's ``chat.completions.create``, to answer as a test says."""
    create = AsyncMock()
    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(title_module, "_client", client)
    return create


async def test_the_title_is_taken_from_the_completion(create):
    create.return_value = _completion("**整理周报**\n以上是标题。")

    assert await generate_title("帮我整理一下这周的周报") == "整理周报"


async def test_a_completion_cut_off_at_the_output_limit_is_not_a_title(create):
    create.return_value = _completion("Comparing data", finish_reason="length")

    with pytest.raises(OpenAIError):
        await generate_title("Compare three database engines")


async def test_a_completion_with_no_text_is_not_a_title(create):
    create.return_value = _completion(None)

    with pytest.raises(OpenAIError):
        await generate_title("hello")


async def test_the_request_carries_the_configured_extra_fields(create, monkeypatch):
    thinking_off = {"chat_template_kwargs": {"thinking": False}}
    monkeypatch.setattr(title_module.settings, "llm_extra_body", thinking_off)
    create.return_value = _completion("整理周报")

    await generate_title("帮我整理一下这周的周报")

    assert create.call_args.kwargs["extra_body"] == thinking_off


class TestTitleFromFirstLine:
    def test_a_short_text_is_the_title(self):
        assert title_from_first_line("每天总结行业新闻") == "每天总结行业新闻"

    def test_only_the_first_line(self):
        # A prompt is often a paragraph; the sidebar has room for a phrase.
        assert title_from_first_line("总结新闻\n\n要求：\n- 三条以内") == "总结新闻"

    def test_surrounding_whitespace_is_dropped(self):
        assert title_from_first_line("  \n  总结新闻  \n") == "总结新闻"

    def test_a_long_line_is_cut_on_a_word_boundary(self):
        text = "summarise the industry news and funding rounds for today please"
        title = title_from_first_line(text)
        assert title.endswith("…")
        assert len(title) <= FIRST_LINE_TITLE_CHARS + 1
        # Cut between words, so the title reads as a phrase.
        assert not title[:-1].endswith(" ")
        assert text.startswith(title[:-1])

    def test_an_early_space_is_not_honoured(self):
        # The word-boundary alignment only looks at the second half. A line
        # whose first space sits near the start would otherwise yield a
        # title of a few characters — less useful than a mid-word cut that
        # carries the whole forty.
        title = title_from_first_line("a" * 19 + " " + "b" * 40)
        assert len(title) == FIRST_LINE_TITLE_CHARS + 1
        assert title.endswith("…")

    def test_a_late_space_is_honoured(self):
        assert title_from_first_line("a" * 20 + " " + "b" * 40) == "a" * 20 + "…"

    def test_text_without_spaces_still_gets_a_full_length_title(self):
        # CJK has no word spaces. Honouring any space at all would leave a
        # mostly-empty title; honouring none would be a severed word in
        # English. The rule is "only a space near the end counts".
        text = "每天早上九点总结行业新闻并且给出三条最重要的结论然后发送给我谢谢另外附上数据来源和链接便于核对"
        title = title_from_first_line(text)
        assert len(title) == FIRST_LINE_TITLE_CHARS + 1
        assert title[:-1] == text[:FIRST_LINE_TITLE_CHARS]

    def test_a_null_byte_is_dropped(self):
        # ``session.title`` is a ``text`` column and Postgres refuses U+0000
        # in one, so a null byte would fail the insert. Models do emit them
        # in garbled output, which a user can paste straight back.
        assert title_from_first_line("总结\x00新闻") == "总结新闻"

    def test_other_control_characters_are_dropped(self):
        # A title is rendered; a bell character in the sidebar is noise.
        assert title_from_first_line("a\x00b\x01c\x1fd") == "abcd"

    def test_the_title_always_fits_the_column(self):
        # 40 chars plus an ellipsis, against a 255-char column.
        for text in ("x" * 10_000, "总结新闻" * 500, "word " * 2_000):
            assert len(title_from_first_line(text)) <= 255

    def test_format_characters_leading_a_line_do_not_hide_it(self):
        assert title_from_first_line("\u200b\n总结新闻") == "总结新闻"

    def test_text_with_nothing_printable_is_no_title(self):
        for text in ("\u200b", "\u200b\n\u200b", "\ufeff", "   \n  "):
            assert title_from_first_line(text) == ""
