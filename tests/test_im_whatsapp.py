"""The WhatsApp adapter: the bridge's events read, an account linked by QR
code, and a channel run against a stand-in bridge.

The stand-in answers the HTTP calls and pushes events over a WebSocket, as
the bridge (WAHA) does. What it is given is what the real one was seen to
send; see the adapter's package docstring for where that came from.
"""

import asyncio
import json
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from websockets.asyncio.server import ServerConnection, serve
from websockets.exceptions import InvalidURI

from app.integrations.im import whatsapp
from app.integrations.im.protocol import (
    ChannelAuthExpired,
    ChannelSuperseded,
    ChannelUnavailable,
    Connected,
    InboundMessage,
    OutboundMessage,
    Platform,
    QrExpired,
    QrPending,
    Recipient,
)
from app.integrations.im.whatsapp import events
from app.integrations.im.whatsapp.bridge import Bridge, BridgeError
from app.integrations.im.whatsapp.channel import WhatsappChannel
from app.integrations.im.whatsapp.connect import WhatsappConnect
from app.integrations.im.whatsapp.sweep import unnamed_sessions

ME = {"id": "85291234567@c.us", "lid": "111222333@lid", "pushName": "Zhang"}
ACCOUNT = events.account_of(ME)
OTHER = "85298765432@c.us"


def _message(**overrides) -> str:
    """A message as the bridge sends one the user wrote to themselves: the
    chat in ``from`` — their own, by its LID — and ``to`` empty."""
    payload = {
        "id": "true_111222333@lid_3EB0",
        "from": ME["lid"],
        "to": None,
        "fromMe": True,
        "source": "app",
        "body": "帮我写周报",
    }
    return json.dumps({"event": "message.any", "payload": payload | overrides})


def _status(status: str, reason: str | None = None, me: dict | None = None) -> str:
    data = {"reason": reason} if reason else None
    return json.dumps(
        {"event": "session.status", "me": me, "payload": {"status": status, "data": data}}
    )


class TestEvents:
    def test_a_message_the_user_wrote_to_themselves_is_theirs(self) -> None:
        # Answered in the chat as the bridge named it; sent by the account.
        assert events.read(_message(), ACCOUNT) == InboundMessage(
            message_id="true_111222333@lid_3EB0",
            chat_id=ME["lid"],
            sender_id=ME["id"],
            direct=True,
            text="帮我写周报",
            reply_context=None,
        )

    def test_the_self_chat_may_go_by_the_accounts_other_id(self) -> None:
        # WhatsApp names an account by its number or by its LID.
        message = events.read(_message(**{"from": ME["id"]}), ACCOUNT)

        assert message.chat_id == ME["id"]
        assert message.sender_id == ME["id"]

    @pytest.mark.parametrize(
        "overrides",
        [
            # The user writing to someone else: the chat is that person's.
            {"from": OTHER},
            # Someone else writing to the user.
            {"from": OTHER, "fromMe": False},
            # A group the user wrote in.
            {"from": "12036302@g.us"},
            # In the account's own chat, and not marked as the user's.
            {"fromMe": False},
        ],
    )
    def test_the_users_other_conversations_are_not_taken(self, overrides) -> None:
        # A linked device is sent every chat of the account. Taking one of
        # these would run a private message as a task, and the answer would
        # be written into someone else's conversation.
        assert events.read(_message(**overrides), ACCOUNT) is None

    def test_what_we_sent_ourselves_is_not_an_arrival(self) -> None:
        # An answer comes back as an event too; taking it would loop.
        assert events.read(_message(source="api"), ACCOUNT) is None

    def test_no_message_is_taken_before_the_account_is_known(self) -> None:
        assert events.read(_message(), None) is None

    def test_a_status_event_says_where_the_session_stands_and_as_whom(self) -> None:
        assert events.read(_status("WORKING", me=ME), None) == events.SessionState(
            "WORKING", None, ACCOUNT
        )
        assert events.read(_status("FAILED", "LoggedOut"), ACCOUNT) == events.SessionState(
            "FAILED", "LoggedOut", None
        )

    def test_a_session_as_the_bridge_returns_it_reads_the_same(self) -> None:
        assert events.state_of({"status": "WORKING", "me": ME}) == events.SessionState(
            "WORKING", None, ACCOUNT
        )

    @pytest.mark.parametrize(
        "raw",
        [
            "not json",
            "[]",
            '{"event": "message.any"}',
            '{"event": "x", "payload": {}}',
            # A chat that is not a string is nobody's own chat — and must
            # not raise comparing it against the account's ids.
            _message(**{"from": [ME["lid"]]}),
            _message(**{"from": {"id": ME["lid"]}}),
        ],
    )
    def test_what_the_channel_has_no_use_for_is_nothing(self, raw: str) -> None:
        assert events.read(raw, ACCOUNT) is None

    def test_a_session_not_linked_is_no_account(self) -> None:
        assert events.account_of(None) is None
        assert events.account_of({"pushName": "x"}) is None


