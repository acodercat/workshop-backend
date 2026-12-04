"""Schemas for the /api/im surface: the chat accounts a user connects to
reach their agent from.

No response carries a credential, or the platform's ids for the account and
its owner — the page has no use for them, and they are the user's
identities elsewhere.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel

from app.integrations.im.protocol import Platform
from app.models.im_account import ImAccount, ImAccountStatus, ImChannelFault
from app.services.im.accounts import CLAIM_CODE_TTL_SECONDS, ImConnection


class ImAccountResponse(BaseModel):
    """One connected account. ``claimed``: whether it knows its owner —
    until then it answers nobody but the claim code."""

    id: int
    platform: Platform
    status: ImAccountStatus
    channel_fault: ImChannelFault | None
    claimed: bool
    created_at: datetime

    @classmethod
    def of(cls, account: ImAccount) -> "ImAccountResponse":
        return cls(
            id=account.id,
            platform=account.platform,
            status=account.status,
            channel_fault=account.channel_fault,
            claimed=account.owner_external_id is not None,
            created_at=account.created_at,
        )


class ImPlatformResponse(BaseModel):
    """One platform the user can connect an account on, as ``GET
    /api/im/platforms`` lists it, with the user's account there. Every
    platform offered connects by QR code."""

    platform: Platform
    account: ImAccountResponse | None

    @classmethod
    def of(cls, platform: Platform, account: ImAccount | None) -> "ImPlatformResponse":
        return cls(platform=platform, account=ImAccountResponse.of(account) if account else None)


class ImClaimCodeResponse(BaseModel):
    """A claim code, and how many seconds it lasts."""

    claim_code: str
    expires_in: int

    @classmethod
    def of(cls, code: str) -> "ImClaimCodeResponse":
        return cls(claim_code=code, expires_in=CLAIM_CODE_TTL_SECONDS)


class ImConnectionResponse(BaseModel):
    """An account just connected. ``claim`` is the code its owner sends it
    from inside the chat, when connecting did not say who that is."""

    account: ImAccountResponse
    claim: ImClaimCodeResponse | None

    @classmethod
    def of(cls, connection: ImConnection) -> "ImConnectionResponse":
        code = connection.claim_code
        return cls(
            account=ImAccountResponse.of(connection.account),
            claim=ImClaimCodeResponse.of(code) if code else None,
        )


class ImQrLoginCreate(BaseModel):
    """Body of ``POST /api/im/qr-logins``."""

    platform: Platform


class ImQrLoginResponse(BaseModel):
    """A QR login just begun: the id to poll it by, and what the page draws
    as the code."""

    login_id: str
    qr_content: str


class ImQrLoginStatusResponse(BaseModel):
    """Where a QR login stands. ``connection`` once it is ``connected``.
    ``qr_content`` while it waits, from a platform that has replaced the
    code since the login began: the page draws this one instead."""

    status: Literal["pending", "scanned", "expired", "connected"]
    connection: ImConnectionResponse | None = None
    qr_content: str | None = None
