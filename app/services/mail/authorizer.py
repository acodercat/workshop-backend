"""The mailbox authorizer this deployment uses, and the providers it offers.

The one place an implementation of
:class:`~app.integrations.mail.protocol.MailAuthorizer` is chosen; the rest
of :mod:`app.services.mail` reaches it through :func:`mail_authorizer` and
never names Composio.
"""

from functools import lru_cache

from composio import Composio

from app.integrations.mail.composio import ComposioMailAuthorizer
from app.integrations.mail.protocol import MailAuthorizer, MailProvider
from config import settings


@lru_cache(maxsize=1)
def mail_authorizer() -> MailAuthorizer | None:
    """The authorizer, or None where mailboxes are not set up: without the
    key, or without a page to send the user back to once they consent."""
    if not settings.composio_api_key or not settings.mail_authorization_return_url:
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
    return ComposioMailAuthorizer(Composio(api_key=settings.composio_api_key), auth_config_ids)


def offered_providers() -> tuple[MailProvider, ...]:
    """The providers a user can connect a mailbox on, in the enum's order —
    the order the connectors page lists them in."""
    authorizer = mail_authorizer()
    if authorizer is None:
        return ()
    return tuple(provider for provider in MailProvider if authorizer.offers(provider))
