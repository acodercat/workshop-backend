"""Listing and reading a mailbox through Composio's Gmail and Outlook tools.

Each provider answers in its own shape, and :func:`gmail_summary` /
:func:`outlook_summary` (and the ``_message`` pair) read them:

- Gmail's tools flatten a message into one record — ``messageId``,
  ``sender`` and ``to`` (``Name <address>`` lines), ``subject``,
  ``messageTimestamp`` (ISO 8601), ``labelIds`` (``UNREAD`` while unread),
  ``preview.body``, ``messageText`` (the plain-text body) and
  ``attachmentList``. A read also carries Gmail's ``payload``, whose
  ``headers`` are the only place the Cc line is. A folder is a search
  (``in:inbox``), paged by Gmail's ``nextPageToken``.
  The ``payload`` is Gmail's MIME tree: the ``text/html`` part is the body
  shown, and an embedded image is a part with a ``Content-ID`` whose bytes
  ``GMAIL_GET_ATTACHMENT`` hands over as a download URL.
- Outlook's tools pass Microsoft Graph's ``message`` resource through:
  ``id``, ``subject``, ``from`` / ``toRecipients`` / ``ccRecipients``
  (``emailAddress`` each), ``receivedDateTime``, ``isRead``, ``bodyPreview``,
  ``hasAttachments`` and ``body``. A folder is listed by its well-known name
  and searched within, paged by the tool's ``next_page_token``. An embedded
  image's ``contentId`` and bytes come only with the message's full
  attachment list (``response_detail: full``), so that is asked for only
  when the body shows one; for a mail with attachments and no embedded
  image, the list without bytes (``minimal``) names its files.

A body's embedded images are written into its HTML
(:mod:`~app.integrations.mail.html_body`): at most :data:`_MAX_IMAGES`, each
at most :data:`_MAX_IMAGE_BYTES`. One that cannot be had is left out, and
the mail is shown without it. A message's other files — and an embedded
image that could not be shown — are listed with a message-local id so the
page can fetch that one file later. A fetch reads the message again; a
filename alone is only a fallback when it identifies exactly one file.

The worker reads the same records for the agent
(``agent_worker/infra/mail/``); the two are separate because the page and
the agent want different things of a message.

Nothing is retried, and nothing is written: listing and reading leave a
message unread.
"""

import asyncio
import base64
import binascii
import hashlib
import logging
from collections import Counter, defaultdict
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime
from email.message import Message
from email.utils import getaddresses, parseaddr
from html import unescape
from typing import Any

import composio_client
import httpx
from composio import Composio

from app.integrations.composio.client import LOST_CONNECTION_SLUGS, call_composio, refusal_slug
from app.integrations.mail.composio import grant_refused, provider_status
from app.integrations.mail.html_body import referenced_images, safe_html
from app.integrations.mail.html_text import readable
from app.integrations.mail.protocol import (
    AttachmentFile,
    MailAccessLost,
    MailAttachmentNotFound,
    MailAttachmentTooLarge,
    Mailbox,
    MailContact,
    MailFolder,
    MailMessage,
    MailMessageNotFound,
    MailPage,
    MailProvider,
    MailServiceError,
    MailSummary,
    MailUnavailable,
    ReceivedAttachment,
)

logger = logging.getLogger(__name__)

_GMAIL_LIST = "GMAIL_FETCH_EMAILS"
_GMAIL_READ = "GMAIL_FETCH_MESSAGE_BY_MESSAGE_ID"
_GMAIL_ATTACHMENT = "GMAIL_GET_ATTACHMENT"
_GMAIL_FOLDERS = {MailFolder.INBOX: "in:inbox", MailFolder.SENT: "in:sent"}

_OUTLOOK_LIST = "OUTLOOK_LIST_MESSAGES"
_OUTLOOK_READ = "OUTLOOK_GET_MESSAGE"
_OUTLOOK_ATTACHMENTS = "OUTLOOK_LIST_OUTLOOK_ATTACHMENTS"
_OUTLOOK_ATTACHMENT = "OUTLOOK_DOWNLOAD_OUTLOOK_ATTACHMENT"
_OUTLOOK_FOLDERS = {MailFolder.INBOX: "inbox", MailFolder.SENT: "sentitems"}
_OUTLOOK_LISTED = [
    *("id", "subject", "from", "toRecipients", "receivedDateTime"),
    *("isRead", "bodyPreview", "hasAttachments"),
]


