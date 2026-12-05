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

from app.integrations.im.pieces import SentPieces
from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelError,
    ChannelUnavailable,
    Credential,
    InboundSink,
    OutboundMessage,
    Recipient,
)
from app.integrations.im.text import plain_text, split_text
from app.integrations.im.weixin import api, messages
from app.integrations.im.weixin.connect import BASE_URL, TOKEN

# The longest text sent as one message; a longer answer goes out as several.
_TEXT_MAX_CHARS = 4000


class WeixinChannel:
    """:class:`~app.integrations.im.protocol.ChatChannel` for one account."""

    def __init__(
        self,
        credential: Credential,
        cursor: str | None,
        sent: SentPieces | None = None,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._auth = api.BotAuth(token=credential[TOKEN], base_url=credential[BASE_URL])
        self._cursor = cursor or ""
        self._transport = transport
        self._http: httpx.AsyncClient | None = None
        self._sent = sent if sent is not None else SentPieces()

    async def run(self, sink: InboundSink) -> None:
        hold_seconds = api.LONG_POLL_SECONDS
        async with api.open_http(self._transport) as http:
            self._http = http
            try:
                while True:
                    updates = await self._poll(http, hold_seconds)
                    for inbound in messages.user_messages(updates):
                        await sink.receive(inbound)
                    if (cursor := updates.get("get_updates_buf")) and cursor != self._cursor:
                        self._cursor = str(cursor)
                        await sink.checkpoint(self._cursor)
                    hold_seconds = messages.hold_seconds(updates, hold_seconds)
            finally:
                self._http = None

    async def send(self, to: Recipient, message: OutboundMessage) -> None:
        async def send_one(index: int, piece: str) -> None:
            # Checked per piece: the feed may end between two of them, and
            # its client with it.
            http = self._http
            if http is None or http.is_closed:
                raise ChannelUnavailable("not connected")
            try:
                await api.send_text(
                    http,
                    self._auth,
                    to_user_id=to.chat_id,
                    context_token=to.reply_context or "",
                    client_id=_client_id(message.idempotency_key, index),
                    text=piece,
                )
            except (api.WeixinRefused, httpx.HTTPError) as failure:
                raise _channel_error("send", failure) from None

        pieces = split_text(plain_text(message.markdown), _TEXT_MAX_CHARS)
        await self._sent.send(message.idempotency_key, pieces, send_one)

    async def _poll(self, http: httpx.AsyncClient, hold_seconds: float) -> dict:
        try:
            return await api.get_updates(http, self._auth, self._cursor, hold_seconds=hold_seconds)
        except (api.WeixinRefused, httpx.HTTPError) as failure:
            raise _channel_error("poll", failure) from None


def _channel_error(call: str, failure: Exception) -> ChannelError:
    """A failed call as the protocol's error: an expired session needs the
    user to connect again; anything else may work later."""
    if isinstance(failure, api.WeixinRefused) and failure.code == api.SESSION_EXPIRED:
        return ChannelAuthExpired(str(failure))
    return ChannelUnavailable(f"{call}: {failure!r}")


def _client_id(idempotency_key: str, index: int) -> str:
    """WeChat's per-message client id, in the shape its clients send, and
    the same for every attempt at the same piece."""
    return "wx-" + hashlib.sha256(f"{idempotency_key}-{index}".encode()).hexdigest()[:16]
