"""The Composio side of mailbox access: what a grant read back means, and
which providers a deployment offers.

Composio's client is replaced by a stand-in answering with the shapes its
API returns, so these pin our reading of them — above all that a grant the
user finished with the mail permission unticked is not taken for one that
can read mail.
"""

from types import SimpleNamespace
from typing import Any, cast

import pytest
from composio.exceptions import ComposioError

from app.integrations.mail.composio import ComposioMailAuthorizer
from app.integrations.mail.protocol import MailAuthorizerError, MailProvider
from app.services.mail import deployment

GMAIL_CONFIG = "ac_gmail"
OUTLOOK_CONFIG = "ac_outlook"

# The scope string a real Gmail grant made through Composio's managed app
# reports: the mail scope among a dozen profile and contacts ones.
REAL_GMAIL_SCOPE = (
    "https://www.googleapis.com/auth/user.addresses.read "
    "https://www.googleapis.com/auth/userinfo.email https://mail.google.com/ "
    "https://www.googleapis.com/auth/userinfo.profile "
    "https://www.googleapis.com/auth/profile.emails.read "
    "https://www.googleapis.com/auth/contacts.other.readonly "
    "https://www.googleapis.com/auth/profile.language.read "
    "https://www.googleapis.com/auth/user.birthday.read "
    "https://www.googleapis.com/auth/user.emails.read "
    "https://www.googleapis.com/auth/contacts.readonly "
    "https://www.googleapis.com/auth/user.phonenumbers.read openid"
)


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

    def _record(self, method: str, grant_id: str) -> None:
        self.calls.append((method, grant_id))
        if method in self.failing:
            raise ComposioError(f"{method} refused")

    def get(self, grant_id: str) -> SimpleNamespace | None:
        self._record("get", grant_id)
        return self.account

    def link(self, user_id: str, auth_config_id: str, **_options: Any) -> SimpleNamespace | None:
        self._record("link", auth_config_id)
        return self.link_request

    def revoke(self, grant_id: str) -> None:
        self._record("revoke", grant_id)

    def delete(self, grant_id: str) -> None:
        self._record("delete", grant_id)


def _authorizer(accounts: FakeConnectedAccounts) -> ComposioMailAuthorizer:
    client = cast(Any, SimpleNamespace(connected_accounts=accounts))
    return ComposioMailAuthorizer(
        client, {MailProvider.GMAIL: GMAIL_CONFIG, MailProvider.OUTLOOK: OUTLOOK_CONFIG}
    )


def _account(
    config: str, scope: object, status: str = "ACTIVE", is_disabled: bool = False, **data: Any
) -> SimpleNamespace:
    return SimpleNamespace(
        id="ca_1",
        user_id="hkgai-office:7",
        status=status,
        is_disabled=is_disabled,
        auth_config=SimpleNamespace(id=config),
        data={"scope": scope, "displayName": "me@example.com"} | data,
    )


async def _read(account: SimpleNamespace):
    return await _authorizer(FakeConnectedAccounts(account)).read("ca_1")


class TestReadingAGrant:
    async def test_a_real_gmail_grant_reads_mail(self):
        grant = await _read(_account(GMAIL_CONFIG, REAL_GMAIL_SCOPE))

        assert grant.active and grant.can_read_mail
        assert (grant.owner_id, grant.address) == ("hkgai-office:7", "me@example.com")

    async def test_a_gmail_grant_with_only_profile_scopes_does_not(self):
        # What a user who left the Gmail box unticked comes back with.
        grant = await _read(
            _account(
                GMAIL_CONFIG,
                "https://www.googleapis.com/auth/userinfo.email "
                "https://www.googleapis.com/auth/userinfo.profile openid",
            )
        )

        assert grant.active and not grant.can_read_mail

    async def test_scopes_reported_as_a_list_are_read_too(self):
        grant = await _read(_account(OUTLOOK_CONFIG, ["User.Read", "Mail.Read"]))

        assert grant.can_read_mail

    async def test_outlook_scopes_are_matched_without_regard_to_case(self):
        grant = await _read(_account(OUTLOOK_CONFIG, "User.Read Mail.Read offline_access"))

        assert grant.can_read_mail

    async def test_a_grant_on_an_unknown_config_reads_nothing(self):
        grant = await _read(_account("ac_other", "https://mail.google.com/"))

        assert not grant.can_read_mail

    async def test_a_grant_not_yet_active_is_reported_so(self):
        grant = await _read(_account(GMAIL_CONFIG, "", status="INITIATED"))

        assert not grant.active

    async def test_a_disabled_grant_is_not_active(self):
        grant = await _read(_account(GMAIL_CONFIG, REAL_GMAIL_SCOPE, is_disabled=True))

        assert not grant.active

    async def test_a_missing_address_is_none(self):
        grant = await _read(_account(GMAIL_CONFIG, REAL_GMAIL_SCOPE, displayName=""))

        assert grant.address is None

    async def test_a_composio_error_is_the_authorizers(self):
        accounts = FakeConnectedAccounts(failing=frozenset({"get"}))

        with pytest.raises(MailAuthorizerError):
            await _authorizer(accounts).read("ca_1")