_MAX_IMAGES = 20
_MAX_IMAGE_BYTES = 2 * 1024 * 1024
# What one click will carry. Gmail's own ceiling is 25 MiB; past it the
# mailbox still has the file and the page says so instead of buffering it.
_MAX_ATTACHMENT_BYTES = 25 * 1024 * 1024
_DOWNLOAD_TIMEOUT = httpx.Timeout(20.0, connect=5.0)
_ATTACHMENT_TIMEOUT = httpx.Timeout(60.0, connect=5.0)


@dataclass(frozen=True)
class _GmailImage:
    """An embedded image part: its bytes inline (``data``, base64url), or
    held by Gmail as an attachment."""

    mime_type: str
    filename: str
    attachment_id: str | None
    data: str | None


@dataclass(frozen=True)
class _GmailFile:
    """The page's stable selector is distinct from Gmail's current download id."""

    cid: str
    selector: str
    filename: str
    mime_type: str
    size_bytes: int | None
    data: str | None
    attachment_id: str


class ComposioMailInbox:
    """:class:`~app.integrations.mail.protocol.MailInbox` over Composio, on
    the client pinned at :data:`~app.integrations.mail.composio.TOOLKIT_VERSIONS`
    (the versions these slugs and records are spelled at)."""

    def __init__(self, client: Composio) -> None:
        self._client = client

    async def list_messages(
        self,
        mailbox: Mailbox,
        folder: MailFolder,
        *,
        query: str,
        cursor: str | None,
        limit: int,
    ) -> MailPage:
        arguments: dict[str, Any]
        match mailbox.provider:
            case MailProvider.GMAIL:
                arguments = {
                    "query": f"{_GMAIL_FOLDERS[folder]} {query}".strip(),
                    "max_results": limit,
                    # The preview needs the detailed fetch; the payload
                    # (each whole message) is not wanted.
                    "verbose": True,
                    "include_payload": False,
                }
                if cursor:
                    arguments["page_token"] = cursor
                data = await self._run(mailbox, _GMAIL_LIST, arguments)
                records = _records(data, "messages")
                return MailPage(
                    items=tuple(gmail_summary(record) for record in records),
                    next_cursor=_text(data.get("nextPageToken")) or None,
                )
            case MailProvider.OUTLOOK:
                arguments = {
                    "folder": _OUTLOOK_FOLDERS[folder],
                    "top": limit,
                    "select": _OUTLOOK_LISTED,
                }
                if query:
                    # Graph returns a search newest first, unsorted.
                    arguments["search"] = query
                if cursor:
                    arguments["page_token"] = cursor
                data = await self._run(mailbox, _OUTLOOK_LIST, arguments)
                resources = _records(data, "value")
                return MailPage(
                    items=tuple(outlook_summary(resource) for resource in resources),
                    next_cursor=_text(data.get("next_page_token")) or None,
                )

    async def read_message(self, mailbox: Mailbox, message_id: str) -> MailMessage:
        match mailbox.provider:
            case MailProvider.GMAIL:
                record = await self._run(
                    mailbox,
                    _GMAIL_READ,
                    {"message_id": message_id, "format": "full"},
                    reading=True,
                )
                content = gmail_content(record.get("payload"), record.get("attachmentList"))
                embedded = referenced_images(content.html)
                images = await self._gmail_images(mailbox, message_id, content.images, embedded)
                return gmail_message(record, content.html, images, _listed(content.files, images))
            case MailProvider.OUTLOOK:
                resource = await self._run(
                    mailbox, _OUTLOOK_READ, {"message_id": message_id}, reading=True
                )
                html = outlook_html(resource)
                embedded = referenced_images(html)
                # Graph counts only attachments that are not inline.
                records = (
                    await self._outlook_attachments(mailbox, message_id, full=bool(embedded))
                    if embedded or resource.get("hasAttachments") is True
                    else []
                )
                images = outlook_images(records, embedded)
                return outlook_message(
                    resource, html, images, _listed(outlook_files(records), images)
                )

    async def read_attachment(
        self, mailbox: Mailbox, message_id: str, attachment_id: str, filename: str = ""
    ) -> AttachmentFile:
        match mailbox.provider:
            case MailProvider.GMAIL:
                return await self._gmail_attachment(mailbox, message_id, attachment_id, filename)
            case MailProvider.OUTLOOK:
                return await self._outlook_attachment(mailbox, message_id, attachment_id, filename)

    async def _gmail_attachment(
        self, mailbox: Mailbox, message_id: str, attachment_id: str, filename: str
    ) -> AttachmentFile:
        """Resolve the listed part on a fresh read, then use its current bytes or id."""
        record = await self._run(
            mailbox, _GMAIL_READ, {"message_id": message_id, "format": "full"}, reading=True
        )
        found = _gmail_file(record, attachment_id, filename)
        if found is None:
            raise MailAttachmentNotFound(attachment_id)
        _refuse_large(found.size_bytes)
        if found.data is not None:
            return AttachmentFile(
                filename=found.filename,
                mime_type=found.mime_type,
                content=_decode_attachment(found.data),
            )
        if not found.attachment_id:
            raise MailAttachmentNotFound(attachment_id)
        answer = await self._run(
            mailbox,
            _GMAIL_ATTACHMENT,
            {
                "message_id": message_id,
                "attachment_id": found.attachment_id,
                "file_name": found.filename,
            },
        )
        content, mime_type = await _bytes_of(answer)
        return AttachmentFile(
            filename=found.filename,
            mime_type=mime_type or found.mime_type,
            content=content,
        )

    async def _outlook_attachment(
        self, mailbox: Mailbox, message_id: str, attachment_id: str, filename: str
    ) -> AttachmentFile:
        """The file ``attachment_id`` or ``filename`` names. The list (without
        bytes) says which file and how large it is; the download is that one
        file."""
        data = await self._run(
            mailbox,
            _OUTLOOK_ATTACHMENTS,
            {"message_id": message_id, "response_detail": "minimal"},
            reading=True,
        )
        found = _outlook_match(_attachment_records(data), attachment_id, filename)
        if found is None:
            raise MailAttachmentNotFound(attachment_id)
        name = _text(found.get("name")) or filename or "attachment"
        size = found.get("size")
        _refuse_large(size if isinstance(size, int) else None)
        answer = await self._run(
            mailbox,
            _OUTLOOK_ATTACHMENT,
            {
                "message_id": message_id,
                "attachment_id": _outlook_attachment_id(found),
                "file_name": name,
            },
        )
        content, mime_type = await _bytes_of(answer)
        listed = _text(found.get("contentType")).split(";", 1)[0].strip().lower()
        return AttachmentFile(
            filename=name,
            mime_type=mime_type or listed or "application/octet-stream",
            content=content,
        )

    async def _gmail_images(
        self,
        mailbox: Mailbox,
        message_id: str,
        parts: Mapping[str, _GmailImage],
        wanted: set[str],
    ) -> dict[str, str]:
        """The embedded images ``wanted`` (content ids) as ``data:`` URLs."""
        found = [(cid, parts[cid]) for cid in sorted(wanted) if cid in parts][:_MAX_IMAGES]
        if not found:
            return {}
        async with httpx.AsyncClient(timeout=_DOWNLOAD_TIMEOUT) as http:
            urls = await asyncio.gather(
                *(self._gmail_image(http, mailbox, message_id, part) for _, part in found)
            )
        return {cid: url for (cid, _), url in zip(found, urls, strict=True) if url}

    async def _gmail_image(
        self, http: httpx.AsyncClient, mailbox: Mailbox, message_id: str, part: _GmailImage
    ) -> str | None:
        if part.data is not None:
            return _image_url(part.mime_type, _base64(part.data, urlsafe=True))
        try:
            answer = await self._run(
                mailbox,
                _GMAIL_ATTACHMENT,
                {
                    "message_id": message_id,
                    "attachment_id": part.attachment_id,
                    "file_name": part.filename,
                },
            )
            file = answer.get("file")
            url = _text(file.get("s3url") if isinstance(file, dict) else None)
            return _image_url(part.mime_type, await _download(http, url))
        except (MailServiceError, httpx.HTTPError) as error:
            logger.warning("mail image skipped: %s", error)
            return None

    async def _outlook_attachments(
        self, mailbox: Mailbox, message_id: str, *, full: bool
    ) -> list[dict[str, Any]]:
        """The message's attachment records — with their bytes when
        ``full``, which embedded images need — or none when they cannot be
        had: the mail is shown without them."""
        try:
            data = await self._run(
                mailbox,
                _OUTLOOK_ATTACHMENTS,
                {"message_id": message_id, "response_detail": "full" if full else "minimal"},
            )
        except MailServiceError as error:
            logger.warning("mail attachments skipped: %s", error)
            return []
        return _attachment_records(data)

    async def _run(
        self,
        mailbox: Mailbox,
        slug: str,
        arguments: dict[str, Any],
        *,
        reading: bool = False,
    ) -> dict[str, Any]:
        """``slug``'s ``data``, run as the mailbox's owner on its grant.
        ``reading`` is whether it reads one message by id — the only call a
        missing message can fail."""
        result = await call_composio(
            lambda: self._client.tools.execute(
                slug,
                arguments,
                connected_account_id=mailbox.account_id,
                user_id=mailbox.owner_id,
            ),
            lambda error: _call_failure(slug, error),
        )
        if not result.get("successful"):
            raise _provider_failure(slug, result, reading=reading)
        data = result.get("data")
        if not isinstance(data, dict):
            raise MailUnavailable(f"{slug}: no data in the answer")
        return data


