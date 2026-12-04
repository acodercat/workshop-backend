"""WeChat (微信), over the iLink bot API a user's own account is reached by.

A user scans a QR code with WeChat, which binds a bot to their account and
gives us its token. We then poll WeChat for the messages the user sends the
bot, and answer through the same API. Only the user who scanned can message
it, and only they are answered.

- :mod:`.api` — the HTTP calls: their headers, bodies and failures.
- :mod:`.connect` — connecting by QR code.
- :mod:`.channel` — the long-poll feed and sending.

Tencent publishes no reference for this API. The requests here follow the
open-source clients that speak it (``importcjj/wechat-clawbot-client-go`` is
the one read), so what the API accepts may change without notice — which is
why everything about it stays inside this package.
"""

from app.integrations.im.protocol import Platform, PlatformSpec, nothing_to_release
from app.integrations.im.weixin.channel import WeixinChannel
from app.integrations.im.weixin.connect import WeixinConnect

SPEC = PlatformSpec(
    platform=Platform.WEIXIN,
    connect=WeixinConnect(),
    open_channel=WeixinChannel,
    release=nothing_to_release,
)
