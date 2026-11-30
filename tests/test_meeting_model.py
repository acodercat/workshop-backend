"""The system model's streamed answer: text as it is written, and an
answer that did not finish refused at its end, not shown as minutes."""

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from app.errors import MeetingModelUnavailableError
from app.services.meeting import model


def _chunk(content: str | None, finish_reason: str | None = None) -> Any:
    delta = SimpleNamespace(content=content)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])


def _answering(monkeypatch, *chunks: Any) -> None:
    async def stream() -> AsyncIterator[Any]:
        for chunk in chunks:
            yield chunk

    async def create(**_: Any) -> AsyncIterator[Any]:
        return stream()

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(model, "_client", lambda: client)


async def _streamed() -> list[str]:
    return [
        piece async for piece in model.stream_completion("m", instructions="write", material={})
    ]


async def test_the_answer_is_yielded_as_it_is_written(monkeypatch) -> None:
    _answering(monkeypatch, _chunk("會"), _chunk("議"), _chunk(None, "stop"))

    assert await _streamed() == ["會", "議"]


async def test_an_answer_cut_by_length_is_refused(monkeypatch) -> None:
    _answering(monkeypatch, _chunk("會"), _chunk(None, "length"))

    with pytest.raises(MeetingModelUnavailableError):
        await _streamed()


async def test_an_empty_answer_is_refused(monkeypatch) -> None:
    _answering(monkeypatch, _chunk("  "), _chunk(None, "stop"))

    with pytest.raises(MeetingModelUnavailableError):
        await _streamed()