def gmail_summary(record: dict[str, Any]) -> MailSummary:
    """One Gmail record as a listed message."""
    preview = record.get("preview")
    labels = record.get("labelIds")
    return MailSummary(
        id=_text(record.get("messageId")),
        sender=_contact(_text(record.get("sender"))),
        recipients=_contacts(_text(record.get("to"))),
        subject=_text(record.get("subject")),
        # Gmail's preview is HTML-escaped (``I&#39;m``); Outlook's is not.
        snippet=unescape(_text(preview.get("body") if isinstance(preview, dict) else None)).strip(),
        received_at=_time(record.get("messageTimestamp")),
        unread=isinstance(labels, list) and "UNREAD" in labels,
        has_attachments=bool(_list(record.get("attachmentList"))),
    )


def gmail_message(
    record: dict[str, Any],
    html: str,
    images: Mapping[str, str],
    attachments: tuple[ReceivedAttachment, ...],
) -> MailMessage:
    """One Gmail record read in full, with its HTML body, the embedded
    images it shows (content id → ``data:`` URL) and its attachments."""
    payload = record.get("payload")
    headers = payload.get("headers") if isinstance(payload, dict) else None
    cc = next(
        (
            _text(header.get("value"))
            for header in _list(headers)
            if isinstance(header, dict) and _text(header.get("name")).lower() == "cc"
        ),
        "",
    )
    return MailMessage(
        summary=gmail_summary(record),
        cc=_contacts(cc),
        body=readable(_text(record.get("messageText"))),
        html=safe_html(html, images) if html else None,
        attachments=attachments,
    )


