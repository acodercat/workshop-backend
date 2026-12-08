"""A mail's HTML body, made safe to show on the mail page.

The page renders it in a sandboxed frame that runs no script; this is the
other half: what reaches the frame is cleaned with an allow-list
(``nh3``, the Ammonia sanitizer). Scripts, event handlers, forms, frames,
``<meta>`` (a refresh would navigate the frame) and ``<link>`` go; the
markup a mail is laid out with — tables, inline styles and ``<style>``
blocks, presentational attributes — stays.

Images are of two kinds. One embedded in the mail is referenced as
``cid:<content id>``; the caller fetches those the body references
(:func:`referenced_images`) and they are written in as ``data:`` URLs, so
the body is whole on its own. A remote one stays as it is: the page loads
it only when the user asks (``MailHtml.remote_images`` says there is one),
since loading it tells the sender the mail was opened.
"""

import re
from collections.abc import Mapping

import nh3

from app.integrations.mail.protocol import MailHtml

# A body longer than this is shown as text: a marketing mail can be
# megabytes of markup.
_MAX_SOURCE_CHARS = 1_000_000

_TAGS = nh3.ALLOWED_TAGS | {"style", "font", "center"}
# What a mail's markup is laid out with, on any tag.
_LAYOUT_ATTRIBUTES = {
    *("style", "class", "align", "valign", "width", "height", "dir"),
    *("bgcolor", "background", "color", "face", "size", "border"),
    *("cellpadding", "cellspacing", "colspan", "rowspan"),
}
_ATTRIBUTES = {
    **{tag: set(attributes) for tag, attributes in nh3.ALLOWED_ATTRIBUTES.items()},
    "*": _LAYOUT_ATTRIBUTES,
}
_URL_SCHEMES = {"http", "https", "mailto", "cid", "data"}

_CID = re.compile(r"""cid:([^"'\s)>]+)""", re.IGNORECASE)
_REMOTE_IMAGE = re.compile(
    r"""(?:\bsrc|\bbackground)="https?:|url\(\s*(?:&quot;|['"])?\s*https?:""", re.IGNORECASE
)


def referenced_images(html: str) -> set[str]:
    """The content ids of the embedded images ``html`` shows."""
    return {match.group(1) for match in _CID.finditer(html)}


def safe_html(html: str, images: Mapping[str, str]) -> MailHtml | None:
    """``html`` cleaned, its embedded images written in from ``images``
    (content id → ``data:`` URL); one missing there is dropped. ``None``
    when it is too long to show, or nothing is left of it."""
    if len(html) > _MAX_SOURCE_CHARS:
        return None

    def keep(tag: str, attribute: str, value: str) -> str | None:
        url = value.strip()
        if url.lower().startswith("cid:"):
            return images.get(url[4:]) if tag == "img" else None
        if url.lower().startswith("data:"):
            # An image only: a ``data:`` link would open a page of the
            # sender's making.
            return value if tag == "img" and url.lower().startswith("data:image/") else None
        return value

    cleaned = nh3.clean(
        html,
        tags=_TAGS,
        clean_content_tags={"script", "title"},
        attributes=_ATTRIBUTES,
        url_schemes=_URL_SCHEMES,
        attribute_filter=keep,
        link_rel="noopener noreferrer",
        strip_comments=True,
    ).strip()
    if not cleaned:
        return None
    return MailHtml(html=cleaned, remote_images=bool(_REMOTE_IMAGE.search(cleaned)))
