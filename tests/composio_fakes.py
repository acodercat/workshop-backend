"""Composio's connected accounts, faked for the tests of the features that
grant through them: the shared flow, mailboxes, app Connectors — and the
``defer`` they revoke through."""

from collections.abc import Mapping
from typing import Any

from app.integrations.composio.accounts import AccountLink, ConnectedAccount
from app.integrations.composio.client import ComposioUnavailableError
from app.services import composio_grants


class FakeAccounts:
    """Each ``link`` hands out a new id; ``accounts`` is what reading one
    answers, and ``unreadable`` makes reading fail. Records what was linked
    and revoked."""

    def __init__(self) -> None:
        self.accounts: dict[str, ConnectedAccount] = {}
        self.linked: list[tuple[str, str, str]] = []
        self.revoked: list[str] = []
        self.unreadable = False

    async def link(self, owner_id: str, auth_config_id: str, return_url: str) -> AccountLink:
        self.linked.append((owner_id, auth_config_id, return_url))
        return AccountLink(account_id=f"ca_{len(self.linked)}", authorization_url="https://consent")

    async def read(self, account_id: str) -> ConnectedAccount:
        if self.unreadable:
            raise ComposioUnavailableError("down")
        return self.accounts[account_id]

    async def revoke(self, account_id: str) -> None:
        self.revoked.append(account_id)


def connected_account(
    owner_id: str,
    *,
    auth_config_id: str = "ac_test",
    active: bool = True,
    data: Mapping[str, Any] | None = None,
) -> ConnectedAccount:
    """An account under ``owner_id`` — active, reporting nothing, unless
    told otherwise."""
    return ConnectedAccount(
        owner_id=owner_id, auth_config_id=auth_config_id, active=active, data=data or {}
    )


class Deferred(list):
    """A :data:`~app.services.deferred.Defer` that keeps what it was
    handed; ``revoked`` is the grants it would revoke after the response."""

    def __call__(self, fn: object, *args: object) -> None:
        self.append((fn, *args))

    @property
    def revoked(self) -> list[str]:
        assert all(call[0] is composio_grants.revoke for call in self)
        return [call[1] for call in self]
