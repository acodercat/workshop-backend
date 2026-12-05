"""The chat platforms this deployment offers: the one place an adapter is
plugged in.

Offering a platform is adding its adapter's spec to :func:`offered_specs`.
Everything else in :mod:`app.services.im` reaches a platform through
:func:`spec_for` and so never names one.

Not every deployment offers every platform — one needs a service of its own
running beside the backend — while they all share one database. So an
account's platform may be one this process does not offer:
:class:`PlatformNotOffered`.
"""

from functools import lru_cache

from app.integrations.im import wecom, weixin, whatsapp
from app.integrations.im.protocol import Platform, PlatformSpec
from config import settings


class PlatformNotOffered(Exception):
    """This deployment has no adapter for the platform."""


@lru_cache(maxsize=1)
def offered_specs() -> tuple[PlatformSpec, ...]:
    """The platforms a user can connect an account on, in the order the
    page lists them. None without the key credentials are sealed with: a
    scan would connect the account at the platform (a WeCom scan creates a
    bot) and then fail to store it."""
    if not settings.im_credential_encryption_key:
        return ()
    specs = [weixin.SPEC, wecom.SPEC]
    if settings.im_whatsapp_bridge_url and settings.im_whatsapp_bridge_api_key:
        bridge = whatsapp.Bridge(
            settings.im_whatsapp_bridge_url, settings.im_whatsapp_bridge_api_key
        )
        specs.append(whatsapp.spec(bridge))
    return tuple(specs)


def spec_for(platform: Platform) -> PlatformSpec:
    """The adapter for ``platform``.

    Raises:
        PlatformNotOffered: this deployment has none.
    """
    for spec in offered_specs():
        if spec.platform is platform:
            return spec
    raise PlatformNotOffered(platform)
