"""One linked WhatsApp account's feed and its way out.

The bridge holds the account's connection to WhatsApp; this channel holds a
WebSocket to the bridge, on which the session's events arrive. Messages are
sent by an HTTP call to the bridge, so nothing sent waits on the socket,
and each arriving message is handed to the sink before the next event is
read.

The account is known only while its session works. Until then no message
can be told to be the user's own, and none is sent: the channel writes only
into the account's own chat.

How the session stands decides how the channel ends: unlinked from the
phone, the account must be linked again; replaced by another connection,
this one stands down; anything else may pass.
"""

from websockets.asyncio.client import connect
from websockets.exceptions import WebSocketException

from app.integrations.im.pieces import SentPieces
from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelSuperseded,
    ChannelUnavailable,
    Credential,
    InboundMessage,
    InboundSink,
    OutboundMessage,
    Recipient,
)
from app.integrations.im.text import plain_text, split_text
from app.integrations.im.whatsapp.bridge import Bridge, BridgeError, SessionStatus
from app.integrations.im.whatsapp.connect import SESSION
from app.integrations.im.whatsapp.events import Account, SessionState, read, state_of

# The longest text sent as one message; a longer answer goes out as several.
_TEXT_MAX_CHARS = 4000

# Why the bridge says a session failed, where that decides what to do next.
_UNLINKED = "LoggedOut"
_REPLACED = "StreamReplaced"

_DOWN = (SessionStatus.STOPPED, SessionStatus.FAILED)


class WhatsappChannel:
    """:class:`~app.integrations.im.protocol.ChatChannel` for one account."""

    def __init__(
        self, bridge: Bridge, credential: Credential, sent: SentPieces | None = None
    ) -> None:
        self._bridge = bridge
        self._session = credential[SESSION]
        self._account: Account | None = None
        self._sent = sent if sent is not None else SentPieces()

    async def run(self, sink: InboundSink) -> None:
        try:
            # Listening before the session is asked after, so no change of
            # its state falls between the two. No proxy: the bridge is our
            # own service, whatever the environment says about reaching the
            # internet.
            async with connect(self._bridge.events_url(self._session), proxy=None) as events:
                await self._resume()
                async for raw in events:
                    match read(raw, self._account):
                        case InboundMessage() as message:
                            await sink.receive(message)
                        case SessionState() as state:
                            self._follow(state)
        except (WebSocketException, OSError, BridgeError) as failure:
            # Redacted: a WebSocket error may quote the address, key and all.
            raise ChannelUnavailable(
                f"the bridge is out of reach: {self._bridge.redact(repr(failure))}"
            ) from None
        finally:
            self._account = None
        raise ChannelUnavailable("the bridge closed the connection")

    async def send(self, to: Recipient, message: OutboundMessage) -> None:
        if self._account is None:
            raise ChannelUnavailable("not connected")
        if to.chat_id not in self._account.ids:
            # Never into anyone else's conversation, whatever asked for it.
            raise ChannelUnavailable("not the account's own chat")

        async def send_one(_index: int, piece: str) -> None:
            try:
                await self._bridge.send_text(self._session, to.chat_id, piece)
            except BridgeError as failure:
                raise ChannelUnavailable(f"send: {failure}") from None

        # The bridge dedupes nothing: what was delivered is skipped here.
        pieces = split_text(plain_text(message.markdown), _TEXT_MAX_CHARS)
        await self._sent.send(message.idempotency_key, pieces, send_one)

    async def _resume(self) -> None:
        """Take up the session where it stands, bringing it up if it is
        down. One that failed stays failed until it is restarted; what the
        restart comes to arrives as events."""
        session = await self._bridge.session(self._session)
        if session is None:
            # The bridge has lost it, keys and all.
            raise ChannelAuthExpired("the bridge has no such session")
        state = state_of(session)
        if state.status in _DOWN:
            await self._bridge.restart_session(self._session)
        else:
            self._follow(state)

    def _follow(self, state: SessionState) -> None:
        """Act on where the session stands: know the account while it
        works, and end the channel when it cannot go on."""
        working = state.status == SessionStatus.WORKING
        self._account = state.account if working else None
        if working and state.account is None:
            # Nothing more would arrive to say who: start over.
            raise ChannelUnavailable("the session works, but as no account")
        if state.status == SessionStatus.SCAN_QR_CODE or state.reason == _UNLINKED:
            # It wants linking again: the phone let this device go.
            raise ChannelAuthExpired(f"unlinked: {state.status} {state.reason}")
        if state.reason == _REPLACED:
            raise ChannelSuperseded("another connection took the account's place")
        if state.status == SessionStatus.FAILED:
            raise ChannelUnavailable(f"the session failed: {state.reason}")
