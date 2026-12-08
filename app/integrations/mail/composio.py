"""Mailboxes held by Composio: which toolkit serves each provider, at which
version, and what a grant read back means for mail.

One *auth config* per provider, created once
(``scripts/create_mail_auth_configs.py``), names which OAuth app a user
consents to. Granting is the shared flow
(:mod:`app.services.composio_grants`); what is mail's own is the judgement
on top — whether a grant can read the mailbox, and the address it names.
"""

import re
from collections.abc import Mapping
from typing import Any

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


# A provider's 403 for a grant without the permission, as opposed to its
# 403 for a rate limit (Gmail's ``userRateLimitExceeded``): only the first
# is mended by connecting again.
_MISSING_PERMISSION = re.compile(r"insufficient|scope|access ?is ?denied|accessdenied", re.I)


def provider_status(result: Mapping[str, Any]) -> int | None:
    """The provider's HTTP status for a tool call that did not succeed,
    which Composio puts in ``data.status_code``; None when the provider's
    answer never arrived."""
    data = result.get("data")
    status = data.get("status_code") if isinstance(data, dict) else None
    return status if isinstance(status, int) else None


def grant_refused(result: Mapping[str, Any]) -> bool:
    """Whether a tool call that did not succeed was refused for the grant —
    revoked, lapsed, or without the permission — rather than for the
    request. Without a provider status, Composio could not refresh the
    grant's token, which OAuth's ``invalid_grant`` says the user revoked.
    The provider's error text is read but not kept: it can quote the
    message and the mailbox."""
    status = provider_status(result)
    error = str(result.get("error") or "")
    if status == 401 or (status == 403 and _MISSING_PERMISSION.search(error)):
        return True
    return status is None and "invalid_grant" in error


def can_read_mail(provider: MailProvider, account: ConnectedAccount) -> bool:
    """Whether ``account`` covers the mailbox: active is not enough, since
    the consent page lets the user finish with the mail permission
    unticked."""
    return not granted_scopes(account.data.get("scope")).isdisjoint(_MAIL_SCOPES[provider])


def mailbox_address(account: ConnectedAccount) -> str | None:
    """The mailbox's address as the provider reported it, if it did."""
    display_name = account.data.get("displayName")
    return display_name if isinstance(display_name, str) and display_name else None