@dataclass(frozen=True)
class _GmailContent:
    """What a Gmail payload's parts hold: its HTML body (empty without
    one), the image parts a body may embed, by content id, and its files
    with their content ids (empty for none)."""

    html: str
    images: dict[str, _GmailImage]
    files: tuple[tuple[str, ReceivedAttachment], ...]


def gmail_content(payload: Any, listed: Any = None) -> _GmailContent:
    """A Gmail payload's HTML body, embeddable images and files."""
    html = ""
    images: dict[str, _GmailImage] = {}
    parts = list(_gmail_parts(payload))
    for part in parts:
        headers = _gmail_headers(part)
        mime_type = _text(part.get("mimeType")).lower()
        body = part.get("body")
        body = body if isinstance(body, dict) else {}
        data = _text(body.get("data")) or None
        cid = headers.get("content-id", "").strip().strip("<>")
        attachment_id = _part_attachment_id(body) or None
        filename = _text(part.get("filename"))
        if mime_type == "text/html" and not html and data and not filename:
            html = _decoded(_base64(data, urlsafe=True), headers.get("content-type", ""))
            continue
        if mime_type.startswith("image/") and cid and (attachment_id or data):
            images[cid] = _GmailImage(
                mime_type=mime_type,
                filename=filename or "image",
                attachment_id=attachment_id,
                data=data,
            )
    files = tuple(
        (
            file.cid,
            ReceivedAttachment(file.filename, file.mime_type, file.size_bytes, file.selector),
        )
        for file in _gmail_files(parts, listed)
    )
    return _GmailContent(html=html, images=images, files=files)


