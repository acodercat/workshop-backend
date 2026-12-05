"""The WeCom adapter: its frames, the secrets a user enters, and the
connection — against a WeCom that is a WebSocket server in this process.
"""

import asyncio
import json

import httpx
import pytest
from websockets.asyncio.server import ServerConnection, serve

from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelSuperseded,
    ChannelUnavailable,
    Connected,
    InboundMessage,
    OutboundMessage,
    QrExpired,
    QrPending,
    Recipient,
)
from app.integrations.im.wecom import SPEC, frames
from app.integrations.im.wecom.channel import WecomChannel
from app.integrations.im.wecom.connect import WecomConnect

CREDENTIAL = {"bot_id": "bot-1", "secret": "s3cret"}


def _callback(body: dict, req_id: str = "req-in") -> str:
    return json.dumps({"cmd": "aibot_msg_callback", "headers": {"req_id": req_id}, "body": body})


class TestFrames:
    def test_a_typed_message_in_a_one_to_one_chat(self) -> None:
        body = {
            "msgid": "m-1",
            "aibotid": "bot-1",
            "chattype": "single",
            "from": {"userid": "zhang"},
            "msgtype": "text",
            "text": {"content": "帮我写周报"},
        }

        assert frames.read(_callback(body)) == InboundMessage(
            message_id="m-1",
            # A one-to-one chat is addressed by its user, in and out.
            chat_id="zhang",
            sender_id="zhang",
            direct=True,
            text="帮我写周报",
            # Replies go out as messages of their own: no token to keep.
            reply_context=None,
        )

    def test_a_group_message_is_not_direct(self) -> None:
        body = {
            "msgid": "m-2",
            "chatid": "group-9",
            "chattype": "group",
            "from": {"userid": "zhang"},
            "msgtype": "text",
            "text": {"content": "@bot 在吗"},
        }

        message = frames.read(_callback(body))

        assert isinstance(message, InboundMessage)
        assert not message.direct
        assert message.chat_id == "group-9"

    def test_a_dictated_message_is_its_transcript(self) -> None:
        body = {
            "msgid": "m-3",
            "chattype": "single",
            "from": {"userid": "zhang"},
            "msgtype": "voice",
            "voice": {"content": "明天开会"},
        }

        assert frames.read(_callback(body)).text == "明天开会"

    def test_a_mixed_message_is_its_text_parts(self) -> None:
        items = [
            {"msgtype": "text", "text": {"content": "看这张图"}},
            {"msgtype": "image", "image": {"url": "https://x/y"}},
            {"msgtype": "text", "text": {"content": "有什么问题"}},
        ]
        body = {
            "msgid": "m-4",
            "chattype": "single",
            "from": {"userid": "zhang"},
            "msgtype": "mixed",
            "mixed": {"msg_item": items},
        }

        assert frames.read(_callback(body)).text == "看这张图\n有什么问题"

    def test_a_message_with_no_words_has_empty_text(self) -> None:
        body = {
            "msgid": "m-5",
            "chattype": "single",
            "from": {"userid": "zhang"},
            "msgtype": "file",
            "file": {"url": "https://x/y", "aeskey": "k"},
        }

        assert frames.read(_callback(body)).text == ""

    def test_an_answer_to_a_frame_of_ours(self) -> None:
        raw = json.dumps({"headers": {"req_id": "r-1"}, "errcode": 0, "errmsg": "ok"})

        answer = frames.read(raw)

        assert answer == frames.Response("r-1", 0, "ok")
        assert answer.ok

    def test_the_notice_that_the_bot_subscribed_elsewhere(self) -> None:
        raw = json.dumps(
            {
                "cmd": "aibot_event_callback",
                "headers": {"req_id": "r"},
                "body": {"msgtype": "event", "event": {"eventtype": "disconnected_event"}},
            }
        )

        assert frames.read(raw) == frames.Superseded()

    @pytest.mark.parametrize(
        "raw",
        [
            "not json",
            "[]",
            json.dumps(
                {"cmd": "aibot_event_callback", "body": {"event": {"eventtype": "enter_chat"}}}
            ),
            json.dumps({"cmd": "aibot_msg_callback", "body": {"msgtype": "text"}}),
            # Odd shapes WeCom never documents: nothing, rather than a raise
            # that would drop the connection.
            json.dumps({"cmd": "aibot_msg_callback", "body": ["?"]}),
            json.dumps({"cmd": "aibot_msg_callback", "body": {"msgid": "m", "from": "zhang"}}),
            json.dumps({"cmd": "aibot_event_callback", "body": {"event": "?"}}),
            json.dumps({"headers": "?", "errcode": "not a number"}),
        ],
    )
    def test_what_the_channel_has_no_use_for_is_nothing(self, raw: str) -> None:
        assert frames.read(raw) is None

    def test_an_answer_with_its_code_as_a_string_is_read(self) -> None:
        raw = json.dumps({"headers": {"req_id": "r-1"}, "errcode": "0", "errmsg": "ok"})

        assert frames.read(raw) == frames.Response("r-1", 0, "ok")

    def test_odd_parts_of_a_mixed_message_are_skipped(self) -> None:
        body = {
            "msgid": "m-1",
            "from": {"userid": "zhang"},
            "chattype": "single",
            "msgtype": "mixed",
            "mixed": {
                "msg_item": [
                    "?",
                    {"msgtype": "text", "text": "?"},
                    {"msgtype": "text", "text": {"content": "看这个"}},
                ]
            },
        }

        assert frames.read(_callback(body)).text == "\n看这个"

    def test_a_send_addresses_the_users_one_to_one_chat(self) -> None:
        frame = json.loads(frames.send_markdown("r-9", "zhang", "**好的**"))

        assert frame == {
            "cmd": "aibot_send_msg",
            "headers": {"req_id": "r-9"},
            "body": {
                "chatid": "zhang",
                "chat_type": 1,
                "msgtype": "markdown",
                "markdown": {"content": "**好的**"},
            },
        }