class _Bridge:
    """The bridge, as far as its client can tell: sessions by name, with
    the status and account a test gives them, and the calls it was sent."""

    def __init__(self) -> None:
        self.sessions: dict[str, dict] = {}
        self.codes: dict[str, list[str]] = {}
        # The code a session created from here on first shows, if any.
        self.first_code: str | None = None
        self.calls: list[tuple[str, str]] = []
        self.sent: list[dict] = []
        self.failing: set[str] = set()
        self.socket: ServerConnection | None = None
        self.listening = asyncio.Event()
        self.listened_for: dict[str, list[str]] = {}

    # ── HTTP ────────────────────────────────────────────────────────────────

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        self.calls.append((request.method, path))
        assert request.headers["X-Api-Key"] == "key"
        if path in self.failing:
            raise httpx.ConnectError("down")
        parts = path.strip("/").split("/")
        if request.method == "POST" and path == "/api/sessions":
            body = json.loads(request.content)
            # As the real one does: a session not asked to start stays stopped.
            status = "SCAN_QR_CODE" if body.get("start") is True else "STOPPED"
            self.sessions[body["name"]] = {"status": status, "me": None} | body
            if self.first_code is not None and status == "SCAN_QR_CODE":
                self.codes[body["name"]] = [self.first_code]
            return httpx.Response(201, json={})
        if request.method == "GET" and path == "/api/sessions":
            return httpx.Response(200, json=[{"name": name} for name in self.sessions])
        if request.method == "POST" and path == "/api/sendText":
            self.sent.append(json.loads(request.content))
            session = self.sessions.get(self.sent[-1]["session"], {})
            return httpx.Response(201 if session.get("status") == "WORKING" else 422, json={})
        if parts[-1] == "qr":
            codes = self.codes.get(parts[1], [])
            if not codes:
                return httpx.Response(422, json={"error": "not as expected"})
            return httpx.Response(200, json={"value": codes[0]})
        name = parts[2]
        if request.method == "DELETE":
            self.sessions.pop(name, None)
            return httpx.Response(200)
        if name not in self.sessions:
            return httpx.Response(404, json={"message": "Session not found"})
        if parts[-1] == "restart":
            self.sessions[name]["status"] = "STARTING"
            return httpx.Response(201, json={})
        return httpx.Response(200, json=self.sessions[name])

    def client(self, url: str = "http://bridge") -> Bridge:
        return Bridge(url, "key", transport=httpx.MockTransport(self))

    # ── Events ──────────────────────────────────────────────────────────────

    async def handle(self, connection: ServerConnection) -> None:
        self.listened_for = parse_qs(urlsplit(connection.request.path).query)
        self.socket = connection
        self.listening.set()
        await connection.wait_closed()

    async def push(self, raw: str) -> None:
        await self.socket.send(raw)


