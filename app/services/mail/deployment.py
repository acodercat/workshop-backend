"""What this deployment holds mailboxes through: the authorizer that grants
access, the outbox that sends on it, and the providers offered.

The one place an implementation of
:class:`~app.integrations.mail.protocol.MailAuthorizer` and
:class:`~app.integrations.mail.protocol.MailOutbox` is chosen; the rest of
:mod:`app.services.mail` reaches them through :func:`mail_authorizer` and
:func:`mail_outbox` and never names Composio. Both run on one Composio client pinned at the
mail toolkits' versions, since the outbox runs tools; the user a grant is
made under is the deployment's one Composio name for them
(:func:`authorizer_user_id`).
"""

from functools import lru_cache

from composio import Composio

from app.integrations.composio.client import pinned_composio
from app.integrations.mail.composio import TOOLKIT_VERSIONS, ComposioMailAuthorizer
from app.integrations.mail.composio_outbox import ComposioMailOutbox
from app.integrations.mail.protocol import MailAuthorizer, MailOutbox, MailProvider
from app.services.composio import composio_user_id
from config import settings


@lru_cache(maxsize=1)
def _mail_client() -> Composio | None:
    """The client mailboxes run on, or None without the key."""
    if not settings.composio_api_key:
        return None
    return pinned_composio(settings.composio_api_key, TOOLKIT_VERSIONS)


def authorizer_user_id(user_id: int) -> str:
    """The name a user's grants are made under at the authorizer: the one
    their every Composio grant is made under, so one person is one
    Composio user whichever feature granted what."""
    return composio_user_id(user_id)


@lru_cache(maxsize=1)
def mail_authorizer() -> MailAuthorizer | None:
    """The authorizer, or None where mailboxes are not set up: without the
    key, or without a page to send the user back to once they consent."""
    client = _mail_client()
    if client is None or not settings.mail_authorization_return_url:
        return None
    auth_config_ids = {
        provider: config_id
        for provider, config_id in (
            (MailProvider.GMAIL, settings.composio_gmail_auth_config_id),
            (MailProvider.OUTLOOK, settings.composio_outlook_auth_config_id),
        )
        if config_id
    }
    if not auth_config_ids:
        return None
    return ComposioMailAuthorizer(client, auth_config_ids)


@lru_cache(maxsize=1)
def mail_outbox() -> MailOutbox | None:
    """The outbox, or None without the key — where no mailbox can have
    been connected either."""
    client = _mail_client()
    return None if client is None else ComposioMailOutbox(client)


def offered_providers() -> tuple[MailProvider, ...]:
    """The providers a user can connect a mailbox on, in the enum's order —
    the order the connectors page lists them in."""
    authorizer = mail_authorizer()
    if authorizer is None:
        return ()
    return tuple(provider for provider in MailProvider if authorizer.offers(provider))