def _qc(*answers: dict | Exception) -> tuple[WecomConnect, list[httpx.Request]]:
    """A connector whose WeCom answers each call from ``answers`` in turn."""
    remaining = list(answers)
    asked: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        answer = remaining.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return httpx.Response(200, json=answer)

    return WecomConnect(httpx.MockTransport(handle)), asked


class TestConnect:
    async def test_begin_shows_the_authorisation_page_as_the_code(self, monkeypatch) -> None:
        monkeypatch.setattr("time.time", lambda: 1000)
        connector, asked = _qc({"data": {"scode": "sc-1", "auth_url": "https://wecom/auth?sc-1"}})

        challenge = await connector.begin()

        assert challenge.qr_content == "https://wecom/auth?sc-1"
        # When it was issued travels with it, to tell when it has expired.
        assert challenge.handle == "1000:sc-1"
        (request,) = asked
        assert str(request.url) == (
            "https://work.weixin.qq.com/ai/qc/generate?source=wecom-cli&plat=3"
        )

    async def test_no_code_from_wecom_is_unavailable(self) -> None:
        connector, _asked = _qc({"data": {}})

        with pytest.raises(ChannelUnavailable):
            await connector.begin()

    async def test_wecom_out_of_reach_is_unavailable(self) -> None:
        connector, _asked = _qc(httpx.ConnectError("down"))

        with pytest.raises(ChannelUnavailable):
            await connector.begin()

    async def test_until_success_the_scan_is_pending(self, monkeypatch) -> None:
        monkeypatch.setattr("time.time", lambda: 1010)
        connector, asked = _qc({"data": {"status": "waiting"}})

        assert await connector.poll("1000:sc-1") == QrPending(scanned=False)
        assert asked[0].url.params["scode"] == "sc-1"

    async def test_success_is_the_new_bot_with_no_known_owner(self, monkeypatch) -> None:
        monkeypatch.setattr("time.time", lambda: 1010)
        connector, _asked = _qc(
            {"data": {"status": "success", "bot_info": {"botid": "bot-1", "secret": "s3cret"}}}
        )

        assert await connector.poll("1000:sc-1") == Connected(
            credential=CREDENTIAL,
            account_id="bot-1",
            # WeCom's answer names the bot, not who scanned: claimed in the chat.
            owner_id=None,
        )

    async def test_success_without_the_bot_is_unavailable(self, monkeypatch) -> None:
        monkeypatch.setattr("time.time", lambda: 1010)
        connector, _asked = _qc({"data": {"status": "success", "bot_info": {"botid": "bot-1"}}})

        with pytest.raises(ChannelUnavailable):
            await connector.poll("1000:sc-1")

    async def test_a_code_past_its_five_minutes_has_expired(self, monkeypatch) -> None:
        # WeCom says nothing about expiry; its own installer gives up here.
        monkeypatch.setattr("time.time", lambda: 1000 + 301)
        connector, asked = _qc()

        assert await connector.poll("1000:sc-1") == QrExpired()
        assert asked == []

    def test_the_spec_connects_by_qr(self) -> None:
        assert isinstance(SPEC.connect, WecomConnect)


