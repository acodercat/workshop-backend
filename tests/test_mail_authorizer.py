"""The Composio side of mailbox access: what a grant read back means, and
which providers a deployment offers.

Composio's client is replaced by a stand-in answering with the shapes its
API returns, so these pin our reading of them — above all that a grant the
user finished with the mail permission unticked is not taken for one that
can read mail.
"""

from types import SimpleNamespace

import pytest

from app.integrations.mail.composio import ComposioMailAuthorizer
from app.integrations.mail.protocol import MailProvider
from app.services.mail import authorizer as authorizer_module

GMAIL_CONFIG = "ac_gmail"
OUTLOOK_CONFIG = "ac_outlook"


def _authorizer(account: SimpleNamespace) -> ComposioMailAuthorizer:
    authorizer = ComposioMailAuthorizer(
        "ak_test", {MailProvider.GMAIL: GMAIL_CONFIG, MailProvider.OUTLOOK: OUTLOOK_CONFIG}
    )
    authorizer._client = SimpleNamespace(
        connected_accounts=SimpleNamespace(get=lambda access_id: account)
    )
    return authorizer


def _account(config: str, scope: str, status: str = "ACTIVE", **data) -> SimpleNamespace:
    return SimpleNamespace(
        id="ca_1",
        user_id="hkgai-office:7",
        status=status,
        auth_config=SimpleNamespace(id=config),
        data={"scope": scope, "displayName": "me@example.com"} | data,
    )


class TestReadingAGrant:
    async def test_a_gmail_grant_with_the_mail_scope_reads_mail(self):
        access = await _authorizer(
            _account(GMAIL_CONFIG, "openid https://mail.google.com/ email")
        ).read("ca_1")

        assert access.active and access.can_read_mail
        assert (access.owner_id, access.address) == ("hkgai-office:7", "me@example.com")

    async def test_a_gmail_grant_with_only_profile_scopes_does_not(self):
        # What a user who left the Gmail box unticked comes back with.
        access = await _authorizer(
            _account(
                GMAIL_CONFIG,
                "https://www.googleapis.com/auth/userinfo.email "
                "https://www.googleapis.com/auth/userinfo.profile openid",
            )
        ).read("ca_1")

        assert access.active and not access.can_read_mail

    async def test_outlook_scopes_are_matched_without_regard_to_case(self):
        access = await _authorizer(
            _account(OUTLOOK_CONFIG, "User.Read Mail.Read offline_access")
        ).read("ca_1")

        assert access.can_read_mail

    async def test_a_grant_on_an_unknown_config_reads_nothing(self):
        access = await _authorizer(_account("ac_other", "https://mail.google.com/")).read("ca_1")

        assert not access.can_read_mail

    async def test_a_grant_not_yet_active_is_reported_so(self):
        access = await _authorizer(_account(GMAIL_CONFIG, "", status="INITIATED")).read("ca_1")

        assert not access.active

    async def test_a_missing_address_is_none(self):
        access = await _authorizer(
            _account(GMAIL_CONFIG, "https://mail.google.com/", displayName="")
        ).read("ca_1")

        assert access.address is None


class TestWhatIsOffered:
    @pytest.fixture(autouse=True)
    def _fresh(self):
        authorizer_module.mail_authorizer.cache_clear()
        yield
        authorizer_module.mail_authorizer.cache_clear()

    def _configure(self, monkeypatch, **values) -> None:
        defaults = {
            "composio_api_key": "ak_test",
            "composio_gmail_auth_config_id": GMAIL_CONFIG,
            "composio_outlook_auth_config_id": "",
            "mail_authorization_return_url": "https://app/cb",
        }
        for name, value in (defaults | values).items():
            monkeypatch.setattr(authorizer_module.settings, name, value)

    def test_a_provider_is_offered_once_its_config_is_set(self, monkeypatch):
        self._configure(monkeypatch)

        assert authorizer_module.offered_providers() == (MailProvider.GMAIL,)

    def test_nothing_is_offered_without_the_key(self, monkeypatch):
        self._configure(monkeypatch, composio_api_key="")

        assert authorizer_module.offered_providers() == ()

    def test_nothing_is_offered_without_a_page_to_return_to(self, monkeypatch):
        # Composio would send the user back nowhere, and the grant could
        # never be finished.
        self._configure(monkeypatch, mail_authorization_return_url="")

        assert authorizer_module.offered_providers() == ()