def _gmail_file(record: dict[str, Any], attachment_id: str, filename: str) -> _GmailFile | None:
    """Accept old provider ids too, but never substitute another part for a selector."""
    files = _gmail_files(_gmail_parts(record.get("payload")), record.get("attachmentList"))
    matches = [
        file
        for file in files
        if attachment_id and attachment_id in (file.selector, file.attachment_id)
    ]
    if not matches and filename and not attachment_id.startswith(("part:", "mime:")):
        matches = [file for file in files if file.filename == filename]
    if len(matches) != 1:
        return None
    found = matches[0]
    # Even a unique part cannot be downloaded by an id shared with a sibling.
    if found.data is None and any(
        file is not found and file.attachment_id == found.attachment_id for file in files
    ):
        return None
    return found


def _gmail_files(parts: Iterable[dict[str, Any]], listed: Any) -> list[_GmailFile]:
    """Build the same index for listing and fetching, before hiding embedded images."""
    files: list[_GmailFile] = []
    missing: dict[str, list[int]] = defaultdict(list)
    by_part: dict[str, list[str]] = defaultdict(list)
    by_name: dict[str, list[tuple[str, dict[str, Any]]]] = defaultdict(list)
    for item in _list(listed):
        if not isinstance(item, dict) or not (download_id := _part_attachment_id(item)):
            continue
        name = _text(item.get("filename")) or _text(item.get("name"))
        if part_id := _part_id(item):
            # An id explicitly tied to one part cannot fill another part's gap.
            by_part[part_id].append(download_id)
        else:
            by_name[name].append((download_id, item))
    claimed: set[str] = set()
    inline_copies: Counter[str] = Counter()
    for part in parts:
        body = part.get("body")
        body = body if isinstance(body, dict) else {}
        name = _text(part.get("filename"))
        if not name:
            continue
        part_id = _part_id(part)
        download_id = _part_attachment_id(body)
        if not download_id and len(by_part[part_id]) == 1:
            download_id = by_part[part_id][0]
        data = _text(body.get("data")) or None
        selector = download_id
        if part_id and (download_id or data):
            selector = f"part:{part_id}"
        elif data and not download_id:
            # A partial read can reuse a MIME position for different bytes.
            digest = hashlib.sha256(f"{name}\0{data}".encode()).hexdigest()
            inline_copies[digest] += 1
            selector = f"mime:{digest}:{inline_copies[digest]}"
        if not selector:
            missing[name].append(len(files))
        if download_id:
            claimed.add(download_id)
        size = body.get("size")
        mime_type = _text(part.get("mimeType")).split(";", 1)[0].strip().lower()
        files.append(
            _GmailFile(
                cid=_gmail_headers(part).get("content-id", "").strip().strip("<>"),
                selector=selector,
                filename=name,
                mime_type=mime_type or "application/octet-stream",
                size_bytes=size if isinstance(size, int) else None,
                data=data,
                attachment_id=download_id,
            )
        )

    # Without a shared partId, the MIME positions are display slots only.
    # Each list entry supplies its own download id AND metadata.
    for name, indices in missing.items():
        entries = [(key, item) for key, item in by_name[name] if key not in claimed]
        ids = {key for key, _ in entries}
        if len(entries) != len(indices) or len(ids) != len(entries):
            continue
        claimed.update(ids)
        group = [files[index] for index in indices]
        for index, file in zip(indices, _gmail_list_files(group, entries), strict=True):
            files[index] = file
    return files


