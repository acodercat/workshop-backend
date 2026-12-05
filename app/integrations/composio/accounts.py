"""A connected account's lifecycle at Composio: start a grant, read it back,
end it.

What a grant must cover to be of use is the caller's to judge — a mailbox
needs the mail scope, an app Connector only an active grant — so
:class:`ConnectedAccount` reports what Composio says and decides nothing.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, TypeVar

from composio import Composio

from app.integrations.composio.client import (
    ComposioUnavailableError,
    call_composio,
    unavailable,
)

_T = TypeVar("_T")


@dataclass(frozen=True)
class AccountLink:
    """A grant the user has been sent to make: the connected account it
    becomes, to read back once the user returns, and the page they make it
    on."""

    account_id: str
    authorization_url: str


@dataclass(frozen=True)
class ConnectedAccount:
    """A connected account as Composio reports it."""

    # Composio's id for the user the grant was made for.
    owner_id: str
    # Which app the user consented to.
    auth_config_id: str
    # Whether the provider issued tokens, and Composio has not disabled them.
    active: bool
    # The provider's own report of the grant: its scopes, its display name.
    data: Mapping[str, Any]


class ComposioAccounts:
    """Connected accounts on one Composio client. Every method may raise
    :class:`~app.integrations.composio.client.ComposioUnavailableError`."""

    def __init__(self, client: Composio) -> None:
        self._client = client

    async def link(self, owner_id: str, auth_config_id: str, return_url: str) -> AccountLink:
        """Start a grant for ``owner_id`` through ``auth_config_id``; the
        user comes back to ``return_url`` when they are done at the
        provider."""
        request = await self._call(
            lambda: self._client.connected_accounts.link(
                owner_id,
                auth_config_id,
                callback_url=return_url,
                # A reconnect starts while the old grant is still active; it
                # is revoked once the new one is recorded.
                allow_multiple=True,
            )
        )
        if not request.redirect_url:
            raise ComposioUnavailableError("Composio returned no authorization URL")
        return AccountLink(account_id=request.id, authorization_url=request.redirect_url)

    async def read(self, account_id: str) -> ConnectedAccount:
        """The account as it stands now."""
        account = await self._call(lambda: self._client.connected_accounts.get(account_id))
        return ConnectedAccount(
            owner_id=account.user_id,
            auth_config_id=account.auth_config.id,
            active=account.status == "ACTIVE" and not account.is_disabled,
            data=account.data or {},
        )

    async def revoke(self, account_id: str) -> None:
        """Withdraw the grant and make Composio forget it. Idempotent."""
        # Revoking withdraws the tokens at the provider where the toolkit
        # supports it; deleting makes Composio forget the connection either
        # way. Only the delete decides success: revocation is refused for a
        # grant already revoked, which a second disconnect must not fail on.
        try:
            await self._call(lambda: self._client.connected_accounts.revoke(account_id))
        except ComposioUnavailableError:
            pass
        await self._call(lambda: self._client.connected_accounts.delete(account_id))

    async def _call(self, call: Callable[[], _T]) -> _T:
        return await call_composio(call, unavailable)


def granted_scopes(scope: object) -> frozenset[str]:
    """The scopes a grant reports (``data["scope"]``), lower-cased. Composio
    passes on what the provider's token endpoint said: OAuth's
    space-separated string, or — for some providers — a list."""
    if isinstance(scope, str):
        return frozenset(part.lower() for part in scope.split())
    if isinstance(scope, list):
        return frozenset(part.lower() for part in scope if isinstance(part, str))
    return frozenset()


async def create_auth_config(client: Composio, toolkit: str, name: str) -> str:
    """Create an auth config through which users grant ``toolkit`` to
    Composio's own verified OAuth app; returns its id (``ac_…``). Once per
    app per Composio project — an operator's step, not a user's."""
    config = await call_composio(
        lambda: client.auth_configs.create(
            toolkit=toolkit, options={"type": "use_composio_managed_auth", "name": name}
        ),
        unavailable,
    )
    return config.id
