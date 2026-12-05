"""The contract between the application and a chat platform's adapter.

Everything a platform does differently is expressed here as data or as a
method an adapter implements, so the code that decides what a message means
has no ``if platform == …`` in it.

Two tokens are opaque to everyone but the adapter that issued them:

- ``reply_context`` — what a platform wants handed back with a reply to
  the latest message of a chat (WeChat's ``context_token``), or ``None``
  where it wants nothing. The application stores the latest one per chat
  and returns it in :class:`Recipient`.
- the *cursor* — where a polled feed was read up to. An adapter that polls
  reports it through :meth:`InboundSink.checkpoint` and is given it back
  when the channel is next opened; one that is pushed to never reports any.
"""

from collections.abc import Awaitable, Callable, Collection, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol

from app.integrations.im.pieces import SentPieces

# An account's secrets, as the adapter that connected it wants them back.
# The application encrypts and stores it and never reads a field.
Credential = Mapping[str, str]


class Platform(StrEnum):
    """The platforms an adapter exists for. Values are the Postgres
    ``im_platform`` enum's."""

    WEIXIN = "WEIXIN"
    WECOM = "WECOM"
    WHATSAPP = "WHATSAPP"


# ── Messages ────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class InboundMessage:
    """One message a platform delivered to an account."""

    # The platform's id for it: stable across redelivery, so the
    # application can drop a message it has already taken.
    message_id: str
    chat_id: str
    sender_id: str
    # A one-to-one chat with the account, as against a group.
    direct: bool
    text: str
    reply_context: str | None


@dataclass(frozen=True)
class Recipient:
    """Where a message goes: a chat, and the latest ``reply_context`` the
    platform gave for it."""

    chat_id: str
    reply_context: str | None


@dataclass(frozen=True)
class OutboundMessage:
    """One message to send. ``markdown`` is the application's one format;
    the adapter turns it into what its platform shows and splits it to the
    platform's size limit. ``idempotency_key`` is the same for every attempt
    at this message — an adapter whose platform dedupes passes it on."""

    idempotency_key: str
    markdown: str


# ── A connected account ─────────────────────────────────────────────────────


class InboundSink(Protocol):
    """Where a channel puts what it receives. Implemented by the
    application."""

    async def receive(self, message: InboundMessage) -> None:
        """Take one message. Returns once it is durably taken, so the
        adapter may acknowledge it to the platform. A message it could not
        take is retried and given up on here, not raised: an adapter that
        lets an exception from it end :meth:`ChatChannel.run` reconnects,
        and one that receives apart from its connection logs it."""
        ...

    async def checkpoint(self, cursor: str) -> None:
        """Record that the feed was read up to ``cursor``."""
        ...


class ChatChannel(Protocol):
    """One connected account: its inbound feed and its way out."""

    async def run(self, sink: InboundSink) -> None:
        """Connect and deliver what arrives to ``sink``, until the
        connection ends. Never returns normally: it raises one of the
        ``Channel*`` errors below, or is cancelled."""
        ...

    async def send(self, to: Recipient, message: OutboundMessage) -> None:
        """Send one message. Usable only while :meth:`run` is connected —
        otherwise :class:`ChannelUnavailable`.

        A message too long for the platform goes as several. Sent again
        under the same idempotency key after a failure, the pieces already
        delivered for the account are not sent again
        (:class:`~app.integrations.im.pieces.SentPieces`)."""
        ...


# ── How a platform fails ────────────────────────────────────────────────────


class ChannelError(Exception):
    """A platform refused or could not be reached. Adapters raise one of
    the three subclasses; the application acts on which."""


class ChannelUnavailable(ChannelError):
    """Not now — the network, a rate limit, a refusal the platform does not
    explain. Trying again later may work; the application decides when to
    stop trying."""


class ChannelAuthExpired(ChannelError):
    """Not with this credential — the user must connect the account
    again."""


class ChannelSuperseded(ChannelError):
    """Not this connection — the platform allows one per account and
    another has taken its place."""


# ── Connecting an account ───────────────────────────────────────────────────


@dataclass(frozen=True)
class Connected:
    """An account a user has just connected."""

    credential: Credential
    # The platform's id for the account: one row per account, however
    # often it is connected.
    account_id: str
    # The platform's id for the person who connected it, when connecting
    # tells us. ``None`` when it does not: the account then answers nobody
    # until its owner claims it from inside the chat.
    owner_id: str | None


@dataclass(frozen=True)
class QrChallenge:
    """A QR code for the user to scan with the platform's app."""

    # What the QR encodes — the page draws it.
    qr_content: str
    # The adapter's own reference to this attempt, handed back to ``poll``.
    handle: str


@dataclass(frozen=True)
class QrPending:
    """Not confirmed yet. ``scanned``: the user has scanned and has yet to
    confirm in the app. ``qr_content``: a code that replaces the one being
    shown, from a platform whose code changes while the user is getting to
    it; ``None`` when there is none newer — the one shown stands."""

    scanned: bool
    qr_content: str | None = None


@dataclass(frozen=True)
class QrExpired:
    """The code can no longer be used; the user starts again."""


class QrConnect(Protocol):
    """Connect by scanning a QR code with the platform's app."""

    async def begin(self) -> QrChallenge: ...

    async def poll(self, handle: str) -> QrPending | QrExpired | Connected:
        """Ask the platform once where the attempt stands. May wait a few
        seconds for a change before answering :class:`QrPending`."""
        ...

    async def abandon(self, handle: str) -> None:
        """Let go of an attempt that will not become an account — walked
        away from, or scanned and then refused — so the platform keeps
        nothing for it. One already over is fine. Raises
        :class:`ChannelUnavailable` when the platform cannot be told."""
        ...


async def nothing_to_release(_credential: Credential) -> None:
    """:attr:`PlatformSpec.release` for a platform that keeps nothing of an
    account beyond the credential itself."""


@dataclass(frozen=True)
class PlatformSpec:
    """Everything the application needs to offer one platform."""

    platform: Platform
    connect: QrConnect
    # Open a channel for an account: its credential, the cursor its last
    # channel reported (``None`` when it never has), and the account's
    # record of answers delivered in part — the same one for each of its
    # channels, so a reconnect does not send those pieces again.
    open_channel: Callable[[Credential, str | None, SentPieces], ChatChannel]
    # Give up what the platform holds for an account the user disconnected
    # or connected anew — a session kept on their behalf, a linked device.
    # Raises :class:`ChannelUnavailable` when the platform cannot be told.
    release: Callable[[Credential], Awaitable[None]]
    # For a platform that keeps things on our behalf beyond what an account
    # or attempt names: let go of everything that is neither one of these
    # accounts' credentials nor one of these live attempts' handles. Called
    # now and then; ``None`` for a platform that keeps nothing. Raises
    # :class:`ChannelUnavailable` when the platform cannot be reached.
    sweep: Callable[[Collection[Credential], Collection[str]], Awaitable[None]] | None = None
