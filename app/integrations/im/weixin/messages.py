"""What a poll of the feed brings: the users' messages in it, and how long
WeChat says it will hold the next poll.

Pure functions over WeChat's JSON, which nothing checks before us: an item
that is not what a message looks like is skipped, never raised on (see
:mod:`app.integrations.im.payload`).
"""

from typing import Any

from app.integrations.im.payload import as_int, as_object, as_objects
from app.integrations.im.protocol import InboundMessage
from app.integrations.im.weixin.api import TEXT_ITEM, USER_MESSAGE, VOICE_ITEM


def user_messages(updates: dict[str, Any]) -> list[InboundMessage]:
    """The users' messages in a poll's answer, in order. The feed also
    carries the bot's own, and may carry things that are not messages."""
    return [
        inbound
        for message in as_objects(updates.get("msgs"))
        if (inbound := _inbound(message)) is not None
    ]


def hold_seconds(updates: dict[str, Any], current: float) -> float:
    """How long the next poll is held: what WeChat said in this answer, or
    ``current`` if it said nothing usable."""
    held_ms = as_int(updates.get("longpolling_timeout_ms"))
    return held_ms / 1000 if held_ms is not None and held_ms > 0 else current


def _inbound(message: dict[str, Any]) -> InboundMessage | None:
    sender_id = message.get("from_user_id")
    message_id = message.get("message_id")
    if as_int(message.get("message_type")) != USER_MESSAGE or not sender_id or not message_id:
        return None
    context_token = message.get("context_token")
    return InboundMessage(
        message_id=str(message_id),
        # The bot's chat with a user has no id but the user's.
        chat_id=str(sender_id),
        sender_id=str(sender_id),
        direct=not message.get("group_id"),
        text=message_text(message),
        reply_context=str(context_token) if context_token else None,
    )


def message_text(message: dict[str, Any]) -> str:
    """The words of a message: its text items, or the transcript of a voice
    message that has none."""
    items = as_objects(message.get("item_list"))
    typed = _texts(items, TEXT_ITEM, "text_item")
    return typed or _texts(items, VOICE_ITEM, "voice_item")


def _texts(items: list[dict[str, Any]], kind: int, field: str) -> str:
    parts = (
        str(as_object(item.get(field)).get("text") or "")
        for item in items
        if as_int(item.get("type")) == kind
    )
    return "\n".join(part for part in parts if part)
