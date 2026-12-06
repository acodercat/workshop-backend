"""Mailboxes held by Composio: which toolkit serves each provider, at which
version, and what a grant read back means for mail.

One *auth config* per provider, created once
(``scripts/create_mail_auth_configs.py``), names which OAuth app a user
consents to. Granting is the shared flow
(:mod:`app.services.composio_grants`); what is mail's own is the judgement
on top — whether a grant can read the mailbox, and the address it names.
"""

from collections.abc import Mapping

from app.integrations.composio.accounts import ConnectedAccount, granted_scopes
from app.integrations.mail.protocol import MailProvider

# Composio's name for each provider's toolkit.
TOOLKITS: Mapping[MailProvider, str] = {
    MailProvider.GMAIL: "gmail",
    MailProvider.OUTLOOK: "outlook",
}

# The toolkit versions the mail tools are run at, pinned so that an upstream
# change to a tool's arguments cannot reach a running deployment unannounced.
# A tool's slug belongs to its version (Outlook's lost a doubled prefix along
# the way), so the outbox's slugs are written against these. The worker pins
# the same versions for the tools it reads with.
TOOLKIT_VERSIONS: Mapping[str, str] = {
    TOOLKITS[MailProvider.GMAIL]: "20261125_00",
    TOOLKITS[MailProvider.OUTLOOK]: "20261204_00",
}

# Each provider's consent page lets the user untick the mail permission and
# still finish. Any one of these granted is enough to read the mailbox.
# Compared lower-cased: Microsoft reports ``Mail.Read`` in either spelling.
_MAIL_SCOPES: Mapping[MailProvider, frozenset[str]] = {
    MailProvider.GMAIL: frozenset(
        {
            "https://mail.google.com/",
            "https://www.googleapis.com/auth/gmail.readonly",
            "https://www.googleapis.com/auth/gmail.modify",
        }
    ),
    MailProvider.OUTLOOK: frozenset(
        {
            "mail.read",
            "mail.readwrite",
            "https://graph.microsoft.com/mail.read",
            "https://graph.microsoft.com/mail.readwrite",
        }
    ),
}


def can_read_mail(provider: MailProvider, account: ConnectedAccount) -> bool:
    """Whether ``account`` covers the mailbox: active is not enough, since
    the consent page lets the user finish with the mail permission
    unticked."""
    return not granted_scopes(account.data.get("scope")).isdisjoint(_MAIL_SCOPES[provider])


def mailbox_address(account: ConnectedAccount) -> str | None:
    """The mailbox's address as the provider reported it, if it did."""
    display_name = account.data.get("displayName")
    return display_name if isinstance(display_name, str) and display_name else None
