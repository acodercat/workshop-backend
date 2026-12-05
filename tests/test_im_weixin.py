"""The WeChat adapter: QR login, the long-poll feed and sending — against
an iLink API that is a function in this process.
"""

import asyncio
import json

import httpx
import pytest

from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelUnavailable,
    Connected,
    InboundMessage,
    OutboundMessage,
    QrExpired,
    QrPending,
    Recipient,
)
from app.integrations.im.weixin import SPEC, api
from app.integrations.im.weixin.channel import WeixinChannel
from app.integrations.im.weixin.connect import WeixinConnect

CREDENTIAL = {"token": "tok-1", "base_url": "https://bot.weixin.qq.com"}


class _Ilink:
    """Answers each request from ``answers`` by call name, in turn, and
    keeps what it was asked."""

    def __init__(self, **answers: list) -> None:
        self._answers = answers
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        call = request.url.path.rsplit("/", 1)[-1]
        answer = self._answers[call].pop(0)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, httpx.Response):
            return answer
        return httpx.Response(200, json=answer)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def bodies(self, call: str) -> list[dict]:
        return [
            json.loads(request.content)
            for request in self.requests
            if request.url.path.endswith(call)
        ]


class TestLogin:
    async def test_begin_asks_for_a_code_and_shows_what_wechat_gives(self) -> None:
        ilink = _Ilink(
            get_bot_qrcode=[{"qrcode": "qr-1", "qrcode_img_content": "https://scan/qr-1"}]
        )

        challenge = await WeixinConnect(ilink.transport).begin()

        assert challenge.handle == "qr-1"
        assert challenge.qr_content == "https://scan/qr-1"
        (request,) = ilink.requests
        assert (
            str(request.url) == "https://ilinkai.weixin.qq.com/ilink/bot/get_bot_qrcode?bot_type=3"
        )
        # Nobody is signed in yet.
        assert "Authorization" not in request.headers
        assert request.headers["AuthorizationType"] == "ilink_bot_token"

    @pytest.mark.parametrize(
        ("status", "outcome"),
        [
            ("wait", QrPending(scanned=False)),
            ("scaned", QrPending(scanned=True)),
            ("expired", QrExpired()),
            ("verify_code_blocked", QrExpired()),
            # A pairing code the page has no field for.
            ("need_verifycode", QrExpired()),
        ],
    )
    async def test_poll_says_where_the_login_stands(self, status, outcome) -> None:
        ilink = _Ilink(get_qrcode_status=[{"status": status}])

        assert await WeixinConnect(ilink.transport).poll("qr-1") == outcome

    async def test_a_confirmed_login_is_an_account_and_its_owner(self) -> None:
        confirmed = {
            "status": "confirmed",
            "bot_token": "tok-1",
            "ilink_bot_id": "bot-1",
            "baseurl": "https://bot.weixin.qq.com",
            "ilink_user_id": "user-1",
        }
        ilink = _Ilink(get_qrcode_status=[confirmed])

        assert await WeixinConnect(ilink.transport).poll("qr-1") == Connected(
            credential=CREDENTIAL, account_id="bot-1", owner_id="user-1"
        )

    async def test_a_login_wechat_moved_is_followed_to_its_host(self) -> None:
        ilink = _Ilink(
            get_qrcode_status=[
                {"status": "scaned_but_redirect", "redirect_host": "sh.ilinkai.weixin.qq.com"},
                {"status": "scaned"},
            ]
        )

        assert await WeixinConnect(ilink.transport).poll("qr-1") == QrPending(scanned=True)
        assert ilink.requests[1].url.host == "sh.ilinkai.weixin.qq.com"

    @pytest.mark.parametrize(
        "redirect_host", ["evil.example", "qq.com.evil.example", "http://sh.weixin.qq.com"]
    )
    async def test_a_login_is_not_followed_off_wechat(self, redirect_host) -> None:
        # The host comes from an answer: followed anywhere, the login (and
        # later the bot token) would go there.
        ilink = _Ilink(
            get_qrcode_status=[{"status": "scaned_but_redirect", "redirect_host": redirect_host}]
        )

        with pytest.raises(ChannelUnavailable):
            await WeixinConnect(ilink.transport).poll("qr-1")
        assert len(ilink.requests) == 1

    @pytest.mark.parametrize("baseurl", ["https://evil.example", "http://bot.weixin.qq.com"])
    async def test_an_account_served_off_wechat_is_not_connected(self, baseurl) -> None:
        # Every call of the account would carry its bot token there.
        confirmed = {
            "status": "confirmed",
            "bot_token": "tok-1",
            "ilink_bot_id": "bot-1",
            "baseurl": baseurl,
        }

        with pytest.raises(ChannelUnavailable):
            await WeixinConnect(_Ilink(get_qrcode_status=[confirmed]).transport).poll("qr-1")

    async def test_a_poll_wechat_holds_past_our_patience_is_still_waiting(self) -> None:
        ilink = _Ilink(get_qrcode_status=[httpx.ReadTimeout("held")])

        assert await WeixinConnect(ilink.transport).poll("qr-1") == QrPending(scanned=False)

    async def test_a_status_wechat_cannot_be_reached_for_is_unavailable(self) -> None:
        ilink = _Ilink(get_qrcode_status=[httpx.ConnectTimeout("down")])

        with pytest.raises(ChannelUnavailable):
            await WeixinConnect(ilink.transport).poll("qr-1")

    async def test_wechat_out_of_reach_is_unavailable(self) -> None:
        ilink = _Ilink(get_bot_qrcode=[httpx.ConnectError("down")])

        with pytest.raises(ChannelUnavailable):
            await WeixinConnect(ilink.transport).begin()

    async def test_a_page_in_place_of_an_answer_is_unavailable(self) -> None:
        # A proxy's error page, say: the platform out of reach, not a crash.
        page = httpx.Response(200, text="<html>bad gateway</html>")
        ilink = _Ilink(get_qrcode_status=[page])

        with pytest.raises(ChannelUnavailable):
            await WeixinConnect(ilink.transport).poll("qr-1")

    def test_the_spec_connects_by_qr(self) -> None:
        assert isinstance(SPEC.connect, WeixinConnect)