class TestConnect:
    async def test_begin_opens_a_session_that_keeps_nothing_and_shows_its_code(self) -> None:
        bridge = _Bridge()
        bridge.first_code = "code-1"

        challenge = await WhatsappConnect(bridge.client()).begin()

        (name,) = bridge.sessions
        assert challenge.qr_content == "code-1"
        assert challenge.handle == name
        # The bridge relays; it is not asked to remember the user's chats.
        assert set(bridge.sessions[name]["config"]["gows"]["storage"].values()) == {False}

    async def test_a_session_that_offers_no_code_is_forgotten(self, monkeypatch) -> None:
        monkeypatch.setattr(whatsapp.connect, "_FIRST_CODE_SECONDS", 0.05)
        monkeypatch.setattr(whatsapp.connect, "_FIRST_CODE_PAUSE_SECONDS", 0.01)
        bridge = _Bridge()

        with pytest.raises(ChannelUnavailable):
            await WhatsappConnect(bridge.client()).begin()
        assert bridge.sessions == {}

    async def test_a_begin_cancelled_midway_forgets_its_session(self, monkeypatch) -> None:
        # The page went away while the code was awaited: no attempt will
        # name the session, so nothing else would ever forget it.
        monkeypatch.setattr(whatsapp.connect, "_FIRST_CODE_PAUSE_SECONDS", 0.01)
        bridge = _Bridge()
        begin = asyncio.create_task(WhatsappConnect(bridge.client()).begin())
        while not bridge.sessions:
            await asyncio.sleep(0.01)

        begin.cancel()
        with pytest.raises(asyncio.CancelledError):
            await begin

        assert bridge.sessions == {}

    async def test_a_bridge_out_of_reach_is_unavailable(self) -> None:
        bridge = _Bridge()
        bridge.failing = {"/api/sessions"}

        with pytest.raises(ChannelUnavailable):
            await WhatsappConnect(bridge.client()).begin()

    async def test_while_waiting_the_poll_hands_back_the_code_to_show_now(self) -> None:
        # WhatsApp replaces the code several times before giving up.
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": "SCAN_QR_CODE", "me": None}
        bridge.codes["s"] = ["code-2"]

        outcome = await WhatsappConnect(bridge.client()).poll("s")

        assert outcome == QrPending(scanned=False, qr_content="code-2")

    async def test_a_linked_session_is_the_account_and_its_owner(self) -> None:
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": "WORKING", "me": ME}

        outcome = await WhatsappConnect(bridge.client()).poll("s")

        # The account is the user's own: whoever scanned owns it.
        assert outcome == Connected(
            credential={"session": "s"}, account_id=ME["id"], owner_id=ME["id"]
        )
        assert "s" in bridge.sessions

    async def test_linked_but_not_yet_named_is_still_pending(self) -> None:
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": "WORKING", "me": None}

        assert await WhatsappConnect(bridge.client()).poll("s") == QrPending(scanned=True)
        assert "s" in bridge.sessions

    @pytest.mark.parametrize("status", ["FAILED", "STOPPED", "PASSKEY_REQUIRED"])
    async def test_a_session_that_cannot_be_linked_here_ends_and_is_forgotten(self, status) -> None:
        # Out of codes, or wanting a passkey confirmed on WhatsApp's site.
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": status, "me": None}

        assert await WhatsappConnect(bridge.client()).poll("s") == QrExpired()
        assert bridge.sessions == {}

    async def test_a_session_the_bridge_no_longer_has_has_expired(self) -> None:
        assert await WhatsappConnect(_Bridge().client()).poll("gone") == QrExpired()

    @pytest.mark.parametrize("status", ["SCAN_QR_CODE", "WORKING"])
    async def test_abandoning_forgets_the_session_scanned_or_not(self, status) -> None:
        # Scanned, it is a device on the user's account: whoever abandons it
        # knows it will not become an account of ours.
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": status, "me": ME if status == "WORKING" else None}

        await WhatsappConnect(bridge.client()).abandon("s")

        assert bridge.sessions == {}

    async def test_abandoning_one_already_gone_is_fine(self) -> None:
        await WhatsappConnect(_Bridge().client()).abandon("gone")

    async def test_a_bridge_that_cannot_be_told_to_forget_is_unavailable(self) -> None:
        bridge = _Bridge()
        bridge.failing = {"/api/sessions/s"}

        with pytest.raises(ChannelUnavailable):
            await WhatsappConnect(bridge.client()).abandon("s")

    async def test_a_waiting_session_without_a_code_just_now_shows_none_newer(self) -> None:
        # Between two codes: the page keeps the one it has.
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": "SCAN_QR_CODE", "me": None}

        outcome = await WhatsappConnect(bridge.client()).poll("s")

        assert outcome == QrPending(scanned=False, qr_content=None)


