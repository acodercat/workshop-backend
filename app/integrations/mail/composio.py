"""Mailbox access held by Composio.

Composio owns OAuth apps that Google and Microsoft have already verified,
so a deployment can offer Gmail and Outlook without registering and
verifying apps of its own. One *auth config* per provider, created once
(``scripts/create_mail_auth_configs.py``), names which app a user consents
to; each grant becomes a *connected account* (``ca_…``) that Composio keeps
the tokens of and refreshes.

The SDK is synchronous, so every call runs in a worker thread rather than
on the event loop.
"""

import asyncio
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

import composio_client
from composio import Composio
from composio.exceptions import ComposioError

from app.integrations.mail.protocol import (
    MailAccess,
    MailAuthorizerError,
    MailProvider,
    PendingGrant,
)

_T = TypeVar("_T")

# Each provider's consent page lets the user untick the mail permission and
# still finish. Any one of these granted is enough to read the mailbox.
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

    def __init__(self, api_key: str, auth_config_ids: Mapping[MailProvider, str]) -> None:
        self._client = Composio(api_key=api_key)
        self._auth_config_ids = dict(auth_config_ids)
        self._providers_by_config = {config: p for p, config in self._auth_config_ids.items()}

    def offers(self, provider: MailProvider) -> bool:
        return provider in self._auth_config_ids

    async def begin(self, owner_id: str, provider: MailProvider, return_url: str) -> PendingGrant:
        request = await self._call(
            lambda: self._client.connected_accounts.link(
                owner_id,
                self._auth_config_ids[provider],
                callback_url=return_url,
                # A reconnect starts while the old access is still active; it
                # is revoked once the new one is recorded.
                allow_multiple=True,
            )
        )
        if not request.redirect_url:
            raise MailAuthorizerError("Composio returned no authorization URL")
        return PendingGrant(access_id=request.id, authorization_url=request.redirect_url)

    async def read(self, access_id: str) -> MailAccess:
        account = await self._call(lambda: self._client.connected_accounts.get(access_id))
        provider = self._providers_by_config.get(account.auth_config.id)
        data: Mapping[str, Any] = account.data or {}
        granted = {scope.lower() for scope in str(data.get("scope") or "").split()}
        display_name = data.get("displayName")
        return MailAccess(
            access_id=account.id,
            owner_id=account.user_id,
            active=account.status == "ACTIVE",
            can_read_mail=provider is not None
            and not granted.isdisjoint(scope.lower() for scope in _MAIL_SCOPES[provider]),
            address=display_name if isinstance(display_name, str) and display_name else None,
        )

    async def revoke(self, access_id: str) -> None:
        # Revoking withdraws the tokens at the provider where the toolkit
        # supports it; deleting makes Composio forget the connection either
        # way. Only the delete decides success: revocation is refused for an
        # access already revoked, which a second disconnect must not fail on.
        try:
            await self._call(lambda: self._client.connected_accounts.revoke(access_id))
        except MailAuthorizerError:
            pass
        await self._call(lambda: self._client.connected_accounts.delete(access_id))

    async def _call(self, call: Callable[[], _T]) -> _T:
        try:
            return await asyncio.to_thread(call)
        # The SDK's own errors, and those of the HTTP client it wraps.
        except (ComposioError, composio_client.ComposioError) as error:
            raise MailAuthorizerError(f"{type(error).__name__}: {error}") from error
