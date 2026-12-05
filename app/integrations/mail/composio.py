"""Mailbox access held by Composio.

One *auth config* per provider, created once
(``scripts/create_mail_auth_configs.py``), names which OAuth app a user
consents to. A grant's lifecycle is the shared one
(:class:`~app.integrations.composio.accounts.ComposioAccounts`); what is
mail's own is the judgement on top — whether a grant can read the mailbox.

One client, pinned at :data:`TOOLKIT_VERSIONS`, serves the authorizer here
and the outbox (:mod:`app.integrations.mail.composio_outbox`); which one is
the deployment's choice (:mod:`app.services.mail.deployment`).
"""

from collections.abc import Awaitable, Callable, Mapping
from typing import TypeVar

from composio import Composio

from app.integrations.composio.accounts import ComposioAccounts, granted_scopes
from app.integrations.composio.client import ComposioUnavailableError
from app.integrations.mail.protocol import (
    MailAuthorizerError,
    MailGrant,
    MailProvider,
    PendingGrant,
)

_T = TypeVar("_T")

# The toolkit versions the mail tools are run at, pinned so that an upstream
# change to a tool's arguments cannot reach a running deployment unannounced.
# A tool's slug belongs to its version (Outlook's lost a doubled prefix along
# the way), so the outbox's slugs are written against these. The worker pins
# the same versions for the tools it reads with.
TOOLKIT_VERSIONS: Mapping[str, str] = {"gmail": "20261125_00", "outlook": "20261204_00"}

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


class ComposioMailAuthorizer:
    """:class:`~app.integrations.mail.protocol.MailAuthorizer` over Composio.

    ``auth_config_ids`` maps each provider offered to its auth config; a
    provider without one is not offered.
    """

    def __init__(self, client: Composio, auth_config_ids: Mapping[MailProvider, str]) -> None:
        self._accounts = ComposioAccounts(client)
        self._auth_config_ids = dict(auth_config_ids)
        self._providers_by_config = {config: p for p, config in self._auth_config_ids.items()}

    def offers(self, provider: MailProvider) -> bool:
        return provider in self._auth_config_ids

    async def begin(self, owner_id: str, provider: MailProvider, return_url: str) -> PendingGrant:
        link = await _as_mail_error(
            lambda: self._accounts.link(owner_id, self._auth_config_ids[provider], return_url)
        )
        return PendingGrant(grant_id=link.account_id, authorization_url=link.authorization_url)

    async def read(self, grant_id: str) -> MailGrant:
        account = await _as_mail_error(lambda: self._accounts.read(grant_id))
        provider = self._providers_by_config.get(account.auth_config_id)
        display_name = account.data.get("displayName")
        return MailGrant(
            owner_id=account.owner_id,
            active=account.active,
            can_read_mail=provider is not None
            and not granted_scopes(account.data.get("scope")).isdisjoint(_MAIL_SCOPES[provider]),
            address=display_name if isinstance(display_name, str) and display_name else None,
        )

    async def revoke(self, grant_id: str) -> None:
        await _as_mail_error(lambda: self._accounts.revoke(grant_id))


async def _as_mail_error(call: Callable[[], Awaitable[_T]]) -> _T:
    """``call``, with Composio's failure raised as the mail contract's."""
    try:
        return await call()
    except ComposioUnavailableError as error:
        raise MailAuthorizerError(str(error)) from error
