"""Settings refuse at boot what would otherwise fail every request, or sign
every token with a key anyone has."""

import pytest
from pydantic import ValidationError

from config import Settings

# Every rate limit, so one added later is checked without being listed here.
_RATE_LIMITS = [name for name in Settings.model_fields if name.startswith("rate_limit_")]


def test_a_short_secret_key_is_refused():
    with pytest.raises(ValidationError, match="secret_key"):
        Settings(secret_key="too-short")


@pytest.mark.parametrize("field", _RATE_LIMITS)
def test_a_malformed_rate_limit_is_refused(field):
    with pytest.raises(ValidationError, match=field):
        Settings(**{field: "5/minuet"})


@pytest.mark.parametrize("field", _RATE_LIMITS)
def test_each_default_rate_limit_is_accepted(field):
    default = Settings.model_fields[field].default
    assert getattr(Settings(**{field: default}), field) == default


@pytest.mark.parametrize("url", ["127.0.0.1:3080", "ftp://bridge", "http://", "https:///x"])
def test_a_bridge_address_that_is_not_an_http_one_is_refused(url):
    # The WebSocket address is derived from it; a malformed one would turn
    # up in a log line along with the key it carries.
    with pytest.raises(ValidationError, match="im_whatsapp_bridge_url"):
        Settings(im_whatsapp_bridge_url=url)


@pytest.mark.parametrize("url", ["", "http://127.0.0.1:3080", "https://bridge.internal"])
def test_no_bridge_or_one_at_an_http_address_is_accepted(url):
    assert Settings(im_whatsapp_bridge_url=url).im_whatsapp_bridge_url == url


@pytest.mark.parametrize(
    "url", ["http://sites.example.com", "https://sites.example.com/", "https://x.com/sites"]
)
def test_a_site_base_url_that_is_not_a_bare_https_origin_is_refused(url):
    # Each site's URL is ``{site_base_url}/{slug}/``.
    with pytest.raises(ValidationError, match="site_base_url"):
        Settings(site_base_url=url)
