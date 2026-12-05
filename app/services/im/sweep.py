"""Having each platform let go of what it keeps for nothing of ours.

A platform may keep things on our behalf — a session at the WhatsApp
bridge, and with it a device linked to someone's phone. Each is named by an
account's credential or by a QR attempt's handle, and is let go of when
those end. One left behind (the attempt expired after the user scanned and
walked away; a release that could not reach the platform) is found here:
each platform with a :attr:`~app.integrations.im.protocol.PlatformSpec.sweep`
is told what is still named, and lets go of the rest.
"""

import logging

import redis.asyncio as aioredis
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.integrations.im.protocol import ChannelError, Credential, PlatformSpec
from app.models.im_account import ImAccount
from app.services.im.credentials import CredentialUnreadable, unseal
from app.services.im.platforms import offered_specs
from app.services.im.qr_logins import live_handles

logger = logging.getLogger(__name__)


async def sweep_platforms(redis: aioredis.Redis) -> None:
    """One sweep of every offered platform that keeps things. Never raises
    for one platform's trouble: the next sweep tries again."""
    for spec in offered_specs():
        if spec.sweep is None:
            continue
        try:
            await _sweep(redis, spec)
        except ChannelError:
            logger.warning("im sweep: %s not swept", spec.platform, exc_info=True)


async def _sweep(redis: aioredis.Redis, spec: PlatformSpec) -> None:
    assert spec.sweep is not None
    # Read, and let the connection go, before the platform is called: a
    # sweep of many sessions is many calls.
    async with AsyncSessionLocal() as db:
        credentials = await _credentials(db, spec)
    if credentials is None:
        return
    await spec.sweep(credentials, await live_handles(redis, spec.platform))


async def _credentials(db: AsyncSession, spec: PlatformSpec) -> list[Credential] | None:
    """Every account's credential on the platform, whatever its status — or
    ``None`` when one will not open. Then what it names is unknown, and a
    sweep could let go of a live account's device: none is made until it
    opens again (a key rotated without its old one, say)."""
    sealed = (
        await db.execute(
            select(ImAccount.encrypted_credential).where(ImAccount.platform == spec.platform)
        )
    ).scalars()
    try:
        return [unseal(value) for value in sealed]
    except CredentialUnreadable:
        logger.warning("im sweep: a %s credential will not open; not swept", spec.platform)
        return None
