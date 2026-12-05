"""One WeCom bot's long connection: subscribe, keep alive, receive, send.

The connection is a WebSocket the bot opens to WeCom. Three things run on
it for as long as it lasts:

- the *reader* takes every frame WeCom sends. An answer to a frame of ours
  is matched to whoever is waiting on it; a message is put on a queue; the
  notice that the bot subscribed elsewhere ends the connection.
- the *consumer* hands queued messages to the sink, one at a time. Apart
  from the reader on purpose: taking a message may send a reply, and that
  reply's answer can only arrive if the reader is free to read it. It
  outlives the connection: a message WeCom has delivered is taken even when
  the connection drops right after, since nothing says WeCom delivers it
  again.
- the *heartbeat* pings every half minute; WeCom drops a silent connection,
  and a ping that goes unanswered tells us the connection is already dead.

WeCom allows a bot one connection. A second subscription closes the first,
which is told so and raises :class:`ChannelSuperseded`.
"""

import asyncio
import logging
import uuid

from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import WebSocketException

from app.integrations.im.pieces import SentPieces
from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelError,
    ChannelSuperseded,
    ChannelUnavailable,
    Credential,
    InboundMessage,
    InboundSink,
    OutboundMessage,
    Recipient,
)
from app.integrations.im.text import split_text, utf8_size
from app.integrations.im.wecom import frames
from app.integrations.im.wecom.connect import BOT_ID, SECRET

logger = logging.getLogger(__name__)

WECOM_URL = "wss://openws.work.weixin.qq.com"

# WeCom recommends this interval.
_PING_SECONDS = 30.0
# How long WeCom may take to answer a frame before the connection is
# taken for dead.
_ANSWER_SECONDS = 10.0

# The errcodes WeCom answers a subscription with when it is busy rather than
# refusing the bot's credential. WeCom publishes no list; these are the
# platform-wide "system busy" and rate-limit codes.
_BUSY_ERRCODES = frozenset({-1, 45009})


