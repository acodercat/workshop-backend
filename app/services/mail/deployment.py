"""What this deployment offers for mailboxes: the providers a user can
connect, the auth config each is granted through, and the outbox that sends
on those grants.

The one place the :class:`~app.integrations.mail.protocol.MailOutbox`
implementation is chosen. It runs tools, so it is on a client of its own
pinned at the mail toolkits' versions; granting needs no version and uses
the shared client (:mod:`app.services.composio_grants`).
"""

from functools import lru_cache

from composio import Composio

from app.integrations.composio.client import pinned_composio
from app.integrations.mail.composio import TOOLKIT_VERSIONS
from app.integrations.mail.composio_outbox import ComposioMailOutbox
from app.integrations.mail.protocol import MailOutbox, MailProvider
from config import settings


@lru_cache(maxsize=1)
def _mail_client() -> Composio | None:
    """The client mail is sent on, or None without the key."""
    if not settings.composio_api_key:
        return None
    return pinned_composio(settings.composio_api_key, TOOLKIT_VERSIONS)


def auth_config_id(provider: MailProvider) -> str | None:
    """The auth config a user connects ``provider`` through, or None where
    it is not offered: without the key, without the provider's config, or
    without a page to send the user back to once they consent — an
    authorization started there could never be finished."""
    if not settings.composio_api_key or not settings.mail_authorization_return_url:
        return None
    config_id = {
        MailProvider.GMAIL: settings.composio_gmail_auth_config_id,
        MailProvider.OUTLOOK: settings.composio_outlook_auth_config_id,
    }[provider]
    return config_id or None


@lru_cache(maxsize=1)
def mail_outbox() -> MailOutbox | None:
    """The outbox, or None without the key — where no mailbox can have
    been connected either."""
    client = _mail_client()
    return None if client is None else ComposioMailOutbox(client)


def offered_providers() -> tuple[MailProvider, ...]:
    """The providers a user can connect a mailbox on, in the enum's order —
    the order the connectors page lists them in."""
    return tuple(provider for provider in MailProvider if auth_config_id(provider) is not None)