class _Sink:
    def __init__(self) -> None:
        self.messages: asyncio.Queue[InboundMessage] = asyncio.Queue()

    async def receive(self, message: InboundMessage) -> None:
        self.messages.put_nowait(message)

    async def checkpoint(self, cursor: str) -> None:
        raise AssertionError("the bridge pushes; it has no cursor")


class _Running:
    """A channel for session ``s`` running against ``bridge``, for the
    length of a block."""

    def __init__(self, bridge: _Bridge) -> None:
        self.bridge = bridge
        self.sink = _Sink()

    async def __aenter__(self) -> "_Running":
        self._server = await serve(self.bridge.handle, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        self.channel = WhatsappChannel(
            self.bridge.client(f"http://127.0.0.1:{port}"), {"session": "s"}
        )
        self.running = asyncio.create_task(self.channel.run(self.sink))
        return self

    async def __aexit__(self, *_exc) -> None:
        self.running.cancel()
        await asyncio.gather(self.running, return_exceptions=True)
        self._server.close()
        await self._server.wait_closed()

    async def connected(self) -> None:
        """Until the channel knows the account it is running for."""
        async with asyncio.timeout(5):
            while self.channel._account is None:
                await asyncio.sleep(0.01)

    async def ended(self) -> BaseException | None:
        async with asyncio.timeout(5):
            (outcome,) = await asyncio.gather(self.running, return_exceptions=True)
        return outcome


def _working() -> _Bridge:
    bridge = _Bridge()
    bridge.sessions["s"] = {"status": "WORKING", "me": ME}
    return bridge


async def _soon(awaitable):
    async with asyncio.timeout(5):
        return await awaitable


TO_SELF = Recipient(ME["lid"], None)


class TestChannel:
    async def test_listens_for_its_own_sessions_messages_and_status(self) -> None:
        async with _Running(_working()) as running:
            await running.connected()

            assert running.bridge.listened_for == {
                "session": ["s"],
                "events": ["session.status", "message.any"],
                "x-api-key": ["key"],
            }

    async def test_the_bridge_is_reached_directly_whatever_proxy_is_set(self, monkeypatch) -> None:
        # It is our own service: the environment's proxy is for reaching the
        # internet. Nothing listens at this one, so going through it fails.
        for name in ("http_proxy", "https_proxy", "all_proxy"):
            monkeypatch.setenv(name, "http://127.0.0.1:1")
        monkeypatch.delenv("no_proxy", raising=False)
        monkeypatch.delenv("NO_PROXY", raising=False)

        async with _Running(_working()) as running:
            await running.connected()

    async def test_working_as_no_account_is_started_over(self) -> None:
        # Nothing more would arrive to say whose it is.
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": "WORKING", "me": None}
        async with _Running(bridge) as running:
            assert isinstance(await running.ended(), ChannelUnavailable)

    async def test_a_message_to_oneself_reaches_the_sink(self) -> None:
        async with _Running(_working()) as running:
            await running.connected()

            await running.bridge.push(_message())

            assert (await _soon(running.sink.messages.get())).text == "帮我写周报"

    async def test_someone_elses_message_never_reaches_the_sink(self) -> None:
        async with _Running(_working()) as running:
            await running.connected()

            await running.bridge.push(_message(**{"from": OTHER, "fromMe": False}))
            await running.bridge.push(_message(body="之后这条才是我的"))

            assert (await _soon(running.sink.messages.get())).text == "之后这条才是我的"
            assert running.sink.messages.empty()

    async def test_sends_plain_text_to_the_chat_it_answers(self) -> None:
        async with _Running(_working()) as running:
            await running.connected()

            await running.channel.send(TO_SELF, OutboundMessage("turn-9", "**写好了**"))

            assert running.bridge.sent == [{"session": "s", "chatId": ME["lid"], "text": "写好了"}]

    async def test_a_long_answer_goes_out_as_several_messages(self, monkeypatch) -> None:
        monkeypatch.setattr(whatsapp.channel, "_TEXT_MAX_CHARS", 6)
        async with _Running(_working()) as running:
            await running.connected()

            await running.channel.send(TO_SELF, OutboundMessage("turn-9", "第一段\n\n第二段"))

            assert [sent["text"] for sent in running.bridge.sent] == ["第一段", "第二段"]

    async def test_nothing_is_sent_into_a_chat_that_is_not_the_accounts_own(self) -> None:
        # Whatever asked for it: an answer must never land in someone
        # else's conversation.
        async with _Running(_working()) as running:
            await running.connected()

            with pytest.raises(ChannelUnavailable):
                await running.channel.send(Recipient(OTHER, None), OutboundMessage("turn-9", "hi"))
            assert running.bridge.sent == []

    async def test_a_send_the_bridge_refuses_may_be_tried_again(self) -> None:
        async with _Running(_working()) as running:
            await running.connected()
            running.bridge.sessions["s"]["status"] = "STARTING"

            with pytest.raises(ChannelUnavailable):
                await running.channel.send(TO_SELF, OutboundMessage("turn-9", "hi"))

    async def test_a_send_before_the_session_works_is_unavailable(self) -> None:
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": "STARTING", "me": None}
        async with _Running(bridge) as running:
            await _soon(bridge.listening.wait())

            with pytest.raises(ChannelUnavailable):
                await running.channel.send(TO_SELF, OutboundMessage("turn-9", "hi"))
            assert bridge.sent == []

    async def test_a_session_that_comes_up_later_is_followed(self) -> None:
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": "STARTING", "me": None}
        async with _Running(bridge) as running:
            await _soon(bridge.listening.wait())
            await bridge.push(_status("WORKING", me=ME))

            await running.connected()

    @pytest.mark.parametrize("status", ["STOPPED", "FAILED"])
    async def test_a_session_that_is_down_is_started_again(self, status) -> None:
        # After the bridge restarts, or after a failure: it has the keys.
        bridge = _Bridge()
        bridge.sessions["s"] = {"status": status, "me": None}
        async with _Running(bridge):
            await _soon(bridge.listening.wait())
            async with asyncio.timeout(5):
                while ("POST", "/api/sessions/s/restart") not in bridge.calls:
                    await asyncio.sleep(0.01)

    async def test_a_session_the_bridge_has_lost_needs_linking_again(self) -> None:
        async with _Running(_Bridge()) as running:
            assert isinstance(await running.ended(), ChannelAuthExpired)

    @pytest.mark.parametrize(
        ("event", "ending"),
        [
            # Removed from the phone's linked devices.
            (_status("FAILED", "LoggedOut"), ChannelAuthExpired),
            # Offering a code again: the link is gone.
            (_status("SCAN_QR_CODE"), ChannelAuthExpired),
            (_status("FAILED", "StreamReplaced"), ChannelSuperseded),
            (_status("FAILED", "ConnectFailure"), ChannelUnavailable),
            (_status("FAILED"), ChannelUnavailable),
        ],
    )
    async def test_how_the_session_fails_is_how_the_channel_ends(self, event, ending) -> None:
        async with _Running(_working()) as running:
            await running.connected()

            await running.bridge.push(event)

            assert isinstance(await running.ended(), ending)

    async def test_a_session_between_states_is_waited_out(self) -> None:
        async with _Running(_working()) as running:
            await running.connected()

            await running.bridge.push(_status("STARTING"))
            await asyncio.sleep(0.05)

            assert not running.running.done()
            # Not working: nothing is taken or sent until it is again.
            assert running.channel._account is None

    async def test_the_bridge_closing_the_connection_ends_as_unavailable(self) -> None:
        async with _Running(_working()) as running:
            await running.connected()

            await running.bridge.socket.close()

            assert isinstance(await running.ended(), ChannelUnavailable)

    async def test_no_bridge_to_connect_to_is_unavailable(self) -> None:
        channel = WhatsappChannel(_Bridge().client("http://127.0.0.1:1"), {"session": "s"})

        with pytest.raises(ChannelUnavailable):
            await channel.run(_Sink())


class TestSpec:
    def test_the_spec_is_whatsapp(self) -> None:
        assert whatsapp.spec(_Bridge().client()).platform is Platform.WHATSAPP

    async def test_releasing_an_account_forgets_its_session(self) -> None:
        # Otherwise the device stays linked on the user's phone, and the
        # bridge goes on receiving their chats.
        bridge = _working()

        await whatsapp.spec(bridge.client()).release({"session": "s"})

        assert bridge.sessions == {}

    async def test_a_bridge_that_cannot_be_told_to_release_is_unavailable(self) -> None:
        bridge = _working()
        bridge.failing = {"/api/sessions/s"}

        with pytest.raises(ChannelUnavailable):
            await whatsapp.spec(bridge.client()).release({"session": "s"})


class TestBridge:
    @pytest.mark.parametrize(
        ("base_url", "scheme"), [("http://bridge:3080", "ws"), ("https://bridge", "wss")]
    )
    def test_events_are_pushed_over_the_websocket_of_the_same_address(
        self, base_url, scheme
    ) -> None:
        url = urlsplit(Bridge(base_url + "/", "key").events_url("s"))

        assert (url.scheme, url.netloc, url.path) == (scheme, urlsplit(base_url).netloc, "/ws")

    async def test_an_answer_that_is_not_json_is_a_bridge_error(self) -> None:
        bridge = Bridge(
            "http://bridge",
            "key",
            transport=httpx.MockTransport(lambda _request: httpx.Response(200, text="<html>")),
        )

        with pytest.raises(BridgeError):
            await bridge.session("s")


SESSION_A, SESSION_B, SESSION_C = "a" * 32, "b" * 32, "c" * 32


class TestSweep:
    def test_only_ours_unnamed_on_two_sweeps_in_a_row_are_forgotten(self) -> None:
        present = [SESSION_A, SESSION_B, SESSION_C, "default"]

        forget, unnamed = unnamed_sessions(present, {SESSION_A}, seen_before={SESSION_B})

        # B was unnamed before too; C is new — it may be an attempt not yet
        # stored. "default" is not a name we make: not ours to forget.
        assert forget == {SESSION_B}
        assert unnamed == {SESSION_B, SESSION_C}

    async def test_a_session_nothing_names_is_forgotten_on_the_second_sweep(self) -> None:
        bridge = _Bridge()
        for name in (SESSION_A, SESSION_B, SESSION_C, "default"):
            bridge.sessions[name] = {"status": "WORKING"}
        sweep = whatsapp.spec(bridge.client()).sweep

        await sweep([{"session": SESSION_A}], {SESSION_B})
        assert len(bridge.sessions) == 4
        await sweep([{"session": SESSION_A}], {SESSION_B})

        assert set(bridge.sessions) == {SESSION_A, SESSION_B, "default"}

    async def test_a_session_named_again_before_the_second_sweep_stays(self) -> None:
        bridge = _Bridge()
        bridge.sessions[SESSION_C] = {"status": "SCAN_QR_CODE"}
        sweep = whatsapp.spec(bridge.client()).sweep

        await sweep([], set())
        await sweep([], {SESSION_C})

        assert SESSION_C in bridge.sessions

    async def test_a_bridge_out_of_reach_is_unavailable(self) -> None:
        bridge = _Bridge()
        bridge.failing = {"/api/sessions"}

        with pytest.raises(ChannelUnavailable):
            await whatsapp.spec(bridge.client()).sweep([], set())


class TestKeyStaysOutOfErrors:
    async def test_a_websocket_error_quoting_the_address_is_redacted(self, monkeypatch) -> None:
        # websockets puts the whole URI in some errors — and the bridge's
        # key is in it. The channel's error is logged by the gateway.
        def refuse(url, **_options):
            raise InvalidURI(url, "isn't valid")

        monkeypatch.setattr(whatsapp.channel, "connect", refuse)
        bridge = Bridge("http://bridge", "s3cret-key")

        with pytest.raises(ChannelUnavailable) as raised:
            await WhatsappChannel(bridge, {"session": "s"}).run(None)

        assert "s3cret-key" not in str(raised.value)
