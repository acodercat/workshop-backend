"""The bridge's WebSocket events, read into what the channel acts on.

Every event is a JSON object with an ``event`` name, a ``payload``, and
``me`` — the linked account, once there is one. Two events matter here: a
change of the session's status, and a message on the linked account — any
message, in any of its chats, sent by anyone including the account itself.

Of those messages exactly one kind is the user talking to their agent: one
they wrote, from one of their own devices, in their own "Message yourself"
chat. Everything else is the user's private conversation and is read no
further than it takes to tell.

The bridge names a message's chat in ``from``, whoever wrote it — a message
the user sends a friend has the friend there — and marks the user's own
with ``fromMe``. (It leaves ``to`` empty.) Seen on a linked account, not
taken from the bridge's documentation.

Pure functions: no connection, no clock.
"""

import json
from dataclasses import dataclass
from typing import Any

from app.integrations.im.protocol import InboundMessage
from app.integrations.im.whatsapp.bridge import MESSAGE_EVENT, STATUS_EVENT

# A message we sent through the bridge comes back as an event too, marked so.
_SENT_BY_US = "api"


@dataclass(frozen=True)
class Account:
    """The linked account, as the bridge names it.

    ``account_id`` is its id (``<number>@c.us``). WhatsApp also addresses
    an account by a second, number-less id (its LID). ``ids`` holds every
    id that is this account's; its own chat goes by one of them — the LID,
    as the bridge names it.
    """

    account_id: str
    ids: frozenset[str]


@dataclass(frozen=True)
class SessionState:
    """Where a session stands: its status, the bridge's word for why it
    failed when it gives one, and the account it is linked as. Read from a
    status event, or from the session as the bridge returns it."""

    status: str
    reason: str | None
    account: Account | None


def state_of(session: dict[str, Any]) -> SessionState:
    """The state of a session as ``GET`` returns it."""
    return SessionState(
        status=str(session.get("status")), reason=None, account=account_of(session.get("me"))
    )


def account_of(me: Any) -> Account | None:
    """The account a session's ``me`` describes, or ``None`` while the
    session is not linked."""
    if not isinstance(me, dict) or not me.get("id"):
        return None
    ids = {str(me[field]) for field in ("id", "lid") if me.get(field)}
    return Account(account_id=str(me["id"]), ids=frozenset(ids))


def read(raw: str | bytes, account: Account | None) -> InboundMessage | SessionState | None:
    """What an event is, or ``None`` for one the channel has no use for.
    Messages are read only once the ``account`` is known — until then
    nothing can be told to be the user's own chat."""
    try:
        event = json.loads(raw)
    except ValueError:
        return None
    if not isinstance(event, dict) or not isinstance(event.get("payload"), dict):
        return None
    payload = event["payload"]
    if event.get("event") == STATUS_EVENT:
        return _session_state(payload, event.get("me"))
    if event.get("event") == MESSAGE_EVENT and account is not None:
        return _own_message(payload, account)
    return None


def _session_state(payload: dict[str, Any], me: Any) -> SessionState | None:
    status = payload.get("status")
    if not status:
        return None
    data = payload.get("data")
    reason = data.get("reason") if isinstance(data, dict) else None
    return SessionState(
        status=str(status), reason=str(reason) if reason else None, account=account_of(me)
    )


def _own_message(payload: dict[str, Any], account: Account) -> InboundMessage | None:
    """The message, if the user wrote it to themselves from a device of
    their own: theirs, and in the chat that is the account's own. One they
    wrote to anyone else, or anyone wrote to them, is not ours to take."""
    message_id, chat_id = payload.get("id"), payload.get("from")
    if (
        not message_id
        # Compared against the account's ids below: anything but a string
        # is no chat of the account's, and may not even be comparable.
        or not isinstance(chat_id, str)
        or payload.get("fromMe") is not True
        or payload.get("source") == _SENT_BY_US
        or chat_id not in account.ids
    ):
        return None
    return InboundMessage(
        message_id=str(message_id),
        chat_id=str(chat_id),
        # Whichever of its ids the bridge used, the sender is the account.
        sender_id=account.account_id,
        direct=True,
        text=str(payload.get("body") or ""),
        reply_context=None,
    )
