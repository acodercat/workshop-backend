"""One WeChat account's feed and its way out.

Receiving is a long poll: each request carries the cursor of the last, and
WeChat holds it until there is something to say. The messages of a poll are
handed to the sink and *then* the cursor is checkpointed — so a crash
between the two repeats them, which the application drops, rather than
losing them.

Sending needs the ``context_token`` WeChat gave with the user's latest
message — the protocol's ``reply_context``. The bot can only answer a user
who has written to it. WeChat shows text only, so Markdown is flattened.
"""

import hashlib

import httpx

from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelRejected,
    ChannelUnavailable,
    Credential,
    InboundMessage,
    InboundSink,
    OutboundMessage,
    Recipient,
)
from app.integrations.im.text import plain_text, split_text
from app.integrations.im.weixin import api
from app.integrations.im.weixin.connect import BASE_URL, TOKEN

# The longest text sent as one message; a longer answer goes out as several.
_TEXT_MAX_CHARS = 4000


class WeixinChannel:
    """:class:`~app.integrations.im.protocol.ChatChannel` for one account."""

    def __init__(
        self,
        credential: Credential,
        cursor: str | None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._auth = api.BotAuth(token=credential[TOKEN], base_url=credential[BASE_URL])
        self._cursor = cursor or ""
        self._transport = transport
        self._http: httpx.AsyncClient | None = None

    async def run(self, sink: InboundSink) -> None:
        hold_seconds = api.LONG_POLL_SECONDS
        async with api.open_http(self._transport) as http:
            self._http = http
            try:
                while True:
                    updates = await self._poll(http, hold_seconds)
                    for message in updates.get("msgs") or []:
                        if (inbound := _inbound(message)) is not None:
                            await sink.receive(inbound)
                    if (cursor := updates.get("get_updates_buf")) and cursor != self._cursor:
                        self._cursor = str(cursor)
                        await sink.checkpoint(self._cursor)
                    if held_ms := updates.get("longpolling_timeout_ms"):
                        hold_seconds = int(held_ms) / 1000
            finally:
                self._http = None

    async def send(self, to: Recipient, message: OutboundMessage) -> None:
        http = self._http
        if http is None:
            raise ChannelUnavailable("not connected")
        pieces = split_text(plain_text(message.markdown), _TEXT_MAX_CHARS)
        for index, piece in enumerate(pieces):
            try:
                await api.send_text(
                    http,
                    self._auth,
                    to_user_id=to.chat_id,
                    context_token=to.reply_context or "",
                    client_id=_client_id(message.idempotency_key, index),
                    text=piece,
                )
            except api.WeixinRefused as refusal:
                if refusal.code == api.SESSION_EXPIRED:
                    raise ChannelAuthExpired(str(refusal)) from None
                raise ChannelRejected(str(refusal)) from None
            except httpx.HTTPError as failure:
                raise ChannelUnavailable(f"send: {failure!r}") from None

    async def _poll(self, http: httpx.AsyncClient, hold_seconds: float) -> dict:
        try:
            return await api.get_updates(http, self._auth, self._cursor, hold_seconds=hold_seconds)
        except api.WeixinRefused as refusal:
            if refusal.code == api.SESSION_EXPIRED:
                raise ChannelAuthExpired(str(refusal)) from None
            raise ChannelUnavailable(str(refusal)) from None
        except httpx.HTTPError as failure:
            raise ChannelUnavailable(f"poll: {failure!r}") from None


def _inbound(message: dict) -> InboundMessage | None:
    """A polled message as the protocol's, or ``None`` for one that is not
    a user's — the feed also carries the bot's own."""
    sender_id = message.get("from_user_id")
    message_id = message.get("message_id")
    if message.get("message_type") != api.USER_MESSAGE or not sender_id or not message_id:
        return None
    return InboundMessage(
        message_id=str(message_id),
        # The bot's chat with a user has no id but the user's.
        chat_id=str(sender_id),
        sender_id=str(sender_id),
        direct=not message.get("group_id"),
        text=api.message_text(message),
        reply_context=str(message["context_token"]) if message.get("context_token") else None,
    )


def _client_id(idempotency_key: str, index: int) -> str:
    """WeChat's per-message client id, in the shape its clients send, and
    the same for every attempt at the same piece."""
    return "wx-" + hashlib.sha256(f"{idempotency_key}-{index}".encode()).hexdigest()[:16]