def _user_message(text: str, message_id: int = 1) -> dict:
    return {
        "message_id": message_id,
        "from_user_id": "user-1",
        "message_type": 1,
        "item_list": [{"type": 1, "text_item": {"text": text}}],
        "context_token": f"ctx-{message_id}",
    }


class _Sink:
    def __init__(self) -> None:
        self.events: list = []

    async def receive(self, message: InboundMessage) -> None:
        self.events.append(message)

    async def checkpoint(self, cursor: str) -> None:
        self.events.append(cursor)


async def _run(ilink: _Ilink, cursor: str | None = None) -> tuple[_Sink, BaseException]:
    """Run a channel until the feed ends it; a feed out of answers ends it
    as a test's error."""
    sink = _Sink()
    channel = WeixinChannel(CREDENTIAL, cursor, transport=ilink.transport)
    try:
        async with asyncio.timeout(5):
            await channel.run(sink)
    except BaseException as ending:  # noqa: BLE001 - the ending is what is asserted on
        return sink, ending
    raise AssertionError("run returned")


EXPIRED = {"ret": -14, "errmsg": "session expired"}


class TestFeed:
    async def test_messages_reach_the_sink_and_then_the_cursor_is_kept(self) -> None:
        ilink = _Ilink(
            getupdates=[{"msgs": [_user_message("你好")], "get_updates_buf": "c-1"}, EXPIRED]
        )

        sink, _ending = await _run(ilink)

        message, cursor = sink.events
        assert message == InboundMessage(
            message_id="1",
            chat_id="user-1",
            sender_id="user-1",
            direct=True,
            text="你好",
            reply_context="ctx-1",
        )
        # After the messages: a crash in between repeats them, which the
        # application drops, rather than losing them.
        assert cursor == "c-1"

    async def test_polls_from_where_the_last_channel_got_to(self) -> None:
        ilink = _Ilink(getupdates=[{"msgs": [], "get_updates_buf": "c-2"}, EXPIRED])

        await _run(ilink, cursor="c-1")

        first, second = ilink.bodies("getupdates")
        assert first["get_updates_buf"] == "c-1"
        assert second["get_updates_buf"] == "c-2"
        request = ilink.requests[0]
        assert str(request.url) == "https://bot.weixin.qq.com/ilink/bot/getupdates"
        assert request.headers["Authorization"] == "Bearer tok-1"

    async def test_the_bots_own_messages_are_not_arrivals(self) -> None:
        own = _user_message("我是机器人") | {"message_type": 2}
        ilink = _Ilink(getupdates=[{"msgs": [own], "get_updates_buf": "c-1"}, EXPIRED])

        sink, _ending = await _run(ilink)

        assert sink.events == ["c-1"]

    async def test_a_dictated_message_is_its_transcript(self) -> None:
        spoken = _user_message("") | {
            "item_list": [{"type": 3, "voice_item": {"text": "明天开会"}}]
        }
        ilink = _Ilink(getupdates=[{"msgs": [spoken], "get_updates_buf": "c-1"}, EXPIRED])

        sink, _ending = await _run(ilink)

        assert sink.events[0].text == "明天开会"

    async def test_an_unchanged_cursor_is_not_kept_again(self) -> None:
        ilink = _Ilink(getupdates=[{"msgs": [], "get_updates_buf": "c-1"}, EXPIRED])

        sink, _ending = await _run(ilink, cursor="c-1")

        assert sink.events == []

    async def test_an_expired_session_needs_connecting_again(self) -> None:
        _sink, ending = await _run(_Ilink(getupdates=[EXPIRED]))

        assert isinstance(ending, ChannelAuthExpired)

    async def test_another_refusal_is_tried_again_later(self) -> None:
        _sink, ending = await _run(_Ilink(getupdates=[{"ret": 500, "errmsg": "busy"}]))

        assert isinstance(ending, ChannelUnavailable)

    async def test_wechat_out_of_reach_is_unavailable(self) -> None:
        _sink, ending = await _run(_Ilink(getupdates=[httpx.ConnectError("down")]))

        assert isinstance(ending, ChannelUnavailable)

    async def test_wechat_that_cannot_be_connected_to_is_unavailable(self) -> None:
        # Only a poll held past our patience is an empty one: a timeout
        # reaching WeChat is WeChat out of reach, and must show as such.
        _sink, ending = await _run(_Ilink(getupdates=[httpx.ConnectTimeout("down")]))

        assert isinstance(ending, ChannelUnavailable)

    async def test_a_poll_that_times_out_is_an_empty_one(self) -> None:
        ilink = _Ilink(getupdates=[httpx.ReadTimeout("held"), EXPIRED])

        sink, ending = await _run(ilink, cursor="c-1")

        assert sink.events == []
        assert isinstance(ending, ChannelAuthExpired)


