"""The WhatsApp bridge's HTTP calls.

The bridge is a WAHA server. It keeps a *session* per linked account — the
account's keys and its connection to WhatsApp — under a name we choose, and
every call here names the session it is about. Calls carry the bridge's API
key.

Every failure — the bridge out of reach, an answer that is a refusal, one
that cannot be read — is a :class:`BridgeError`; callers turn it into the
protocol's errors.
"""

from enum import StrEnum
from typing import Any
from urllib.parse import quote_plus, urlencode

import httpx


class SessionStatus(StrEnum):
    """Where a session stands, as the bridge names it. The bridge has
    others (a passkey asked for, say); these are the ones acted on."""

    STARTING = "STARTING"
    SCAN_QR_CODE = "SCAN_QR_CODE"
    WORKING = "WORKING"
    FAILED = "FAILED"
    STOPPED = "STOPPED"


# The events a channel listens for.
MESSAGE_EVENT = "message.any"
STATUS_EVENT = "session.status"

_CALL_SECONDS = 20.0

# What a session keeps of the account's chats: nothing. The bridge is asked
# to relay, not to remember.
_SESSION_CONFIG = {
    "gows": {"storage": {"messages": False, "groups": False, "chats": False, "labels": False}}
}


class BridgeError(Exception):
    """A call to the bridge failed. ``status`` is the HTTP status it
    answered with, ``None`` when it gave no readable answer at all."""

    def __init__(self, call: str, detail: str, status: int | None = None) -> None:
        super().__init__(f"{call}: {detail}")
        self.status = status


class Bridge:
    """A client for one bridge. ``transport`` is for tests."""

    def __init__(
        self,
        base_url: str,
        api_key: str,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._api_key = api_key
        self._transport = transport

    async def create_session(self, name: str) -> None:
        """Create a session and start it; it then offers a QR code. Asked
        for explicitly: a session created without is left stopped."""
        await self._call(
            "POST", "/api/sessions", json={"name": name, "start": True, "config": _SESSION_CONFIG}
        )

    async def restart_session(self, name: str) -> None:
        """Start the session afresh, with the keys it has. The way up for
        one that is stopped, and the way back for one that failed."""
        await self._call("POST", f"/api/sessions/{name}/restart")

    async def session(self, name: str) -> dict[str, Any] | None:
        """The session as the bridge has it — its ``status``, and ``me``
        once linked — or ``None`` when the bridge has none by that name."""
        try:
            return await self._call("GET", f"/api/sessions/{name}")
        except BridgeError as failure:
            if failure.status == httpx.codes.NOT_FOUND:
                return None
            raise

    async def qr_content(self, name: str) -> str | None:
        """What the session's current QR code encodes, or ``None`` when it
        is not showing one."""
        try:
            answer = await self._call("GET", f"/api/{name}/auth/qr", params={"format": "raw"})
        except BridgeError as failure:
            if failure.status == httpx.codes.UNPROCESSABLE_ENTITY:
                return None
            raise
        value = answer.get("value")
        return str(value) if value else None

    async def send_text(self, name: str, chat_id: str, text: str) -> None:
        await self._call(
            "POST", "/api/sendText", json={"session": name, "chatId": chat_id, "text": text}
        )

    async def session_names(self) -> list[str]:
        """The names of every session the bridge has, running or not."""
        answer = await self._request("GET", "/api/sessions", params={"all": "true"})
        if not isinstance(answer, list):
            raise BridgeError("GET /api/sessions", "an answer that is not a list")
        return [
            str(session["name"])
            for session in answer
            if isinstance(session, dict) and session.get("name")
        ]

    async def forget_session(self, name: str) -> None:
        """Unlink the device and delete the session, keys and all. One the
        bridge does not have is already forgotten."""
        await self._call("DELETE", f"/api/sessions/{name}")

    def events_url(self, name: str) -> str:
        """Where the session's events are pushed, as a WebSocket. The bridge
        takes the key on a WebSocket only as a query parameter — a header is
        refused — so this address carries it and must not be logged."""
        query = urlencode(
            [
                ("session", name),
                ("events", STATUS_EVENT),
                ("events", MESSAGE_EVENT),
                ("x-api-key", self._api_key),
            ]
        )
        scheme, _, rest = self._base_url.partition("://")
        return f"{'wss' if scheme == 'https' else 'ws'}://{rest}/ws?{query}"

    def redact(self, text: str) -> str:
        """``text`` with the API key taken out — for an error from the
        WebSocket, whose address carries it (:meth:`events_url`) as typed
        or, as the query encodes it, escaped."""
        if not self._api_key:
            return text
        for form in {self._api_key, quote_plus(self._api_key)}:
            text = text.replace(form, "***")
        return text

    async def _call(self, method: str, path: str, **request: Any) -> dict[str, Any]:
        """A call whose answer is a JSON object, or nothing."""
        answer = await self._request(method, path, **request)
        return answer if isinstance(answer, dict) else {}

    async def _request(self, method: str, path: str, **request: Any) -> Any:
        # A connection per call, on purpose: one client serves every account
        # from every process, with no lifetime of its own to keep a pool for,
        # and the bridge is on this machine. ``trust_env`` off because it is
        # our own service: an outbound proxy from the environment is for
        # reaching the internet, not it.
        call = f"{method} {path}"
        try:
            async with httpx.AsyncClient(
                base_url=self._base_url,
                headers={"X-Api-Key": self._api_key},
                transport=self._transport,
                timeout=_CALL_SECONDS,
                trust_env=False,
            ) as http:
                response = await http.request(method, path, **request)
        except httpx.HTTPError as failure:
            raise BridgeError(call, repr(failure)) from None
        if response.is_error:
            raise BridgeError(call, response.text[:200], response.status_code)
        try:
            return response.json() if response.content else {}
        except ValueError:
            raise BridgeError(call, "an answer that is not JSON") from None
