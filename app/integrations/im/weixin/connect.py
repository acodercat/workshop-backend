"""Connecting a WeChat account by QR code.

``begin`` asks WeChat for a code; the user scans it and confirms in the
app; ``poll`` asks where that stands and, once confirmed, returns the bot's
token together with who scanned — the account's owner.

The handle carries the code's id and nothing else: every poll starts from
the default address and follows WeChat's redirect if it gives one, so no
state is kept between polls.
"""

import httpx

from app.integrations.im.protocol import (
    ChannelUnavailable,
    Connected,
    QrChallenge,
    QrExpired,
    QrPending,
)
from app.integrations.im.weixin import api

# The credential's fields.
TOKEN = "token"
BASE_URL = "base_url"

# How long one poll lets WeChat hold the request: short enough for the
# page's own request not to time out behind it.
_POLL_WAIT_SECONDS = 20.0


class WeixinConnect:
    """:class:`~app.integrations.im.protocol.QrConnect` for WeChat."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def begin(self) -> QrChallenge:
        try:
            async with api.open_http(self._transport) as http:
                qrcode, shown = await api.fetch_qrcode(http)
        except (httpx.HTTPError, api.WeixinRefused, KeyError) as failure:
            raise ChannelUnavailable(f"no QR code from WeChat: {failure!r}") from None
        return QrChallenge(qr_content=shown, handle=qrcode)

    async def poll(self, handle: str) -> QrPending | QrExpired | Connected:
        try:
            async with api.open_http(self._transport) as http:
                status = await self._status(http, api.DEFAULT_BASE_URL, handle)
                if status.get("status") == "scaned_but_redirect" and status.get("redirect_host"):
                    # The login moved to another host; ask there.
                    redirect = api.wechat_base_url(str(status["redirect_host"]))
                    status = await self._status(http, redirect, handle)
            return _outcome(status)
        except httpx.HTTPError as failure:
            raise ChannelUnavailable(f"WeChat did not answer: {failure!r}") from None
        except api.UntrustedHost as failure:
            raise ChannelUnavailable(str(failure)) from None

    async def abandon(self, handle: str) -> None:
        """WeChat keeps nothing for an unscanned code."""

    async def _status(self, http: httpx.AsyncClient, base_url: str, qrcode: str) -> dict:
        return await api.qrcode_status(http, base_url, qrcode, wait_seconds=_POLL_WAIT_SECONDS)


def _outcome(status: dict) -> QrPending | QrExpired | Connected:
    match status.get("status"):
        case "confirmed" if status.get("ilink_bot_id") and status.get("bot_token"):
            return Connected(
                credential={
                    TOKEN: str(status["bot_token"]),
                    BASE_URL: api.wechat_base_url(
                        str(status.get("baseurl") or api.DEFAULT_BASE_URL)
                    ),
                },
                account_id=str(status["ilink_bot_id"]),
                owner_id=str(status["ilink_user_id"]) if status.get("ilink_user_id") else None,
            )
        case "wait":
            return QrPending(scanned=False)
        case "scaned" | "scaned_but_redirect":
            return QrPending(scanned=True)
        case _:
            # Expired, blocked, bound elsewhere, or asking for a pairing
            # code this page has no field for: the user starts again.
            return QrExpired()
