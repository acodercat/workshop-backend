"""The chat platforms this deployment offers: the one place an adapter is
plugged in.

Offering a platform is adding its adapter's ``SPEC`` to the tuple below.
Everything else in :mod:`app.services.im` reaches a platform through
:func:`spec_for` and so never names one.
"""

from app.integrations.im import wecom, weixin
from app.integrations.im.protocol import Platform, PlatformSpec

_SPECS: tuple[PlatformSpec, ...] = (weixin.SPEC, wecom.SPEC)

_BY_PLATFORM = {spec.platform: spec for spec in _SPECS}


def offered_platforms() -> tuple[Platform, ...]:
    """The platforms a user can connect an account on, in the order the
    page lists them."""
    return tuple(spec.platform for spec in _SPECS)


def spec_for(platform: Platform) -> PlatformSpec:
    """The adapter for ``platform``. Raises ``KeyError`` for one that is
    not offered — a stored account's platform always is, unless an adapter
    was removed with accounts still connected."""
    return _BY_PLATFORM[platform]