class _Wecom:
    """WeCom, as far as a bot's connection can tell. ``subscribe_errcode``
    is its answer to the subscription; ``send_errcode`` to each message."""

    def __init__(self, *, subscribe_errcode: int = 0, send_errcode: int = 0) -> None:
        self.subscribe_errcode = subscribe_errcode
        self.send_errcode = send_errcode
        self.received: list[dict] = []
        self.connection: ServerConnection | None = None
        self.subscribed = asyncio.Event()

    async def handle(self, connection: ServerConnection) -> None:
        self.connection = connection
        async for raw in connection:
            frame = json.loads(raw)
            self.received.append(frame)
            errcode = {
                "aibot_subscribe": self.subscribe_errcode,
                "aibot_send_msg": self.send_errcode,
            }.get(frame["cmd"], 0)
            await connection.send(
                json.dumps({"headers": frame["headers"], "errcode": errcode, "errmsg": "x"})
            )
            if frame["cmd"] == "aibot_subscribe":
                self.subscribed.set()

    def sent(self, cmd: str) -> list[dict]:
        return [frame for frame in self.received if frame["cmd"] == cmd]


class _Sink:
    def __init__(self) -> None:
        self.messages: asyncio.Queue[InboundMessage] = asyncio.Queue()

    async def receive(self, message: InboundMessage) -> None:
        self.messages.put_nowait(message)

    async def checkpoint(self, cursor: str) -> None:
        raise AssertionError("WeCom pushes; it has no cursor")


