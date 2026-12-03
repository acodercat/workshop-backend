"""WeCom (企业微信) smart bots, over the long-connection API.

A user creates a bot in WeCom, switches it to API mode with a long
connection, and enters its Bot ID and Secret here. We then hold one
WebSocket to WeCom per bot: messages arrive on it, and replies leave on it.

- :mod:`.frames` — the JSON frames of the protocol, built and read.
- :mod:`.channel` — the connection: subscribe, heartbeat, receive, send.
- :mod:`.connect` — connecting a bot with the secrets a user enters.

Protocol reference: https://developer.work.weixin.qq.com/document/path/101463
"""

from app.integrations.im.protocol import Credential, Platform, PlatformSpec
from app.integrations.im.wecom.channel import WecomChannel
from app.integrations.im.wecom.connect import WecomConnect


def _open_channel(credential: Credential, _cursor: str | None) -> WecomChannel:
    # WeCom pushes; there is no feed position to resume from.
    return WecomChannel(credential)


SPEC = PlatformSpec(platform=Platform.WECOM, connect=WecomConnect(), open_channel=_open_channel)
