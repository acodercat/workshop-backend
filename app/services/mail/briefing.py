"""What the agent is told about the emails a message points it at.

On the mail page the user ticks emails of theirs; the message carries each
as its mailbox and message id. The agent is told, in a ``<system-reminder>``
carried on the turn (``session_turn.reminders``), which they are and to read
them with the worker's ``email_read`` before it answers. The worker forwards
the text verbatim. English, like the rest of the agent's system-side text.

Pure: no I/O. The ids are held to a plain charset by the request schema, and
the subjects — the client's — are never part of it.
"""

from collections.abc import Sequence

from app.integrations.mail.protocol import MailProvider


def render_mail_reminder(messages: Sequence[tuple[MailProvider, str]]) -> str:
    """The reminder for a message about ``messages``, each a mailbox's
    provider and a message id in it."""
    listed = ", ".join(
        f"(provider={provider.lower()}, message_id={message_id})"
        for provider, message_id in messages
    )
    return (
        f"The user's message is about these emails of theirs: {listed}. "
        "Read each with email_read before you answer, rather than searching "
        "for them or asking which emails they mean. To answer one, draft the "
        "reply with email_draft (reply_to its message_id); the user sends it."
    )