class TestBeginningAGrant:
    async def test_a_link_without_a_page_to_send_the_user_to_is_an_error(self):
        accounts = FakeConnectedAccounts(link_request=SimpleNamespace(id="ca_1", redirect_url=""))

        with pytest.raises(MailAuthorizerError):
            await _authorizer(accounts).begin("hkgai-office:7", MailProvider.GMAIL, "https://cb")

    async def test_links_on_the_providers_config(self):
        accounts = FakeConnectedAccounts(
            link_request=SimpleNamespace(id="ca_1", redirect_url="https://consent")
        )

        pending = await _authorizer(accounts).begin(
            "hkgai-office:7", MailProvider.OUTLOOK, "https://cb"
        )

        assert (pending.grant_id, pending.authorization_url) == ("ca_1", "https://consent")
        assert accounts.calls == [("link", OUTLOOK_CONFIG)]


class TestRevokingAGrant:
    async def test_revokes_then_deletes(self):
        accounts = FakeConnectedAccounts()

        await _authorizer(accounts).revoke("ca_1")

        assert accounts.calls == [("revoke", "ca_1"), ("delete", "ca_1")]

    async def test_a_refused_revocation_still_deletes(self):
        # Composio refuses to revoke a grant already revoked; a second
        # disconnect must still succeed.
        accounts = FakeConnectedAccounts(failing=frozenset({"revoke"}))

        await _authorizer(accounts).revoke("ca_1")

        assert accounts.calls[-1] == ("delete", "ca_1")

    async def test_a_failed_delete_is_an_error(self):
        accounts = FakeConnectedAccounts(failing=frozenset({"delete"}))

        with pytest.raises(MailAuthorizerError):
            await _authorizer(accounts).revoke("ca_1")


class TestWhatIsOffered:
    @pytest.fixture(autouse=True)
    def _fresh(self):
        deployment.mail_authorizer.cache_clear()
        deployment._client.cache_clear()
        yield
        deployment.mail_authorizer.cache_clear()
        deployment._client.cache_clear()

    def _configure(self, monkeypatch, **values) -> None:
        defaults = {
            "composio_api_key": "ak_test",
            "composio_gmail_auth_config_id": GMAIL_CONFIG,
            "composio_outlook_auth_config_id": "",
            "mail_authorization_return_url": "https://app/cb",
        }
        for name, value in (defaults | values).items():
            monkeypatch.setattr(deployment.settings, name, value)

    def test_a_provider_is_offered_once_its_config_is_set(self, monkeypatch):
        self._configure(monkeypatch)

        assert deployment.offered_providers() == (MailProvider.GMAIL,)

    def test_nothing_is_offered_without_the_key(self, monkeypatch):
        self._configure(monkeypatch, composio_api_key="")

        assert deployment.offered_providers() == ()

    def test_nothing_is_offered_without_a_page_to_return_to(self, monkeypatch):
        # Composio would send the user back nowhere, and the grant could
        # never be finished.
        self._configure(monkeypatch, mail_authorization_return_url="")

        assert deployment.offered_providers() == ()
