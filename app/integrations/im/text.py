"""Fitting an answer to a chat platform: plain text where Markdown is not
shown, and several messages where one would be too long.

Pure functions, shared by the adapters. Each adapter knows its platform's
format and limit and calls these with them.
"""

import re
from collections.abc import Callable

_FENCE = re.compile(r"^```[^\n]*\n?", re.MULTILINE)
_IMAGE = re.compile(r"!\[([^\]]*)\]\(([^)\s]+)[^)]*\)")
_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)[^)]*\)")
_HEADING = re.compile(r"^#{1,6}[ \t]+", re.MULTILINE)
_QUOTE = re.compile(r"^>[ \t]?", re.MULTILINE)
_BULLET = re.compile(r"^([ \t]*)[*+][ \t]+", re.MULTILINE)
_EMPHASIS = re.compile(r"(\*\*|__|~~)(?=\S)(.+?)(?<=\S)\1", re.DOTALL)
# A star is a mark only when it hugs what it marks: ``2 * 3 * 4`` is
# arithmetic.
_ITALIC = re.compile(r"(?<!\*)\*(?=\S)([^*\n]+?)(?<=\S)\*(?!\*)")
_CODE = re.compile(r"`([^`\n]+)`")


def plain_text(markdown: str) -> str:
    """``markdown`` as a platform that shows only text should receive it:
    the marks gone, the words and the structure kept.

    A link keeps its address — ``title (url)`` — because it is the one mark
    that carries information of its own. Tables and nested lists are left as
    written: they read acceptably as text, and reflowing them would guess.
    """
    text = _FENCE.sub("", markdown)
    text = _IMAGE.sub(_titled_address, text)
    text = _LINK.sub(_titled_address, text)
    text = _HEADING.sub("", text)
    text = _QUOTE.sub("", text)
    text = _BULLET.sub(r"\1- ", text)
    text = _EMPHASIS.sub(r"\2", text)
    text = _ITALIC.sub(r"\1", text)
    text = _CODE.sub(r"\1", text)
    return text.strip()


def _titled_address(match: re.Match[str]) -> str:
    title, address = match.group(1), match.group(2)
    if not title or title == address:
        return address
    return f"{title} ({address})"


def utf8_size(text: str) -> int:
    """``text``'s size as a platform that limits bytes counts it."""
    return len(text.encode())


def split_text(text: str, limit: int, *, size: Callable[[str], int] = len) -> list[str]:
    """``text`` as pieces of at most ``limit`` each, by ``size`` —
    characters unless the platform counts otherwise.

    Cut where a reader would pause: at a blank line if one fits, else at a
    line end, else at a space, and only inside a word when nothing else
    does. Pieces carry no leading or trailing blank lines. An empty text is
    no pieces.
    """
    pieces: list[str] = []
    rest = text.strip()
    while rest:
        if size(rest) <= limit:
            pieces.append(rest)
            break
        head = _longest_prefix(rest, limit, size)
        cut = _pause_before(head)
        pieces.append(rest[:cut].rstrip())
        rest = rest[cut:].lstrip()
    return pieces


def _longest_prefix(text: str, limit: int, size: Callable[[str], int]) -> str:
    """The longest prefix of ``text`` within ``limit``, at least one
    character so a split always advances."""
    low, high = 1, len(text)
    while low < high:
        middle = (low + high + 1) // 2
        if size(text[:middle]) <= limit:
            low = middle
        else:
            high = middle - 1
    return text[:low]


def _pause_before(head: str) -> int:
    """Where to cut ``head``: after its last blank line, line end or space,
    whichever exists first in that order; its whole length otherwise."""
    for pause in ("\n\n", "\n", " "):
        at = head.rfind(pause)
        if at > 0:
            return at
    return len(head)
