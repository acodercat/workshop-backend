"""A connected account's lifecycle at Composio
(``app.integrations.composio.accounts``).

Composio's client is replaced by a stand-in answering with the shapes its
API returns, so these pin our reading of them and the order of the calls
made.
"""

from types import SimpleNamespace
from typing import Any, cast

import pytest
from composio.exceptions import ComposioError

from app.integrations.composio.accounts import ComposioAccounts
from app.integrations.composio.client import ComposioUnavailableError


class FakeConnectedAccounts:
    """Composio's ``connected_accounts``: answers ``get`` with ``account``,
    hands out ``link_request`` on ``link``, records revoke and delete, and
    raises from any method named in ``failing``."""

    def __init__(
        self,
        account: SimpleNamespace | None = None,
        link_request: SimpleNamespace | None = None,
        failing: frozenset[str] = frozenset(),
    ) -> None:
        self.account = account
        self.link_request = link_request
        self.failing = failing
        self.calls: list[tuple[str, str]] = []

    def _record(self, method: str, argument: str) -> None:
        self.calls.append((method, argument))
        if method in self.failing:
            raise ComposioError(f"{method} refused")

    def get(self, account_id: str) -> SimpleNamespace | None:
        self._record("get", account_id)
        return self.account

    def link(self, user_id: str, auth_config_id: str, **_options: Any) -> SimpleNamespace | None:
        self._record("link", auth_config_id)
        return self.link_request

    def revoke(self, account_id: str) -> None:
        self._record("revoke", account_id)

    def delete(self, account_id: str) -> None:
        self._record("delete", account_id)


def _accounts(fake: FakeConnectedAccounts) -> ComposioAccounts:
    return ComposioAccounts(cast(Any, SimpleNamespace(connected_accounts=fake)))


def _account(status: str = "ACTIVE", is_disabled: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        id="ca_1",
        user_id="hkgai-office:7",
        status=status,
        is_disabled=is_disabled,
        auth_config=SimpleNamespace(id="ac_gmail"),
        data={"displayName": "me@example.com"},
    )


class TestReading:
    async def test_reports_what_composio_says(self):
        account = await _accounts(FakeConnectedAccounts(_account())).read("ca_1")

        assert account.active
        assert (account.owner_id, account.auth_config_id) == ("hkgai-office:7", "ac_gmail")
        assert account.data["displayName"] == "me@example.com"

    async def test_a_grant_not_yet_active_is_reported_so(self):
        account = await _accounts(FakeConnectedAccounts(_account(status="INITIATED"))).read("ca_1")

        assert not account.active

    async def test_a_disabled_grant_is_not_active(self):
        account = await _accounts(FakeConnectedAccounts(_account(is_disabled=True))).read("ca_1")

        assert not account.active

    async def test_a_composio_error_is_unavailability(self):
        fake = FakeConnectedAccounts(failing=frozenset({"get"}))

        with pytest.raises(ComposioUnavailableError):
            await _accounts(fake).read("ca_1")


class TestLinking:
    async def test_links_on_the_config_given(self):
        fake = FakeConnectedAccounts(
            link_request=SimpleNamespace(id="ca_1", redirect_url="https://consent")
        )

        link = await _accounts(fake).link("hkgai-office:7", "ac_outlook", "https://cb")

        assert (link.account_id, link.authorization_url) == ("ca_1", "https://consent")
        assert fake.calls == [("link", "ac_outlook")]

    async def test_a_link_without_a_page_to_send_the_user_to_is_an_error(self):
        fake = FakeConnectedAccounts(link_request=SimpleNamespace(id="ca_1", redirect_url=""))

        with pytest.raises(ComposioUnavailableError):
            await _accounts(fake).link("hkgai-office:7", "ac_gmail", "https://cb")


class TestRevoking:
    async def test_revokes_then_deletes(self):
        fake = FakeConnectedAccounts()

        await _accounts(fake).revoke("ca_1")

        assert fake.calls == [("revoke", "ca_1"), ("delete", "ca_1")]

    async def test_a_refused_revocation_still_deletes(self):
        # Composio refuses to revoke a grant already revoked; a second
        # disconnect must still succeed.
        fake = FakeConnectedAccounts(failing=frozenset({"revoke"}))

        await _accounts(fake).revoke("ca_1")

        assert fake.calls[-1] == ("delete", "ca_1")

    async def test_a_failed_delete_is_an_error(self):
        fake = FakeConnectedAccounts(failing=frozenset({"delete"}))

        with pytest.raises(ComposioUnavailableError):
            await _accounts(fake).revoke("ca_1")
