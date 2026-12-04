"""Connecting a WeCom bot by QR code.

The user scans the code with WeCom, authorises, and creates a bot in one
step; WeCom then hands over the new bot's Bot ID and Secret. These are the
calls WeCom's own OpenClaw installer makes (``@wecom/wecom-openclaw-cli``,
``dist/utils/qrcode.js``): ``ai/qc/generate`` for the code, then
``ai/qc/query_result`` until it reports ``success``. WeCom documents neither,
so what they accept may change — which is why they stay inside this module.

The answer names the bot but not who scanned it, so an account connected
this way answers nobody until its owner claims it from inside the chat.
"""

import time
from typing import Any

import httpx

from app.integrations.im.protocol import (
    ChannelUnavailable,
    Connected,
    QrChallenge,
    QrExpired,
    QrPending,
)

# The credential's fields.
BOT_ID = "bot_id"
SECRET = "secret"

_BASE_URL = "https://work.weixin.qq.com/ai/qc"
# Who is asking, as WeCom's installer says it on Linux.
_GENERATE_PARAMS = {"source": "wecom-cli", "plat": "3"}
_SUCCESS = "success"
# WeCom reports no expiry; its installer gives up after five minutes.
_CODE_LIFETIME_SECONDS = 300
_CALL_SECONDS = 15.0


class WecomConnect:
    """:class:`~app.integrations.im.protocol.QrConnect` for WeCom.

    The handle carries when the code was issued, to tell when it has
    expired: ``"{issued_at}:{scode}"``.
    """

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def begin(self) -> QrChallenge:
        data = await self._get("generate", _GENERATE_PARAMS)
        scode, auth_url = data.get("scode"), data.get("auth_url")
        if not scode or not auth_url:
            raise ChannelUnavailable("WeCom gave no QR code")
        return QrChallenge(qr_content=str(auth_url), handle=f"{int(time.time())}:{scode}")

    async def poll(self, handle: str) -> QrPending | QrExpired | Connected:
        issued_at, scode = handle.split(":", 1)
        if time.time() - int(issued_at) > _CODE_LIFETIME_SECONDS:
            return QrExpired()
        data = await self._get("query_result", {"scode": scode})
        if data.get("status") != _SUCCESS:
            return QrPending(scanned=False)
        bot = data.get("bot_info") or {}
        bot_id, secret = bot.get("botid"), bot.get("secret")
        if not bot_id or not secret:
            raise ChannelUnavailable("WeCom reported success without the bot")
        return Connected(
            credential={BOT_ID: str(bot_id), SECRET: str(secret)},
            account_id=str(bot_id),
            owner_id=None,
        )

    async def abandon(self, handle: str) -> None:
        """WeCom keeps nothing for an unscanned code."""

    async def _get(self, call: str, params: dict[str, str]) -> dict[str, Any]:
        """One call's ``data``. A failure to reach WeCom or to read its
        answer is the platform being unavailable."""
        try:
            async with httpx.AsyncClient(transport=self._transport, timeout=_CALL_SECONDS) as http:
                response = await http.get(f"{_BASE_URL}/{call}", params=params)
                response.raise_for_status()
                payload = response.json()
        except (httpx.HTTPError, ValueError) as failure:
            raise ChannelUnavailable(f"WeCom {call}: {failure!r}") from None
        data = payload.get("data") if isinstance(payload, dict) else None
        return data if isinstance(data, dict) else {}
