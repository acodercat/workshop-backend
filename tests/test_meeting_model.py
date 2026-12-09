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


class _Stream:
    """The model's answer as the OpenAI client streams it: iterated, and
    closed as a context manager."""

    def __init__(self, chunks: tuple[Any, ...]) -> None:
        self.chunks = chunks
        self.closed = False
        # What the client was asked for.
        self.request: dict[str, Any] = {}

    async def __aenter__(self) -> "_Stream":
        return self

    async def __aexit__(self, *_: Any) -> None:
        self.closed = True

    async def __aiter__(self) -> AsyncIterator[Any]:
        for chunk in self.chunks:
            yield chunk


def _answering(monkeypatch, *chunks: Any) -> _Stream:
    stream = _Stream(chunks)

    async def create(**request: Any) -> _Stream:
        stream.request = request
        return stream

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(model, "_client", lambda: client)
    return stream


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


async def test_a_reader_stopping_early_closes_the_models_stream(monkeypatch) -> None:
    # Stopping a draft must stop the model writing, not leave it to the GC.
    stream = _answering(monkeypatch, _chunk("會"), _chunk("議"), _chunk(None, "stop"))
    pieces = model.stream_completion("m", instructions="write", material={})

    assert await anext(pieces) == "會"
    await pieces.aclose()

    assert stream.closed


async def test_the_request_carries_the_configured_extra_fields(monkeypatch) -> None:
    thinking_off = {"chat_template_kwargs": {"thinking": False}}
    monkeypatch.setattr(model.settings, "meeting_llm_base_url", "")
    monkeypatch.setattr(model.settings, "llm_extra_body", thinking_off)
    stream = _answering(monkeypatch, _chunk("會議", "stop"))

    await _streamed()

    assert stream.request["extra_body"] == thinking_off


async def test_a_meeting_endpoint_of_its_own_takes_its_own_extra_fields(monkeypatch) -> None:
    # The backend's fields are for its endpoint; another may refuse them.
    monkeypatch.setattr(model.settings, "meeting_llm_base_url", "https://meeting.example/v1")
    monkeypatch.setattr(model.settings, "llm_extra_body", {"chat_template_kwargs": {}})
    monkeypatch.setattr(model.settings, "meeting_llm_extra_body", {"top_k": 20})
    stream = _answering(monkeypatch, _chunk("會議", "stop"))

    await _streamed()

    assert stream.request["extra_body"] == {"top_k": 20}