class _Connected:
    """A channel running against ``wecom``, for the length of a block."""

    def __init__(self, wecom: _Wecom, **options) -> None:
        self.wecom = wecom
        self.sink = _Sink()
        self._options = options

    async def __aenter__(self) -> "_Connected":
        self._server = await serve(self.wecom.handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.channel = WecomChannel(CREDENTIAL, url=f"ws://127.0.0.1:{port}", **self._options)
        self.running = asyncio.create_task(self.channel.run(self.sink))
        return self

    async def __aexit__(self, *_exc) -> None:
        self.running.cancel()
        await asyncio.gather(self.running, return_exceptions=True)
        self._server.close()
        await self._server.wait_closed()

    async def ready(self) -> None:
        """Until the channel has WeCom's answer to its subscription — the
        stand-in's own signal comes as it sends that answer, before the
        channel has read it."""
        await _soon(self.wecom.subscribed.wait())
        async with asyncio.timeout(5):
            while not self.channel._subscribed:
                await asyncio.sleep(0.01)

    async def ended(self) -> BaseException | None:
        """How ``run`` ended."""
        async with asyncio.timeout(5):
            (outcome,) = await asyncio.gather(self.running, return_exceptions=True)
        return outcome


@pytest.fixture(autouse=True)
def _no_proxy(monkeypatch) -> None:
    """The WeCom here is on this machine: a developer's proxy settings must
    not send the connection through a proxy first."""
    for name in ("http_proxy", "https_proxy", "all_proxy", "ws_proxy", "wss_proxy"):
        monkeypatch.delenv(name, raising=False)
        monkeypatch.delenv(name.upper(), raising=False)


async def _soon(awaitable):
    async with asyncio.timeout(5):
        return await awaitable


class TestChannel:
    async def test_subscribes_as_the_bot(self) -> None:
        async with _Connected(_Wecom()) as connected:
            await connected.ready()

            (subscription,) = connected.wecom.sent("aibot_subscribe")
            assert subscription["body"] == CREDENTIAL

    async def test_a_message_reaches_the_sink(self) -> None:
        async with _Connected(_Wecom()) as connected:
            await connected.ready()
            body = {
                "msgid": "m-1",
                "chattype": "single",
                "from": {"userid": "zhang"},
                "msgtype": "text",
                "text": {"content": "你好"},
            }

            await connected.wecom.connection.send(_callback(body))

            message = await _soon(connected.sink.messages.get())
            assert message.text == "你好"
            assert message.chat_id == "zhang"

    async def test_sends_markdown_and_waits_for_wecom_to_take_it(self) -> None:
        async with _Connected(_Wecom()) as connected:
            await connected.ready()

            await _soon(
                connected.channel.send(
                    Recipient("zhang", None), OutboundMessage("turn-9", "**好的**")
                )
            )

            (sent,) = connected.wecom.sent("aibot_send_msg")
            assert sent["body"]["chatid"] == "zhang"
            assert sent["body"]["markdown"] == {"content": "**好的**"}
            # The same for every attempt at the message.
            assert sent["headers"]["req_id"] == "turn-9-0"

    async def test_a_long_answer_goes_out_as_several_messages(self) -> None:
        async with _Connected(_Wecom()) as connected:
            await connected.ready()
            paragraph = "汉" * 5000  # 15000 bytes

            await _soon(
                connected.channel.send(
                    Recipient("zhang", None),
                    OutboundMessage("turn-9", f"{paragraph}\n\n{paragraph}"),
                )
            )

            sent = connected.wecom.sent("aibot_send_msg")
            assert [frame["headers"]["req_id"] for frame in sent] == ["turn-9-0", "turn-9-1"]
            assert all(
                len(frame["body"]["markdown"]["content"].encode()) <= frames.MARKDOWN_MAX_BYTES
                for frame in sent
            )

    async def test_a_reply_can_be_sent_while_a_message_is_being_taken(self) -> None:
        # Taking a message may answer it; that answer's acknowledgement can
        # only arrive if reading goes on meanwhile.
        async with _Connected(_Wecom()) as connected:
            replied = asyncio.Event()

            async def receive(message: InboundMessage) -> None:
                await connected.channel.send(
                    Recipient(message.chat_id, message.reply_context),
                    OutboundMessage("notice", "收到"),
                )
                replied.set()

            connected.sink.receive = receive
            await connected.ready()
            body = {
                "msgid": "m-1",
                "chattype": "single",
                "from": {"userid": "zhang"},
                "msgtype": "text",
                "text": {"content": "你好"},
            }

            await connected.wecom.connection.send(_callback(body))

            await _soon(replied.wait())

    async def test_a_message_wecom_refuses_may_be_tried_again(self) -> None:
        # WeCom does not say which refusals are final; the outbox decides
        # when to stop trying.
        async with _Connected(_Wecom(send_errcode=40008)) as connected:
            await connected.ready()

            with pytest.raises(ChannelUnavailable):
                await _soon(
                    connected.channel.send(Recipient("zhang", None), OutboundMessage("k", "hi"))
                )

    async def test_a_send_while_wecom_is_busy_may_be_tried_again(self) -> None:
        async with _Connected(_Wecom(send_errcode=45009)) as connected:
            await connected.ready()

            with pytest.raises(ChannelUnavailable):
                await _soon(
                    connected.channel.send(Recipient("zhang", None), OutboundMessage("k", "hi"))
                )

    async def test_a_send_before_the_subscription_is_answered_is_unavailable(self) -> None:
        # Sent then, a message would go out as no bot and be refused.
        wecom = _Wecom()
        subscribe_seen = asyncio.Event()

        async def never_answer(connection: ServerConnection) -> None:
            await connection.recv()
            subscribe_seen.set()
            await connection.wait_closed()

        wecom.handle = never_answer
        async with _Connected(wecom, answer_seconds=5) as connected:
            await _soon(subscribe_seen.wait())

            with pytest.raises(ChannelUnavailable):
                await connected.channel.send(Recipient("zhang", None), OutboundMessage("k", "hi"))

    async def test_a_send_before_the_connection_is_up_is_unavailable(self) -> None:
        with pytest.raises(ChannelUnavailable):
            await WecomChannel(CREDENTIAL).send(
                Recipient("zhang", None), OutboundMessage("k", "hi")
            )

    async def test_secrets_wecom_will_not_take_need_connecting_again(self) -> None:
        async with _Connected(_Wecom(subscribe_errcode=40001)) as connected:
            assert isinstance(await connected.ended(), ChannelAuthExpired)

    async def test_being_told_the_bot_subscribed_elsewhere_ends_as_superseded(self) -> None:
        async with _Connected(_Wecom()) as connected:
            await connected.ready()
            notice = {
                "cmd": "aibot_event_callback",
                "headers": {"req_id": "r"},
                "body": {"msgtype": "event", "event": {"eventtype": "disconnected_event"}},
            }

            await connected.wecom.connection.send(json.dumps(notice))

            assert isinstance(await connected.ended(), ChannelSuperseded)

    async def test_what_arrived_is_taken_after_the_connection_drops(self) -> None:
        # WeCom handed both over; nothing says it hands them over again.
        async with _Connected(_Wecom()) as connected:
            gate = asyncio.Event()
            taken: list[str] = []

            async def take_slowly(message: InboundMessage) -> None:
                await gate.wait()
                taken.append(message.message_id)

            connected.sink.receive = take_slowly
            await connected.ready()
            for message_id in ("m-1", "m-2"):
                await connected.wecom.connection.send(
                    _callback(
                        {
                            "msgid": message_id,
                            "chattype": "single",
                            "from": {"userid": "zhang"},
                            "msgtype": "text",
                            "text": {"content": "你好"},
                        }
                    )
                )
            await connected.wecom.connection.close()
            await asyncio.sleep(0.05)
            assert not connected.running.done()

            gate.set()

            assert isinstance(await connected.ended(), ChannelUnavailable)
            assert taken == ["m-1", "m-2"]

    async def test_a_message_the_sink_fails_on_does_not_stop_the_next(self) -> None:
        # The connection stays up; a consumer that stopped would leave it
        # with nobody taking messages.
        async with _Connected(_Wecom()) as connected:
            taken: list[str] = []

            async def fail_on_the_first(message: InboundMessage) -> None:
                if message.message_id == "m-1":
                    raise RuntimeError("sink bug")
                taken.append(message.message_id)
                done.set()

            done = asyncio.Event()
            connected.sink.receive = fail_on_the_first
            await connected.ready()
            for message_id in ("m-1", "m-2"):
                body = {
                    "msgid": message_id,
                    "chattype": "single",
                    "from": {"userid": "zhang"},
                    "msgtype": "text",
                    "text": {"content": "你好"},
                }
                await connected.wecom.connection.send(_callback(body))

            await _soon(done.wait())

            assert taken == ["m-2"]
            assert not connected.running.done()

    async def test_wecom_closing_the_connection_ends_as_unavailable(self) -> None:
        async with _Connected(_Wecom()) as connected:
            await connected.ready()

            await connected.wecom.connection.close()

            assert isinstance(await connected.ended(), ChannelUnavailable)

    async def test_no_wecom_to_connect_to_is_unavailable(self) -> None:
        channel = WecomChannel(CREDENTIAL, url="ws://127.0.0.1:1")

        with pytest.raises(ChannelUnavailable):
            await _soon(channel.run(_Sink()))

    async def test_pings_to_keep_the_connection(self) -> None:
        async with _Connected(_Wecom(), ping_seconds=0.05) as connected:
            await connected.ready()
            await asyncio.sleep(0.2)

            assert connected.wecom.sent("ping")

    async def test_a_ping_wecom_does_not_answer_means_the_connection_is_dead(self) -> None:
        wecom = _Wecom()

        async def answer_only_the_subscription(connection: ServerConnection) -> None:
            frame = json.loads(await connection.recv())
            await connection.send(json.dumps({"headers": frame["headers"], "errcode": 0}))
            # Says nothing more, though the socket stays open.
            await connection.wait_closed()

        wecom.handle = answer_only_the_subscription
        async with _Connected(wecom, ping_seconds=0.05, answer_seconds=0.1) as connected:
            assert isinstance(await connected.ended(), ChannelUnavailable)
