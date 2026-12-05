"""Forgetting sessions at the bridge that nothing on our side names.

Every session should be an account's (its credential names it) or a QR
attempt's (its handle). One that is neither is a device linked to someone's
phone that no page can unlink — left when an attempt expired after the user
scanned and walked away, say — and the bridge goes on receiving their chats.

A session is forgotten only once it has been found unnamed on **two**
sweeps in a row: between ``begin`` creating a session and the attempt being
stored, it is named by nothing, and a sweep landing there must not take it.
Sweeps run far apart, so a second one finds every new session named.

Only sessions whose names we could have made are considered: the bridge may
keep others that are not ours.
"""

from collections.abc import Collection, Iterable

from app.integrations.im.protocol import Credential
from app.integrations.im.whatsapp.bridge import Bridge
from app.integrations.im.whatsapp.connect import SESSION, is_session_name


def unnamed_sessions(
    present: Iterable[str], named: Collection[str], seen_before: Collection[str]
) -> tuple[set[str], set[str]]:
    """Of the sessions ``present`` at the bridge: those to forget now — ours,
    not ``named``, and unnamed on the sweep before too — and those to
    remember as unnamed for the next sweep."""
    unnamed = {name for name in present if is_session_name(name) and name not in named}
    return unnamed & set(seen_before), unnamed


class SessionSweeper:
    """:attr:`~app.integrations.im.protocol.PlatformSpec.sweep` for
    WhatsApp. Remembers what it found unnamed from one sweep to the next."""

    def __init__(self, bridge: Bridge) -> None:
        self._bridge = bridge
        self._unnamed: set[str] = set()

    async def __call__(self, credentials: Collection[Credential], handles: Collection[str]) -> None:
        named = {credential[SESSION] for credential in credentials} | set(handles)
        forget, self._unnamed = unnamed_sessions(
            await self._bridge.session_names(), named, self._unnamed
        )
        for name in forget:
            await self._bridge.forget_session(name)
