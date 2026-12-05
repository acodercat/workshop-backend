"""Mailbox access held by Composio.

Composio owns OAuth apps that Google and Microsoft have already verified,
so a deployment can offer Gmail and Outlook without registering and
verifying apps of its own. One *auth config* per provider, created once
(``scripts/create_mail_auth_configs.py``), names which app a user consents
to; each grant becomes a *connected account* (``ca_…``) that Composio keeps
the tokens of and refreshes.

The SDK is synchronous, so every call runs in a worker thread rather than
on the event loop.

One client, made by :func:`pinned_composio`, serves the authorizer here and
the outbox (:mod:`app.integrations.mail.composio_outbox`).
"""

import asyncio
from collections.abc import Callable, Mapping
from typing import Any, TypeVar

import composio_client
from composio import Composio
from composio.exceptions import ComposioError

from app.integrations.mail.protocol import (
    MailAuthorizerError,
    MailGrant,
    MailProvider,
    PendingGrant,
)

_T = TypeVar("_T")

# The toolkit versions every tool is run at, pinned so that an upstream change
# to a tool's arguments cannot reach a running deployment unannounced. A
# tool's slug belongs to its version (Outlook's lost a doubled prefix along
# the way), so the outbox's slugs are written against these. The worker pins
# the same versions for the tools it reads with.
TOOLKIT_VERSIONS: Mapping[str, str] = {"gmail": "20261125_00", "outlook": "20261204_00"}


def pinned_composio(api_key: str) -> Composio:
    """The deployment's Composio client, at the pinned toolkit versions."""
    return Composio(api_key=api_key, toolkit_versions=dict(TOOLKIT_VERSIONS))


async def call_composio(call: Callable[[], _T], failure: Callable[[Exception], Exception]) -> _T:
    """Run a synchronous SDK ``call`` off the event loop. Its errors — the
    SDK's own and those of the HTTP client it wraps — become ``failure``'s,
    which is how each caller speaks of them: the authorizer and the outbox
    fail in different terms."""
    try:
        return await asyncio.to_thread(call)
    except (ComposioError, composio_client.ComposioError) as error:
        raise failure(error) from error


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
        self._client = client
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
                # A reconnect starts while the old grant is still active; it
                # is revoked once the new one is recorded.
                allow_multiple=True,
            )
        )
        if not request.redirect_url:
            raise MailAuthorizerError("Composio returned no authorization URL")
        return PendingGrant(grant_id=request.id, authorization_url=request.redirect_url)

    async def read(self, grant_id: str) -> MailGrant:
        account = await self._call(lambda: self._client.connected_accounts.get(grant_id))
        provider = self._providers_by_config.get(account.auth_config.id)
        data: Mapping[str, Any] = account.data or {}
        display_name = data.get("displayName")
        return MailGrant(
            owner_id=account.user_id,
            active=account.status == "ACTIVE" and not account.is_disabled,
            can_read_mail=provider is not None
            and not _granted_scopes(data.get("scope")).isdisjoint(_MAIL_SCOPES[provider]),
            address=display_name if isinstance(display_name, str) and display_name else None,
        )

    async def revoke(self, grant_id: str) -> None:
        # Revoking withdraws the tokens at the provider where the toolkit
        # supports it; deleting makes Composio forget the connection either
        # way. Only the delete decides success: revocation is refused for a
        # grant already revoked, which a second disconnect must not fail on.
        try:
            await self._call(lambda: self._client.connected_accounts.revoke(grant_id))
        except MailAuthorizerError:
            pass
        await self._call(lambda: self._client.connected_accounts.delete(grant_id))

    async def _call(self, call: Callable[[], _T]) -> _T:
        return await call_composio(
            call, lambda error: MailAuthorizerError(f"{type(error).__name__}: {error}")
        )


def _granted_scopes(scope: object) -> frozenset[str]:
    """The scopes a grant reports, lower-cased. Composio passes on what the
    provider's token endpoint said: OAuth's space-separated string, or —
    for some providers — a list."""
    if isinstance(scope, str):
        return frozenset(part.lower() for part in scope.split())
    if isinstance(scope, list):
        return frozenset(part.lower() for part in scope if isinstance(part, str))
    return frozenset()
