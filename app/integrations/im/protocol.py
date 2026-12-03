"""The contract between the application and a chat platform's adapter.

Everything a platform does differently is expressed here as data or as a
method an adapter implements, so the code that decides what a message means
has no ``if platform == …`` in it.

Two tokens are opaque to everyone but the adapter that issued them:

- ``reply_context`` — what the platform wants handed back with a reply to
  the latest message of a chat (WeChat's ``context_token``, WeCom's
  ``req_id``). The application stores the latest one per chat and returns it
  in :class:`Recipient`.
- the *cursor* — where a polled feed was read up to. An adapter that polls
  reports it through :meth:`InboundSink.checkpoint` and is given it back
  when the channel is next opened; one that is pushed to never reports any.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol, runtime_checkable

# An account's secrets, as the adapter that connected it wants them back.
# The application encrypts and stores it and never reads a field.
Credential = Mapping[str, str]


class Platform(StrEnum):
    """The platforms an adapter exists for. Values are the Postgres
    ``im_platform`` enum's."""

    WEIXIN = "WEIXIN"
    WECOM = "WECOM"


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
        adapter may acknowledge it to the platform."""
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
        otherwise :class:`ChannelUnavailable`."""
        ...


# ── How a platform fails ────────────────────────────────────────────────────


class ChannelError(Exception):
    """A platform refused or could not be reached. Adapters raise one of
    the four subclasses; the application acts on which."""


class ChannelUnavailable(ChannelError):
    """Not now — the network, a rate limit, a platform outage. Trying again
    later may work."""


class ChannelRejected(ChannelError):
    """Not this message — the platform will never take it (its reply window
    has closed, the chat is gone). Trying again cannot work."""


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
    confirm in the app."""

    scanned: bool


@dataclass(frozen=True)
class QrExpired:
    """The code can no longer be used; the user starts again."""


@runtime_checkable
class QrConnect(Protocol):
    """Connect by scanning a QR code with the platform's app."""

    async def begin(self) -> QrChallenge: ...

    async def poll(self, handle: str) -> QrPending | QrExpired | Connected:
        """Ask the platform once where the attempt stands. May wait a few
        seconds for a change before answering :class:`QrPending`."""
        ...


@dataclass(frozen=True)
class SecretField:
    """One value a user enters to connect an account. ``masked``: it is a
    secret proper, and the page hides it as it is typed."""

    name: str
    masked: bool


@runtime_checkable
class SecretConnect(Protocol):
    """Connect with secrets the user copies from the platform's console."""

    @property
    def fields(self) -> tuple[SecretField, ...]:
        """What the user enters, in the order the page asks for it."""
        ...

    def parse(self, values: Mapping[str, str]) -> Connected:
        """Check ``values`` are well-formed and read the account from them.
        Raises :class:`CredentialMalformed`. Whether the platform accepts
        them is learned when the channel connects."""
        ...


class CredentialMalformed(Exception):
    """Secrets a user entered cannot be a credential — one is missing or
    not of the platform's shape."""


@dataclass(frozen=True)
class PlatformSpec:
    """Everything the application needs to offer one platform."""

    platform: Platform
    connect: QrConnect | SecretConnect
    # Open a channel for an account: its credential, and the cursor its
    # last channel reported (``None`` when it never has).
    open_channel: Callable[[Credential, str | None], ChatChannel]
