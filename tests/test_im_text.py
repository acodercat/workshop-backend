"""Fitting an answer to a chat platform: Markdown as plain text, and a long
text as pieces within a limit."""

from app.integrations.im.text import plain_text, split_text, utf8_size


class TestPlainText:
    def test_marks_go_and_words_stay(self) -> None:
        markdown = "## 结论\n\n**重要**：用 `uv sync` 安装，*不要*手改。"

        assert plain_text(markdown) == "结论\n\n重要：用 uv sync 安装，不要手改。"

    def test_a_link_keeps_its_address(self) -> None:
        # The address is the one mark that carries information of its own.
        assert plain_text("见[报告](https://example.com/r.pdf)。") == (
            "见报告 (https://example.com/r.pdf)。"
        )

    def test_a_link_titled_by_its_address_is_not_said_twice(self) -> None:
        assert plain_text("[https://a.io](https://a.io)") == "https://a.io"

    def test_a_code_block_keeps_its_code(self) -> None:
        assert plain_text("```python\nprint(1)\n```") == "print(1)"

    def test_lists_read_as_lists(self) -> None:
        assert plain_text("* 一\n* 二\n1. 三") == "- 一\n- 二\n1. 三"

    def test_arithmetic_is_not_emphasis(self) -> None:
        assert plain_text("2 * 3 * 4 = 24") == "2 * 3 * 4 = 24"


class TestSplitText:
    def test_a_text_within_the_limit_is_one_piece(self) -> None:
        assert split_text("short", 10) == ["short"]

    def test_an_empty_text_is_no_pieces(self) -> None:
        assert split_text("  \n ", 10) == []

    def test_cuts_at_a_blank_line_when_one_fits(self) -> None:
        assert split_text("first para\n\nsecond para", 14) == ["first para", "second para"]

    def test_cuts_at_a_line_end_before_a_space(self) -> None:
        assert split_text("one two\nthree four", 12) == ["one two", "three four"]

    def test_cuts_inside_a_word_only_when_nothing_else_does(self) -> None:
        assert split_text("abcdefghij", 4) == ["abcd", "efgh", "ij"]

    def test_every_piece_is_within_the_limit_and_nothing_is_lost(self) -> None:
        text = "汉字 " * 200

        pieces = split_text(text, 50, size=utf8_size)

        assert all(utf8_size(piece) <= 50 for piece in pieces)
        assert "".join(pieces).replace(" ", "") == text.replace(" ", "")

    def test_a_limit_in_bytes_never_splits_a_character(self) -> None:
        # Three bytes each; a cut at the byte limit would land inside one.
        pieces = split_text("汉字汉字汉", 7, size=utf8_size)

        assert pieces == ["汉字", "汉字", "汉"]