class TestOddPayloads:
    """WeChat's JSON is checked by nobody before us. An odd item must not
    end the feed: reopened from the same cursor, it would come back and end
    it again, and the account would hear nothing more."""

    async def test_items_that_are_not_messages_are_skipped_and_the_cursor_moves(self) -> None:
        odd = [
            "not a message",
            None,
            {"message_type": "1", "from_user_id": "user-1"},  # no id
            _user_message("") | {"item_list": ["?", {"type": 1, "text_item": "?"}]},
            _user_message("好", message_id=2) | {"message_type": "1"},
        ]
        ilink = _Ilink(
            getupdates=[
                {"msgs": odd, "get_updates_buf": "c-1", "longpolling_timeout_ms": "soon"},
                EXPIRED,
            ]
        )

        sink, ending = await _run(ilink)

        first, second, cursor = sink.events
        assert first.message_id == "1" and first.text == ""
        assert second.message_id == "2" and second.text == "好"
        assert cursor == "c-1"
        assert isinstance(ending, ChannelAuthExpired)

    async def test_messages_that_are_not_a_list_are_none(self) -> None:
        ilink = _Ilink(getupdates=[{"msgs": {"0": "?"}, "get_updates_buf": "c-1"}, EXPIRED])

        sink, _ending = await _run(ilink)

        assert sink.events == ["c-1"]

    async def test_an_unreadable_code_is_unavailable(self) -> None:
        _sink, ending = await _run(_Ilink(getupdates=[{"ret": "oops"}]))

        assert isinstance(ending, ChannelUnavailable)

    async def test_a_code_sent_as_a_string_is_read_as_its_number(self) -> None:
        _sink, ending = await _run(_Ilink(getupdates=[{"ret": "-14"}]))

        assert isinstance(ending, ChannelAuthExpired)


