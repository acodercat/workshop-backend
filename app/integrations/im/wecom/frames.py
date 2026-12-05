"""WeCom's long-connection frames: built for sending, and read into what
the channel acts on.

Every frame is a JSON object. One we send carries a ``cmd``, a
``headers.req_id`` we choose, and a ``body``; WeCom answers it with a frame
that has the same ``req_id``, an ``errcode`` and no ``cmd``. One WeCom
sends unprompted carries a ``cmd`` of its own.

Pure functions: no connection, no clock.
"""

import json
from dataclasses import dataclass
from typing import Any

from app.integrations.im.payload import as_int, as_object, as_objects
from app.integrations.im.protocol import InboundMessage

_SUBSCRIBE = "aibot_subscribe"
_PING = "ping"
_SEND = "aibot_send_msg"
_MESSAGE = "aibot_msg_callback"
_EVENT = "aibot_event_callback"

# WeCom's word for a one-to-one chat, on a message and on a send.
_SINGLE_CHAT = "single"
_SEND_TO_SINGLE_CHAT = 1

# WeCom's limit on one Markdown message, in UTF-8 bytes.
MARKDOWN_MAX_BYTES = 20480


@dataclass(frozen=True)
class Response:
    """WeCom's answer to a frame we sent."""

    req_id: str
    errcode: int
    errmsg: str

    @property
    def ok(self) -> bool:
        return self.errcode == 0


@dataclass(frozen=True)
class Superseded:
    """WeCom is closing this connection: the bot subscribed again
    elsewhere."""


def subscribe(req_id: str, bot_id: str, secret: str) -> str:
    """The frame that authenticates a new connection as the bot."""
    return _frame(_SUBSCRIBE, req_id, {"bot_id": bot_id, "secret": secret})


def ping(req_id: str) -> str:
    return json.dumps({"cmd": _PING, "headers": {"req_id": req_id}})


def send_markdown(req_id: str, user_id: str, markdown: str) -> str:
    """A Markdown message to the bot's one-to-one chat with ``user_id``.
    WeCom allows it once that user has messaged the bot."""
    return _frame(
        _SEND,
        req_id,
        {
            "chatid": user_id,
            "chat_type": _SEND_TO_SINGLE_CHAT,
            "msgtype": "markdown",
            "markdown": {"content": markdown},
        },
    )


def _frame(cmd: str, req_id: str, body: dict[str, Any]) -> str:
    return json.dumps({"cmd": cmd, "headers": {"req_id": req_id}, "body": body})


def read(raw: str | bytes) -> InboundMessage | Response | Superseded | None:
    """What a frame from WeCom is, or ``None`` for one the channel has no
    use for — an event we do not act on, or something that is not a frame
    at all."""
    try:
        frame = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(frame, dict):
        return None
    req_id = str(as_object(frame.get("headers")).get("req_id") or "")
    body = as_object(frame.get("body"))
    cmd = frame.get("cmd")
    if cmd == _MESSAGE:
        return _message(body)
    if cmd == _EVENT:
        event_type = as_object(body.get("event")).get("eventtype")
        return Superseded() if event_type == "disconnected_event" else None
    if cmd is None and (errcode := as_int(frame.get("errcode"))) is not None:
        return Response(req_id, errcode, str(frame.get("errmsg") or ""))
    return None


def _message(body: dict[str, Any]) -> InboundMessage | None:
    message_id = body.get("msgid")
    sender_id = as_object(body.get("from")).get("userid")
    if not message_id or not sender_id:
        return None
    direct = body.get("chattype") == _SINGLE_CHAT
    return InboundMessage(
        message_id=str(message_id),
        # A one-to-one chat has no id of its own: WeCom addresses it by the
        # user, on the way in and on the way out.
        chat_id=str(sender_id if direct else body.get("chatid") or ""),
        sender_id=str(sender_id),
        direct=direct,
        text=_text(body),
        # Replies go out as messages of their own (``aibot_send_msg``),
        # which want no token from the message they answer.
        reply_context=None,
    )


def _text(body: dict[str, Any]) -> str:
    """The words of a message: typed, dictated (WeCom transcribes voice),
    or the text parts of a mixed one. Empty for a message with none."""
    match body.get("msgtype"):
        case "text":
            return str(as_object(body.get("text")).get("content") or "")
        case "voice":
            return str(as_object(body.get("voice")).get("content") or "")
        case "mixed":
            items = as_objects(as_object(body.get("mixed")).get("msg_item"))
            return "\n".join(
                str(as_object(item.get("text")).get("content") or "")
                for item in items
                if item.get("msgtype") == "text"
            )
    return ""
