"""Which implementations and providers a deployment's settings give
(``app.services.mail.deployment``). Each is cached for the process, so every
test starts and ends with the caches empty."""

import pytest

from app.integrations.mail.protocol import MailProvider
from app.services import composio
from app.services.mail import deployment


def _clear_caches() -> None:
    composio.composio_client.cache_clear()
    deployment.mail_authorizer.cache_clear()
    deployment.mail_outbox.cache_clear()


class TestWhatIsOffered:
    @pytest.fixture(autouse=True)
    def _fresh(self):
        _clear_caches()
        yield
        _clear_caches()

    def _configure(self, monkeypatch, **values) -> None:
        defaults = {
            "composio_api_key": "ak_test",
            "composio_gmail_auth_config_id": "ac_gmail",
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

    def test_the_outbox_needs_only_the_key(self, monkeypatch):
        # Sending is on grants already made: no auth config or return page.
        self._configure(
            monkeypatch, composio_gmail_auth_config_id="", mail_authorization_return_url=""
        )

        assert deployment.mail_outbox() is not None
