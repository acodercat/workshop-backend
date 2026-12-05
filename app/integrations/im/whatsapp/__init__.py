"""WhatsApp, as a device linked to the user's own account.

A user scans a QR code with WhatsApp (Linked devices), which makes us one
of their account's devices. There is no bot to talk to: they write in their
own "Message yourself" chat, and the answer appears there. Nobody else's
messages are taken — a linked device is sent all of the account's chats,
and everything but that one chat is dropped where it arrives.

We do not speak WhatsApp's protocol. A **bridge** does — a WAHA server
(https://waha.devlike.pro, GOWS engine; ``deploy/whatsapp-bridge``) that
holds one *session* per linked account, keys included, and this package is
its client:

- :mod:`.bridge` — the bridge's HTTP calls.
- :mod:`.events` — the bridge's WebSocket events, read into what the
  channel acts on.
- :mod:`.connect` — linking an account by QR code.
- :mod:`.channel` — one account's feed and its way out.
- :mod:`.sweep` — forgetting sessions nothing names any more.

Linking this way is not something WhatsApp offers to third parties: it may
restrict an account for it, and the bridge follows a protocol WhatsApp
changes without notice. What the bridge accepts stays inside this package.
"""

from collections.abc import Collection

from app.integrations.im.pieces import SentPieces
from app.integrations.im.protocol import ChannelUnavailable, Credential, Platform, PlatformSpec
from app.integrations.im.whatsapp.bridge import Bridge, BridgeError
from app.integrations.im.whatsapp.channel import WhatsappChannel
from app.integrations.im.whatsapp.connect import SESSION, WhatsappConnect
from app.integrations.im.whatsapp.sweep import SessionSweeper


def spec(bridge: Bridge) -> PlatformSpec:
    """WhatsApp through ``bridge``."""

    def open_channel(
        credential: Credential, _cursor: str | None, sent: SentPieces
    ) -> WhatsappChannel:
        # The bridge pushes; there is no feed position to resume from.
        return WhatsappChannel(bridge, credential, sent)

    async def release(credential: Credential) -> None:
        # Otherwise the device stays linked on the user's phone, and the
        # bridge goes on receiving their chats.
        try:
            await bridge.forget_session(credential[SESSION])
        except BridgeError as failure:
            raise ChannelUnavailable(f"the session was not forgotten: {failure}") from None

    sweeper = SessionSweeper(bridge)

    async def sweep(credentials: Collection[Credential], handles: Collection[str]) -> None:
        try:
            await sweeper(credentials, handles)
        except BridgeError as failure:
            raise ChannelUnavailable(f"the sessions were not swept: {failure}") from None

    return PlatformSpec(
        platform=Platform.WHATSAPP,
        connect=WhatsappConnect(bridge),
        open_channel=open_channel,
        release=release,
        sweep=sweep,
    )


__all__ = ["Bridge", "spec"]