def _gmail_list_files(
    group: list[_GmailFile], entries: list[tuple[str, dict[str, Any]]]
) -> Iterator[_GmailFile]:
    """Only metadata common to all possible parts is safe to inherit."""
    sizes = {part.size_bytes for part in group}
    types = {part.mime_type for part in group}
    common_size = sizes.pop() if len(sizes) == 1 else None
    common_type = types.pop() if len(types) == 1 else "application/octet-stream"
    for download_id, item in entries:
        size = item.get("size")
        mime_type = _text(item.get("mimeType")).split(";", 1)[0].strip().lower()
        yield _GmailFile(
            cid=group[0].cid if len(group) == 1 else "",
            selector=download_id,
            filename=group[0].filename,
            mime_type=mime_type or common_type,
            size_bytes=size if isinstance(size, int) else common_size,
            data=None,
            attachment_id=download_id,
        )


def _part_id(part: dict[str, Any]) -> str:
    return _text(part.get("partId")) or _text(part.get("part_id"))


def _part_attachment_id(body: dict[str, Any]) -> str:
    return _text(body.get("attachmentId")) or _text(body.get("attachment_id"))


def _gmail_parts(part: Any) -> Iterator[dict[str, Any]]:
    """A MIME tree's parts, depth first."""
    if not isinstance(part, dict):
        return
    yield part
    for child in _list(part.get("parts")):
        yield from _gmail_parts(child)


def _gmail_headers(part: dict[str, Any]) -> dict[str, str]:
    return {
        _text(header.get("name")).lower(): _text(header.get("value"))
        for header in _list(part.get("headers"))
        if isinstance(header, dict)
    }


def _decoded(data: bytes, content_type: str) -> str:
    """``data`` as text in the charset its ``Content-Type`` names — UTF-8
    when it names none, or one Python does not know."""
    header = Message()
    header["Content-Type"] = content_type or "text/html"
    try:
        return data.decode(header.get_content_charset() or "utf-8", errors="replace")
    except LookupError:
        return data.decode("utf-8", errors="replace")


def outlook_summary(resource: dict[str, Any]) -> MailSummary:
    """One Graph ``message`` as a listed message."""
    return MailSummary(
        id=_text(resource.get("id")),
        sender=_recipient(resource.get("from")),
        recipients=_recipients(resource.get("toRecipients")),
        subject=_text(resource.get("subject")),
        snippet=_text(resource.get("bodyPreview")).strip(),
        received_at=_time(resource.get("receivedDateTime")),
        unread=resource.get("isRead") is False,
        has_attachments=resource.get("hasAttachments") is True,
    )


def outlook_message(
    resource: dict[str, Any],
    html: str,
    images: Mapping[str, str],
    attachments: tuple[ReceivedAttachment, ...],
) -> MailMessage:
    """One Graph ``message`` read in full, with its HTML body, the embedded
    images it shows (content id → ``data:`` URL) and its attachments."""
    body = resource.get("body")
    return MailMessage(
        summary=outlook_summary(resource),
        cc=_recipients(resource.get("ccRecipients")),
        body=readable(_text(body.get("content") if isinstance(body, dict) else None)),
        html=safe_html(html, images) if html else None,
        attachments=attachments,
    )


def outlook_images(records: list[dict[str, Any]], wanted: set[str]) -> dict[str, str]:
    """The embedded images ``wanted`` (content ids) among a full attachment
    list, as ``data:`` URLs."""
    images: dict[str, str] = {}
    for record in records:
        if len(images) == _MAX_IMAGES:
            break
        cid = _text(record.get("contentId")).strip("<>")
        content = _text(record.get("contentBytes"))
        if cid in wanted and content:
            url = _image_url(_text(record.get("contentType")), _base64(content))
            if url:
                images[cid] = url
    return images


def outlook_files(records: list[dict[str, Any]]) -> tuple[tuple[str, ReceivedAttachment], ...]:
    """An attachment list's files with their content ids (empty for none)."""
    return tuple(
        (
            _text(record.get("contentId")).strip("<>"),
            ReceivedAttachment(
                filename=_text(record.get("name")),
                mime_type=_text(record.get("contentType")),
                size_bytes=size if isinstance(size := record.get("size"), int) else None,
                id=_outlook_attachment_id(record),
            ),
        )
        for record in records
        if _text(record.get("name"))
    )


def _attachment_records(data: dict[str, Any]) -> list[dict[str, Any]]:
    return [record for record in _list(data.get("value")) if isinstance(record, dict)]


