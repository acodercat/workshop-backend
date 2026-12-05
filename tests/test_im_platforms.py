"""Which chat platforms a deployment offers."""

import pytest

from app.integrations.im.protocol import Platform
from app.services.im import platforms


@pytest.fixture(autouse=True)
def _fresh(monkeypatch):
    """The offered platforms are worked out once per process; each test
    here sets the deployment up its own way — with a credential key unless
    it says otherwise."""
    monkeypatch.setattr(platforms.settings, "im_credential_encryption_key", "a-key")
    platforms.offered_specs.cache_clear()
    yield
    platforms.offered_specs.cache_clear()


def _bridge(monkeypatch, url: str, api_key: str) -> None:
    monkeypatch.setattr(platforms.settings, "im_whatsapp_bridge_url", url)
    monkeypatch.setattr(platforms.settings, "im_whatsapp_bridge_api_key", api_key)


def test_a_deployment_without_the_bridge_does_not_offer_whatsapp(monkeypatch) -> None:
    _bridge(monkeypatch, "", "")

    assert [spec.platform for spec in platforms.offered_specs()] == [
        Platform.WEIXIN,
        Platform.WECOM,
    ]
    # Its accounts, in the shared database, are another deployment's.
    with pytest.raises(platforms.PlatformNotOffered):
        platforms.spec_for(Platform.WHATSAPP)


@pytest.mark.parametrize(("url", "api_key"), [("http://127.0.0.1:3080", ""), ("", "key")])
def test_half_a_bridge_configuration_offers_nothing(monkeypatch, url, api_key) -> None:
    _bridge(monkeypatch, url, api_key)

    assert Platform.WHATSAPP not in [spec.platform for spec in platforms.offered_specs()]


def test_with_the_bridge_whatsapp_is_offered_last(monkeypatch) -> None:
    _bridge(monkeypatch, "http://127.0.0.1:3080", "key")

    assert [spec.platform for spec in platforms.offered_specs()] == [
        Platform.WEIXIN,
        Platform.WECOM,
        Platform.WHATSAPP,
    ]
    assert platforms.spec_for(Platform.WHATSAPP).platform is Platform.WHATSAPP


def test_without_a_key_to_seal_credentials_nothing_is_offered(monkeypatch) -> None:
    # A scan would connect the account at the platform — a WeCom scan
    # creates a bot — and then fail to store it.
    monkeypatch.setattr(platforms.settings, "im_credential_encryption_key", "")
    _bridge(monkeypatch, "http://127.0.0.1:3080", "key")

    assert platforms.offered_specs() == ()