class WecomChannel:
    """:class:`~app.integrations.im.protocol.ChatChannel` for one bot."""

    def __init__(
        self,
        credential: Credential,
        sent: SentPieces | None = None,
        *,
        url: str = WECOM_URL,
        ping_seconds: float = _PING_SECONDS,
        answer_seconds: float = _ANSWER_SECONDS,
    ) -> None:
        self._credential = credential
        self._url = url
        self._ping_seconds = ping_seconds
        self._answer_seconds = answer_seconds
        self._socket: ClientConnection | None = None
        self._sent = sent if sent is not None else SentPieces()
        # Whether WeCom took the subscription: until it has, a frame sent on
        # the socket goes out as no bot.
        self._subscribed = False
        # Who is waiting on WeCom's answer to which frame, by ``req_id``.
        self._waiting: dict[str, asyncio.Future[frames.Response]] = {}

    async def run(self, sink: InboundSink) -> None:
        arrived: asyncio.Queue[InboundMessage | None] = asyncio.Queue()
        consumer = asyncio.create_task(_consume(arrived, sink))
        try:
            await self._connect(arrived)
        finally:
            # Whatever ended the connection, what arrived on it is taken
            # before the channel is done.
            arrived.put_nowait(_END)
            await consumer

    async def _connect(self, arrived: asyncio.Queue[InboundMessage | None]) -> None:
        try:
            async with connect(self._url) as socket:
                self._socket = socket
                async with asyncio.TaskGroup() as tasks:
                    tasks.create_task(self._read(socket, arrived))
                    # Subscribed before the first ping, on the connection
                    # the reader is already reading answers from.
                    await self._subscribe()
                    self._subscribed = True
                    tasks.create_task(self._heartbeat())
        except BaseExceptionGroup as ended:
            # The task group reports why the connection ended as a group;
            # the protocol's callers act on the one reason.
            raise _reason(ended) from None
        except (WebSocketException, OSError) as failure:
            raise ChannelUnavailable(f"could not connect: {failure!r}") from None
        finally:
            self._socket = None
            self._subscribed = False
            for waiter in self._waiting.values():
                if not waiter.done():
                    waiter.set_exception(ChannelUnavailable("the connection ended"))

    async def send(self, to: Recipient, message: OutboundMessage) -> None:
        if not self._subscribed:
            raise ChannelUnavailable("not subscribed yet")

        async def send_one(index: int, piece: str) -> None:
            req_id = f"{message.idempotency_key}-{index}"
            answer = await self._ask(req_id, frames.send_markdown(req_id, to.chat_id, piece))
            if not answer.ok:
                raise ChannelUnavailable(f"send: {answer.errcode} {answer.errmsg}")

        pieces = split_text(message.markdown, frames.MARKDOWN_MAX_BYTES, size=utf8_size)
        await self._sent.send(message.idempotency_key, pieces, send_one)

    async def _subscribe(self) -> None:
        req_id = uuid.uuid4().hex
        answer = await self._ask(
            req_id,
            frames.subscribe(req_id, self._credential[BOT_ID], self._credential[SECRET]),
        )
        if answer.ok:
            return
        if answer.errcode in _BUSY_ERRCODES:
            raise ChannelUnavailable(f"subscribe: {answer.errcode} {answer.errmsg}")
        # WeCom would not take the bot's id and secret.
        raise ChannelAuthExpired(f"subscribe: {answer.errcode} {answer.errmsg}")

    async def _heartbeat(self) -> None:
        while True:
            await asyncio.sleep(self._ping_seconds)
            req_id = uuid.uuid4().hex
            await self._ask(req_id, frames.ping(req_id))

    async def _ask(self, req_id: str, frame: str) -> frames.Response:
        """Send a frame and wait for WeCom's answer to it. No answer in
        time means the connection is dead, whatever the socket says."""
        socket = self._socket
        if socket is None:
            raise ChannelUnavailable("not connected")
        answer: asyncio.Future[frames.Response] = asyncio.get_running_loop().create_future()
        self._waiting[req_id] = answer
        try:
            await socket.send(frame)
            async with asyncio.timeout(self._answer_seconds):
                return await answer
        except (WebSocketException, OSError, TimeoutError) as failure:
            raise ChannelUnavailable(f"no answer from WeCom: {failure!r}") from None
        finally:
            self._waiting.pop(req_id, None)

    async def _read(
        self, socket: ClientConnection, arrived: asyncio.Queue[InboundMessage | None]
    ) -> None:
        async for raw in socket:
            match frames.read(raw):
                case frames.Response() as answer:
                    waiter = self._waiting.get(answer.req_id)
                    if waiter is not None and not waiter.done():
                        waiter.set_result(answer)
                case InboundMessage() as message:
                    arrived.put_nowait(message)
                case frames.Superseded():
                    raise ChannelSuperseded("the bot subscribed on another connection")
        raise ChannelUnavailable("WeCom closed the connection")


def _reason(ended: BaseExceptionGroup) -> BaseException:
    """The one reason a connection ended, out of what its tasks raised: a
    protocol error if any task raised one — it says what to do next — and
    otherwise that the connection is unavailable, unless something
    unexpected is in there, which is passed on as it is."""
    raised = _flattened(ended)
    for error in raised:
        if isinstance(error, ChannelError):
            return error
    for error in raised:
        if not isinstance(error, (WebSocketException, OSError)):
            return error
    return ChannelUnavailable(f"connection lost: {raised[0]!r}")


def _flattened(group: BaseExceptionGroup) -> list[BaseException]:
    errors: list[BaseException] = []
    for error in group.exceptions:
        errors.extend(_flattened(error) if isinstance(error, BaseExceptionGroup) else [error])
    return errors


# Put on the queue when the connection is over: the consumer stops there.
_END = None


async def _consume(arrived: asyncio.Queue[InboundMessage | None], sink: InboundSink) -> None:
    """Hand each arrived message to the sink, until the end mark. A message
    the sink fails on is logged and left behind: stopping here would leave
    a live connection nobody takes messages from."""
    while (message := await arrived.get()) is not _END:
        try:
            await sink.receive(message)
        except Exception:
            logger.exception("wecom: message %s not taken", message.message_id)