def _outlook_match(
    records: list[dict[str, Any]], attachment_id: str, filename: str
) -> dict[str, Any] | None:
    """Prefer Graph's id; never pick the first of several namesakes."""
    files = [
        record for record in records if _outlook_file(record) and _outlook_attachment_id(record)
    ]
    matches = [record for record in files if _outlook_attachment_id(record) == attachment_id]
    if not matches and filename:
        matches = [record for record in files if _text(record.get("name")) == filename]
    return matches[0] if len(matches) == 1 else None


def _outlook_file(record: dict[str, Any]) -> bool:
    """A named file. An embedded item or a link has no bytes to fetch."""
    if not _text(record.get("name")):
        return False
    kind = _text(record.get("@odata.type"))
    return not kind or kind.endswith("fileAttachment")


def _outlook_attachment_id(record: dict[str, Any]) -> str:
    """A file attachment's id. An embedded item or a link has none: there
    are no bytes to fetch."""
    kind = _text(record.get("@odata.type"))
    if kind and not kind.endswith("fileAttachment"):
        return ""
    return (
        _text(record.get("id"))
        or _text(record.get("attachmentId"))
        or _text(record.get("attachment_id"))
    )


def _listed(
    files: tuple[tuple[str, ReceivedAttachment], ...], shown: Mapping[str, str]
) -> tuple[ReceivedAttachment, ...]:
    """The files to list: all but the images the body shows (``shown``, by
    content id) — one it refers to but could not have is listed."""
    return tuple(file for cid, file in files if not cid or cid not in shown)


def outlook_html(resource: dict[str, Any]) -> str:
    """A Graph ``message``'s body when it is HTML; empty when it is not."""
    body = resource.get("body")
    if not isinstance(body, dict) or _text(body.get("contentType")).lower() != "html":
        return ""
    return _text(body.get("content"))


def _refuse_large(size: int | None) -> None:
    """Refuse ``size`` when the provider already says the file is past
    :data:`_MAX_ATTACHMENT_BYTES`. Unknown size is decided while reading."""
    if size is not None and size > _MAX_ATTACHMENT_BYTES:
        raise MailAttachmentTooLarge("attachment exceeds the size the page will fetch")


