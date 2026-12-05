"""Linking a WhatsApp account by QR code.

``begin`` has the bridge open a session, which offers a QR code; the user
scans it from WhatsApp's linked devices; ``poll`` asks the bridge where the
session stands and, once it is linked, returns it as the account.

WhatsApp replaces the code several times while the user gets to it — the
first after a minute, the rest every twenty seconds — and gives up after a
handful, so ``poll`` hands back the code to show now.

A session is a connection held open at the bridge and, once scanned, a
device on the user's account. One that will not become an account must not
be left there: ``poll`` forgets one whose codes ran out, and ``abandon``
forgets one the user walked away from.

The account is the user's own, so whoever scans is its owner.
"""

import asyncio
import contextlib
import re
import secrets

from app.integrations.im.protocol import (
    ChannelUnavailable,
    Connected,
    QrChallenge,
    QrExpired,
    QrPending,
)
from app.integrations.im.whatsapp.bridge import Bridge, BridgeError, SessionStatus
from app.integrations.im.whatsapp.events import state_of

# The credential's one field: the name of the account's session at the
# bridge, which holds the keys.
SESSION = "session"

# A session's name: random, and of a shape the sweep (:mod:`.sweep`) can
# tell from sessions someone else keeps on the same bridge.
_SESSION_NAME = re.compile(r"[0-9a-f]{32}")


def new_session_name() -> str:
    return secrets.token_hex(16)


def is_session_name(name: str) -> bool:
    """Whether ``name`` is one :func:`new_session_name` could have made."""
    return _SESSION_NAME.fullmatch(name) is not None


# How long a new session may take to offer its first code.
_FIRST_CODE_SECONDS = 15.0
_FIRST_CODE_PAUSE_SECONDS = 0.5


class WhatsappConnect:
    """:class:`~app.integrations.im.protocol.QrConnect` for WhatsApp. The
    handle is the session's name."""

    def __init__(self, bridge: Bridge) -> None:
        self._bridge = bridge

    async def begin(self) -> QrChallenge:
        name = new_session_name()
        try:
            await self._bridge.create_session(name)
            return QrChallenge(qr_content=await self._first_code(name), handle=name)
        except (BridgeError, TimeoutError) as failure:
            await self._forget_quietly(name)
            raise ChannelUnavailable(f"no QR code from the bridge: {failure!r}") from None
        except BaseException:
            # Cancelled — the page gone — or anything else: no attempt will
            # name this session, so nothing would ever forget it.
            await asyncio.shield(self._forget_quietly(name))
            raise

    async def poll(self, handle: str) -> QrPending | QrExpired | Connected:
        try:
            session = await self._bridge.session(handle)
            if session is None:
                return QrExpired()
            state = state_of(session)
            if state.status in (SessionStatus.STARTING, SessionStatus.SCAN_QR_CODE):
                return QrPending(scanned=False, qr_content=await self._bridge.qr_content(handle))
            if state.status == SessionStatus.WORKING:
                if state.account is None:
                    # Linked, and the bridge has yet to say as whom.
                    return QrPending(scanned=True)
                return Connected(
                    credential={SESSION: handle},
                    account_id=state.account.account_id,
                    owner_id=state.account.account_id,
                )
            # Out of codes, or asking for a step this page cannot offer (a
            # passkey, confirmed on WhatsApp's own site): the user starts again.
            await self._bridge.forget_session(handle)
            return QrExpired()
        except BridgeError as failure:
            raise ChannelUnavailable(f"the bridge did not answer: {failure}") from None

    async def abandon(self, handle: str) -> None:
        try:
            await self._bridge.forget_session(handle)
        except BridgeError as failure:
            raise ChannelUnavailable(f"the session was not forgotten: {failure}") from None

    async def _forget_quietly(self, name: str) -> None:
        with contextlib.suppress(BridgeError):
            await self._bridge.forget_session(name)

    async def _first_code(self, name: str) -> str:
        """The session's first QR code, once it has connected to WhatsApp
        far enough to be given one. Raises :class:`TimeoutError` when it
        offers none in time."""
        async with asyncio.timeout(_FIRST_CODE_SECONDS):
            while (code := await self._bridge.qr_content(name)) is None:
                await asyncio.sleep(_FIRST_CODE_PAUSE_SECONDS)
        return code
