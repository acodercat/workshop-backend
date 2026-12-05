"""The iLink bot API's HTTP calls.

Every call is a JSON request to ``{base}/ilink/bot/{name}``. An account's
calls carry its bot token and go to the base URL WeChat named when the
account was connected; the two login calls carry none and go to the default.

A call answers with ``ret`` (and sometimes ``errcode``): zero or absent is
success, :data:`SESSION_EXPIRED` means the token no longer works, and
anything else is a refusal this module cannot name further — WeChat
documents none of them.
"""

import base64
import secrets
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.integrations.im.payload import as_int

DEFAULT_BASE_URL = "https://ilinkai.weixin.qq.com"

# What the API is told we are. It serves the client version it is told, so
# these stay what the reference clients send.
_CHANNEL_VERSION = "2.4.9"
_BOT_AGENT = "OpenClaw"
_APP_ID = "bot"
# ``major << 16 | minor << 8 | patch`` of the version above.
_CLIENT_VERSION = str(2 << 16 | 4 << 8 | 9)
_BASE_INFO = {"channel_version": _CHANNEL_VERSION, "bot_agent": _BOT_AGENT}

# The kind of bot a QR code is asked for.
_BOT_TYPE = "3"

SESSION_EXPIRED = -14

# Item and message kinds, as the API numbers them.
TEXT_ITEM = 1
VOICE_ITEM = 3
USER_MESSAGE = 1
_BOT_MESSAGE = 2
_FINISHED = 2

# How long WeChat holds a poll open when it says nothing else, and how much
# longer we wait before taking the request for lost.
LONG_POLL_SECONDS = 35.0
_LONG_POLL_GRACE_SECONDS = 10.0
_CALL_SECONDS = 15.0


# The domain every WeChat host is under. An account's calls carry its bot
# token to the address WeChat named at login, and a login may be sent on to
# another host: both come from an answer, so neither is followed off it.
_WECHAT_DOMAIN = "qq.com"


class UntrustedHost(Exception):
    """An answer named a host that is not WeChat's, or one not on HTTPS."""


def wechat_base_url(address: str) -> str:
    """``address`` — a base URL, or a bare host — as an HTTPS base URL, if
    it is one of WeChat's. Raises :class:`UntrustedHost` otherwise."""
    url = urlsplit(address if "://" in address else f"https://{address}")
    host = (url.hostname or "").lower()
    if url.scheme != "https" or not (host == _WECHAT_DOMAIN or host.endswith(f".{_WECHAT_DOMAIN}")):
        raise UntrustedHost(f"not a WeChat address: {address!r}")
    return f"https://{url.netloc}{url.path}".rstrip("/")


class WeixinRefused(Exception):
    """The API answered a call with a failure code."""

    def __init__(self, call: str, code: int, message: str) -> None:
        super().__init__(f"{call}: {code} {message}")
        self.code = code


@dataclass(frozen=True)
class BotAuth:
    """What an account's calls are made with: its bot token, and the
    address WeChat serves it from."""

    token: str
    base_url: str


def open_http(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    """A client for the API. ``transport`` is for tests."""
    return httpx.AsyncClient(transport=transport, timeout=_CALL_SECONDS)


async def fetch_qrcode(http: httpx.AsyncClient) -> tuple[str, str]:
    """Ask for a login QR code. Returns its id, for polling, and what to
    show the user to scan."""
    answer = await _post(
        http,
        None,
        f"get_bot_qrcode?bot_type={_BOT_TYPE}",
        {"local_token_list": []},
        base_url=DEFAULT_BASE_URL,
    )
    return str(answer["qrcode"]), str(answer["qrcode_img_content"])


async def qrcode_status(
    http: httpx.AsyncClient, base_url: str, qrcode: str, *, wait_seconds: float
) -> dict[str, Any]:
    """Where a QR login stands. WeChat holds the request open until
    something changes; ``wait_seconds`` is how long we let it. No change in
    that time is the status ``wait``."""
    try:
        response = await http.get(
            _url(base_url, "get_qrcode_status"),
            params={"qrcode": qrcode},
            headers=_common_headers(),
            timeout=wait_seconds,
        )
    except httpx.ReadTimeout:
        # Held past our patience. Any other timeout — connecting, say — is
        # WeChat out of reach, and raised as such.
        return {"status": "wait"}
    response.raise_for_status()
    return _json(response)


async def get_updates(
    http: httpx.AsyncClient, auth: BotAuth, cursor: str, *, hold_seconds: float
) -> dict[str, Any]:
    """Poll for messages after ``cursor``. WeChat holds the request for
    about ``hold_seconds`` when there are none; a poll that outlasts it
    answers as an empty one."""
    try:
        return await _post(
            http,
            auth,
            "getupdates",
            {"get_updates_buf": cursor, "base_info": _BASE_INFO},
            timeout=hold_seconds + _LONG_POLL_GRACE_SECONDS,
        )
    except httpx.ReadTimeout:
        # Held past our patience: an empty poll. Any other timeout is
        # WeChat out of reach, and raised as such.
        return {"msgs": [], "get_updates_buf": cursor}


async def send_text(
    http: httpx.AsyncClient,
    auth: BotAuth,
    *,
    to_user_id: str,
    context_token: str,
    client_id: str,
    text: str,
) -> None:
    """Send one text message from the bot to a user who has messaged it."""
    message = {
        "to_user_id": to_user_id,
        "client_id": client_id,
        "message_type": _BOT_MESSAGE,
        "message_state": _FINISHED,
        "item_list": [{"type": TEXT_ITEM, "text_item": {"text": text}}],
        "context_token": context_token,
    }
    await _post(http, auth, "sendmessage", {"msg": message, "base_info": _BASE_INFO})


async def _post(
    http: httpx.AsyncClient,
    auth: BotAuth | None,
    call: str,
    body: dict[str, Any],
    *,
    base_url: str | None = None,
    timeout: float = _CALL_SECONDS,
) -> dict[str, Any]:
    headers = _common_headers() | {
        "AuthorizationType": "ilink_bot_token",
        # A random number per request, as the reference clients send.
        "X-WECHAT-UIN": base64.b64encode(str(secrets.randbits(32)).encode()).decode(),
    }
    if auth is not None:
        headers["Authorization"] = f"Bearer {auth.token}"
    address = base_url or (auth.base_url if auth else DEFAULT_BASE_URL)
    response = await http.post(_url(address, call), json=body, headers=headers, timeout=timeout)
    response.raise_for_status()
    answer = _json(response)
    raw_code = answer.get("ret") or answer.get("errcode") or 0
    code = as_int(raw_code)
    if code is None:
        # Not an answer the API gives: as unreadable as a page in its place.
        raise httpx.DecodingError(f"unreadable code {raw_code!r}", request=response.request)
    if code:
        raise WeixinRefused(call.split("?")[0], code, str(answer.get("errmsg") or ""))
    return answer


def _common_headers() -> dict[str, str]:
    return {"iLink-App-Id": _APP_ID, "iLink-App-ClientVersion": _CLIENT_VERSION}


def _url(base_url: str, call: str) -> str:
    return f"{base_url.rstrip('/')}/ilink/bot/{call}"


def _json(response: httpx.Response) -> dict[str, Any]:
    """The body as a JSON object. Anything else — an error page a proxy
    put in its place — is a failure to reach the API, like any other."""
    try:
        answer = response.json()
    except ValueError:
        raise httpx.DecodingError("not JSON", request=response.request) from None
    if not isinstance(answer, dict):
        raise httpx.DecodingError("not a JSON object", request=response.request)
    return answer
