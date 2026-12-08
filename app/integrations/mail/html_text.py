"""The readable text of an HTML mail body.

A mail body is often HTML only; the mail page shows text. This keeps the
words, turns block elements into line breaks, and drops what is never read
(scripts, styles, the head) along with every tag's attributes — so a link
keeps its words and loses its address. A copy of the worker's
``agent_worker/infra/mail/html_text.py``, which reads bodies for the agent:
keep the two in step.
"""

import re
from html.parser import HTMLParser

_BLOCKS = frozenset(
    {
        *("br", "hr", "p", "div", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"),
        *("ul", "ol", "li", "table", "tr", "td", "th"),
    }
)
_UNREAD = frozenset({"script", "style", "head", "title"})
# How much of a body is read at most. A marketing mail can be megabytes of
# markup; parsing all of it would hold the event loop for a body no one
# reads that far.
_MAX_SOURCE_CHARS = 200_000


class _TextCollector(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skipping = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _UNREAD:
            self._skipping += 1
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in _UNREAD:
            self._skipping = max(0, self._skipping - 1)
        elif tag in _BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self._skipping:
            self.parts.append(data)


def looks_like_html(text: str) -> bool:
    """Whether ``text`` is markup rather than plain text."""
    return bool(re.search(r"<(!doctype|html|body|div|p|br|table|span)[\s/>]", text, re.IGNORECASE))


def text_from_html(html: str) -> str:
    """The words of ``html``, a line per block, blank runs collapsed."""
    collector = _TextCollector()
    collector.feed(html)
    collector.close()
    text = "".join(collector.parts).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def readable(body: str) -> str:
    """``body`` as text: converted when it is HTML, as it is otherwise. Only
    the first ``_MAX_SOURCE_CHARS`` of it are read."""
    body = body[:_MAX_SOURCE_CHARS]
    return text_from_html(body) if looks_like_html(body) else body.strip()