class _Sending:
    """A channel whose feed stays quiet while a test sends on it."""

    def __init__(self, sendmessage: list) -> None:
        self._hold = asyncio.Event()
        self.ilink = _Ilink(sendmessage=sendmessage)
        self._transport = httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("getupdates"):
            await self._hold.wait()
        return self.ilink(request)

    async def __aenter__(self) -> WeixinChannel:
        self.channel = WeixinChannel(CREDENTIAL, None, transport=self._transport)
        self._running = asyncio.create_task(self.channel.run(_Sink()))
        await asyncio.sleep(0)
        return self.channel

    async def __aexit__(self, *_exc) -> None:
        self._running.cancel()
        await asyncio.gather(self._running, return_exceptions=True)


class TestSend:
    async def test_sends_plain_text_with_the_chats_context(self) -> None:
        sending = _Sending([{"ret": 0}])
        async with sending as channel:
            await channel.send(
                Recipient("user-1", "ctx-9"),
                OutboundMessage("turn-9", "**好的**，见[报告](https://x/r)"),
            )

        (body,) = sending.ilink.bodies("sendmessage")
        message = body["msg"]
        assert message["to_user_id"] == "user-1"
        assert message["context_token"] == "ctx-9"
        # WeChat shows text only.
        assert message["item_list"] == [
            {"type": 1, "text_item": {"text": "好的，见报告 (https://x/r)"}}
        ]
        assert message["client_id"].startswith("wx-")

    async def test_the_same_message_carries_the_same_client_id_every_attempt(self) -> None:
        sending = _Sending([{"ret": 500, "errmsg": "busy"}, {"ret": 0}])
        async with sending as channel:
            with pytest.raises(ChannelUnavailable):
                await channel.send(Recipient("user-1", "c"), OutboundMessage("turn-9", "一"))
            await channel.send(Recipient("user-1", "c"), OutboundMessage("turn-9", "一"))

        first, second = sending.ilink.bodies("sendmessage")
        assert first["msg"]["client_id"] == second["msg"]["client_id"]

    async def test_a_long_answer_goes_out_as_several_messages(self) -> None:
        sending = _Sending([{"ret": 0}, {"ret": 0}])
        async with sending as channel:
            await channel.send(
                Recipient("user-1", "c"), OutboundMessage("k", "字" * 3000 + "\n\n" + "字" * 3000)
            )

        assert len(sending.ilink.bodies("sendmessage")) == 2

    async def test_a_retried_answer_skips_the_pieces_already_delivered(self) -> None:
        # The first piece went, the second was refused: the outbox sends the
        # whole answer again, and the user must not see the first twice.
        sending = _Sending([{"ret": 0}, {"ret": 500, "errmsg": "busy"}, {"ret": 0}])
        answer = OutboundMessage("k", "甲" * 3000 + "\n\n" + "乙" * 3000)
        async with sending as channel:
            with pytest.raises(ChannelUnavailable):
                await channel.send(Recipient("user-1", "c"), answer)
            await channel.send(Recipient("user-1", "c"), answer)

        texts = [
            body["msg"]["item_list"][0]["text_item"]["text"][0]
            for body in sending.ilink.bodies("sendmessage")
        ]
        assert texts == ["甲", "乙", "乙"]

    async def test_a_message_wechat_refuses_may_be_tried_again(self) -> None:
        # WeChat does not say which refusals are final; the outbox decides
        # when to stop trying.
        async with _Sending([{"ret": 1001, "errmsg": "no"}]) as channel:
            with pytest.raises(ChannelUnavailable):
                await channel.send(Recipient("user-1", "c"), OutboundMessage("k", "hi"))

    async def test_an_expired_session_is_told_apart_from_a_refusal(self) -> None:
        async with _Sending([EXPIRED]) as channel:
            with pytest.raises(ChannelAuthExpired):
                await channel.send(Recipient("user-1", "c"), OutboundMessage("k", "hi"))

    async def test_wechat_out_of_reach_may_be_tried_again(self) -> None:
        async with _Sending([httpx.ConnectError("down")]) as channel:
            with pytest.raises(ChannelUnavailable):
                await channel.send(Recipient("user-1", "c"), OutboundMessage("k", "hi"))

    async def test_a_send_before_the_feed_is_up_is_unavailable(self) -> None:
        with pytest.raises(ChannelUnavailable):
            await WeixinChannel(CREDENTIAL, None).send(
                Recipient("u", "c"), OutboundMessage("k", "hi")
            )


def test_the_client_version_is_the_packed_channel_version() -> None:
    assert api._CLIENT_VERSION == "132105"
