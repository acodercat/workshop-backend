"""The system model, for the meeting features that use it.

One completion shape for all of them: a system instruction, and the
material as a JSON document in the user turn — so a transcript is never
mistaken for instructions, which every prompt also says.
"""

import json
import logging
from collections.abc import AsyncGenerator
from functools import cache
from typing import Any

from openai import AsyncOpenAI, OpenAIError
from openai.types.chat import ChatCompletionMessageParam

from app.errors import MeetingModelUnavailableError
from app.schemas.meeting import MinutesLanguage
from config import settings

logger = logging.getLogger(__name__)


_TEMPERATURE = 0.2

_LANGUAGE_NAMES: dict[MinutesLanguage, str] = {
    "tc": "Traditional Chinese",
    "sc": "Simplified Chinese",
    "en": "English",
}


def language_name(language: MinutesLanguage) -> str:
    """``language`` as a prompt names it."""
    return _LANGUAGE_NAMES[language]


def _extra_body() -> dict[str, Any]:
    """What the meeting endpoint takes beyond the OpenAI shape: the
    backend's own, unless meetings have an endpoint of their own."""
    if settings.meeting_llm_base_url:
        return settings.meeting_llm_extra_body
    return settings.llm_extra_body


@cache
def _client() -> AsyncOpenAI:
    return AsyncOpenAI(
        base_url=settings.meeting_llm_base_url or settings.llm_base_url,
        api_key=settings.meeting_llm_api_key or settings.llm_api_key,
        timeout=settings.meeting_llm_timeout_seconds,
        # A completion either finishes inside the timeout or is not worth
        # waiting for twice: the user is watching a spinner.
        max_retries=0,
    )


def _messages(instructions: str, material: dict[str, Any]) -> list[ChatCompletionMessageParam]:
    """The instruction as the system turn; the material as a JSON document
    in the user turn."""
    return [
        {"role": "system", "content": instructions},
        {"role": "user", "content": json.dumps(material, ensure_ascii=False)},
    ]


async def complete(model: str, *, instructions: str, material: dict[str, Any]) -> str:
    """Run one completion over ``material`` with ``model`` (the deployment's
    choice, :func:`app.services.meeting.settings.read`). Only a finished
    answer counts: one cut short by length would be presented as whole
    minutes."""
    try:
        response = await _client().chat.completions.create(
            model=model,
            temperature=_TEMPERATURE,
            messages=_messages(instructions, material),
            extra_body=_extra_body(),
        )
    except OpenAIError as exc:
        logger.warning("meeting model %s failed: %s", model, type(exc).__name__)
        raise MeetingModelUnavailableError("The model did not answer.") from exc
    choice = response.choices[0] if response.choices else None
    content = (choice.message.content or "").strip() if choice else ""
    if choice is None or choice.finish_reason != "stop" or not content:
        raise MeetingModelUnavailableError("The model's answer was incomplete.")
    return content


async def stream_completion(
    model: str, *, instructions: str, material: dict[str, Any]
) -> AsyncGenerator[str, None]:
    """:func:`complete`, yielding the answer as it is written. Whether it
    was finished is known only at the end, and judged as :func:`complete`
    judges it — after the last piece."""
    wrote = False
    finish_reason: str | None = None
    try:
        stream = await _client().chat.completions.create(
            model=model,
            temperature=_TEMPERATURE,
            messages=_messages(instructions, material),
            stream=True,
            extra_body=_extra_body(),
        )
        # Closed when the reader stops early too, so the model stops writing
        # and the connection goes back to the pool.
        async with stream:
            async for chunk in stream:
                choice = chunk.choices[0] if chunk.choices else None
                if choice is None:
                    continue
                if choice.delta.content:
                    wrote = wrote or bool(choice.delta.content.strip())
                    yield choice.delta.content
                finish_reason = choice.finish_reason or finish_reason
    except OpenAIError as exc:
        logger.warning("meeting model %s failed: %s", model, type(exc).__name__)
        raise MeetingModelUnavailableError("The model did not answer.") from exc
    if finish_reason != "stop" or not wrote:
        raise MeetingModelUnavailableError("The model's answer was incomplete.")
