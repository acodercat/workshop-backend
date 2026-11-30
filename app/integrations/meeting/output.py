"""Reading the text Meeting streams back from its generation endpoints.

``reload_overview``, ``translate`` and ``translate_overview`` answer either
with one JSON object or with server-sent events. Either way the reader
assembles the text, and tells three outcomes apart that callers treat
differently:

- a complete answer — returned, trimmed;
- an incomplete or empty one — :class:`OutputIncomplete` / :class:`OutputEmpty`.
  Meeting sometimes stores a complete overview even when its stream ends
  early, so callers that can re-read the stored result do;
- a refusal — :class:`OutputFailed` with a reason, or
  :class:`~.transport.MeetingDenied` when the payload says the session is
  not signed in.

A port of the reader in Meeting's own web client, which is the only
description of this protocol there is; its quirks are kept on purpose and
called out where they appear.
"""

import json
from collections.abc import AsyncGenerator
from contextlib import aclosing
from typing import Any

import httpx

from app.integrations.meeting.records import coalesce, row_of
from app.integrations.meeting.transport import (
    DENIED_CODES,
    OK_CODES,
    MeetingDenied,
    raise_for_http,
)

_REASONS: frozenset[str] = frozenset(
    {"truncated", "incomplete", "empty", "language", "unavailable", "format", "timeout"}
)
# Events whose ``data`` carries text.
_TEXT_EVENTS = frozenset({"", "message", "APPEND", "append", "FINISH", "DONE"})
_FINAL_EVENTS = frozenset({"FINISH", "DONE", "CANCEL"})


class OutputError(Exception):
    """Base for a stream that did not yield a usable answer."""


class OutputFailed(OutputError):
    """Meeting reported a failure, or sent something unreadable."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class OutputIncomplete(OutputError):
    """The stream ended without saying it was done, or said the answer was
    cut short for a reason other than length."""


class OutputEmpty(OutputError):
    """The stream completed with no text in it."""


def _code(value: Any) -> str | None:
    return None if value is None else str(value)


def _assert_authorized(value: Any) -> None:
    """Raise if ``value`` — or anything it nests under ``data`` / ``error`` —
    carries a not-signed-in code."""
    if not isinstance(value, dict):
        return
    if _code(value.get("code")) in DENIED_CODES:
        raise MeetingDenied
    if value.get("data") is not None:
        _assert_authorized(value["data"])
    if isinstance(value.get("error"), dict):
        _assert_authorized(value["error"])


class _Assembler:
    def __init__(self) -> None:
        self.text = ""
        self.completed = False

    def consume(self, value: Any, *, final: bool = False) -> None:
        if not isinstance(value, dict):
            return
        _assert_authorized(value)
        for layer in (value, row_of(value.get("data")) or value):
            code = _code(layer.get("code"))
            if layer.get("error") or (code is not None and code not in OK_CODES):
                raise OutputFailed("unavailable")
        payload = row_of(value.get("data")) or value
        choices = payload.get("choices")
        choice = row_of(choices[0]) if isinstance(choices, list) and choices else {}
        for reason in (
            choice.get("finish_reason"),
            payload.get("finish_reason"),
            value.get("finish_reason"),
        ):
            # Meeting sends ``""`` on every chunk until the last: not a
            # reason, just not finished yet.
            if not reason:
                continue
            if reason in ("length", "max-tokens"):
                raise OutputFailed("truncated")
            if reason != "stop":
                raise OutputIncomplete
        delta = row_of(choice.get("delta"))
        message_event = row_of(delta.get("message_event"))
        chunk = coalesce(
            payload.get("answer"),
            delta.get("content"),
            row_of(choice.get("message")).get("content"),
            message_event.get("answer") if message_event.get("event") == "overview" else None,
            payload.get("text"),
            payload.get("content"),
        )
        # FINISH repeats the complete answer after the APPEND events, so it
        # only counts when nothing came before it.
        if isinstance(chunk, str) and chunk and (not final or not self.text):
            self.text += chunk

    def feed(self, block: str) -> str:
        """Consume one SSE block; return the text it added."""
        shown = len(self.text)
        self._consume_block(block)
        return self.text[shown:]

    def _consume_block(self, block: str) -> None:
        lines = block.splitlines()
        event = next((line[6:].strip() for line in lines if line.startswith("event:")), "")
        raw = "\n".join(line[5:].lstrip() for line in lines if line.startswith("data:"))
        if event == "FALLBACK":
            return
        if event.upper() == "ERROR":
            try:
                value = json.loads(raw)
            except ValueError:
                value = None
            _assert_authorized(value)
            reason = row_of(value).get("reason")
            raise OutputFailed(
                reason if isinstance(reason, str) and reason in _REASONS else "unavailable"
            )
        if event.upper() == "CANCEL":
            raise OutputFailed("cancelled")
        final = event in _FINAL_EVENTS
        if final or raw == "[DONE]":
            self.completed = True
        if not raw or raw == "[DONE]":
            return
        try:
            value = json.loads(raw)
        except ValueError as exc:
            raise OutputFailed("format") from exc
        if event in _TEXT_EVENTS:
            self.consume(value, final=final)


async def stream_output(response: httpx.Response) -> AsyncGenerator[str, None]:
    """Read a generation response, yielding its text as it arrives.

    Each yield is what the latest event added. The end is judged as
    :func:`read_output` judges it — after the last piece, so a caller that
    showed the pieces learns only then whether they made a whole answer.
    """
    raise_for_http(response)
    assembler = _Assembler()
    if "application/json" in response.headers.get("content-type", ""):
        await response.aread()
        try:
            value = response.json()
        except ValueError as exc:
            raise OutputFailed("format") from exc
        assembler.consume(value)
        if assembler.text:
            yield assembler.text
    else:
        async with aclosing(_sse_blocks(response)) as blocks:
            async for block in blocks:
                if added := assembler.feed(block):
                    yield added
                if assembler.completed:
                    break
        if not assembler.completed:
            raise OutputIncomplete
    if not assembler.text.strip():
        raise OutputEmpty


async def _sse_blocks(response: httpx.Response) -> AsyncGenerator[str, None]:
    """The response's server-sent event blocks, as they arrive: split at
    blank lines, with the last one yielded even if no blank line ends it."""
    pending = ""
    async for piece in response.aiter_text():
        pending += piece.replace("\r\n", "\n")
        *blocks, pending = pending.split("\n\n")
        for block in blocks:
            yield block
    if pending.strip():
        yield pending


async def read_output(response: httpx.Response) -> str:
    """Read a generation response to the end; return its text, trimmed."""
    return "".join([piece async for piece in stream_output(response)]).strip()