def _decode_attachment(value: str) -> bytes:
    """``value`` decoded, refused when it cannot be or is past the cap.
    The length is checked before decoding so a huge string is not allocated
    as bytes first."""
    if len(value) > (_MAX_ATTACHMENT_BYTES // 3) * 4 + 8:
        raise MailAttachmentTooLarge("attachment exceeds the size the page will fetch")
    data = _base64(value, urlsafe=True)
    if not data:
        raise MailUnavailable("attachment is not base64")
    if len(data) > _MAX_ATTACHMENT_BYTES:
        raise MailAttachmentTooLarge("attachment exceeds the size the page will fetch")
    return data


async def _bytes_of(answer: dict[str, Any]) -> tuple[bytes, str]:
    """An attachment tool's bytes and the media type it names. Both
    providers' tools answer ``{"file": {"s3url", "mimetype", …}}``: a
    download URL for Composio's copy."""
    file = answer.get("file")
    file = file if isinstance(file, dict) else {}
    url = _text(file.get("s3url"))
    if not url:
        raise MailUnavailable("attachment answer has no file")
    mime_type = _text(file.get("mimetype")).split(";", 1)[0].strip().lower()
    async with httpx.AsyncClient(timeout=_ATTACHMENT_TIMEOUT) as http:
        return await _read_https(http, url), mime_type


async def _read_https(http: httpx.AsyncClient, url: str) -> bytes:
    """The file at ``url``, refused past :data:`_MAX_ATTACHMENT_BYTES`.
    Nothing but https: the address is the provider's, and a different
    scheme is not one this page follows."""
    if not url.startswith("https://"):
        raise MailUnavailable("attachment download is not https")
    try:
        async with http.stream("GET", url) as response:
            response.raise_for_status()
            declared = response.headers.get("content-length")
            if (
                isinstance(declared, str)
                and declared.isdigit()
                and int(declared) > _MAX_ATTACHMENT_BYTES
            ):
                raise MailAttachmentTooLarge("attachment exceeds the size the page will fetch")
            data = bytearray()
            async for chunk in response.aiter_bytes():
                data += chunk
                if len(data) > _MAX_ATTACHMENT_BYTES:
                    raise MailAttachmentTooLarge("attachment exceeds the size the page will fetch")
            return bytes(data)
    except httpx.HTTPError as error:
        raise MailUnavailable(f"attachment download: {type(error).__name__}") from error


async def _download(http: httpx.AsyncClient, url: str) -> bytes:
    """The file at ``url`` — Composio's storage — read no further than
    :data:`_MAX_IMAGE_BYTES` and one byte more; nothing for an answer
    that names no https URL."""
    if not url.startswith("https://"):
        return b""
    async with http.stream("GET", url) as response:
        response.raise_for_status()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            data += chunk
            if len(data) > _MAX_IMAGE_BYTES:
                break
        return bytes(data)


def _base64(value: str, *, urlsafe: bool = False) -> bytes:
    """``value`` decoded — Gmail's base64url drops its padding — or nothing
    for what is not base64."""
    padded = value + "=" * (-len(value) % 4)
    try:
        return base64.urlsafe_b64decode(padded) if urlsafe else base64.b64decode(padded)
    except binascii.Error:
        return b""


def _image_url(mime_type: str, data: bytes) -> str | None:
    """``data`` as a ``data:`` URL, if it is an image no larger than
    :data:`_MAX_IMAGE_BYTES`."""
    mime_type = mime_type.lower()
    if not mime_type.startswith("image/") or not data or len(data) > _MAX_IMAGE_BYTES:
        return None
    return f"data:{mime_type};base64,{base64.b64encode(data).decode('ascii')}"


def _call_failure(slug: str, error: Exception) -> MailServiceError:
    """Composio answered with an error, not a result: a refusal for the
    connected account is the grant's; anything else, unavailability."""
    refusal = refusal_slug(error) if isinstance(error, composio_client.ComposioError) else None
    detail = f"{slug}: {type(error).__name__} {refusal or ''}".rstrip()
    if refusal in LOST_CONNECTION_SLUGS:
        return MailAccessLost(detail)
    return MailUnavailable(detail)


def _provider_failure(slug: str, result: Mapping[str, Any], *, reading: bool) -> MailServiceError:
    """The tool ran and did not succeed. Gmail answers an id that is not one
    of its ids with 400, and Graph a malformed one likewise; to the page,
    both name no message, as a 404 does."""
    status = provider_status(result)
    detail = f"{slug}: provider HTTP {status}"
    if grant_refused(result):
        return MailAccessLost(detail)
    if reading and status in (400, 404):
        return MailMessageNotFound(detail)
    return MailUnavailable(detail)


def _records(data: dict[str, Any], key: str) -> list[dict[str, Any]]:
    """The listing under ``key``; a listing without one is no answer."""
    records = data.get(key)
    if not isinstance(records, list):
        raise MailUnavailable(f"no {key} in the answer")
    return [record for record in records if isinstance(record, dict)]


def _contact(line: str) -> MailContact | None:
    """``Name <address>`` as a contact, or None for an empty line."""
    name, address = parseaddr(line)
    return MailContact(name=name, address=address) if name or address else None


def _contacts(line: str) -> tuple[MailContact, ...]:
    """A comma-separated address line as contacts."""
    return tuple(
        MailContact(name=name, address=address)
        for name, address in getaddresses([line])
        if name or address
    )


def _recipient(value: Any) -> MailContact | None:
    """A Graph ``recipient`` as a contact."""
    email = value.get("emailAddress") if isinstance(value, dict) else None
    if not isinstance(email, dict):
        return None
    name, address = _text(email.get("name")), _text(email.get("address"))
    return MailContact(name=name, address=address) if name or address else None


def _recipients(value: Any) -> tuple[MailContact, ...]:
    return tuple(contact for item in _list(value) if (contact := _recipient(item)))


def _time(value: Any) -> datetime | None:
    """An ISO 8601 timestamp, or None for anything else."""
    try:
        return datetime.fromisoformat(_text(value))
    except ValueError:
        return None


# Composio passes each provider's records on as it received them, so any
# field may be missing or of another type: a listing keeps what is there
# rather than failing over one odd field.


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""
