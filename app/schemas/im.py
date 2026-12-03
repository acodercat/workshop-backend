"""Schemas for the /api/im surface: the chat accounts a user connects to
reach their agent from.

No response carries a credential, or the platform's ids for the account and
its owner — the page has no use for them, and they are the user's
identities elsewhere.
"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.integrations.im.protocol import Platform, PlatformSpec, SecretConnect
from app.models.im_account import ImAccount, ImAccountStatus, ImChannelFault
from app.services.im.accounts import CLAIM_CODE_TTL_SECONDS, ImConnection
from app.services.im.platforms import ConnectMethod, connect_method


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


class ImSecretFieldResponse(BaseModel):
    """One value a platform connected with secrets asks for."""

    name: str
    masked: bool


class ImPlatformResponse(BaseModel):
    """One platform the user can connect an account on, as ``GET
    /api/im/platforms`` lists it: how it connects, and the user's account
    there. ``secret_fields`` is what a platform connected with secrets asks
    for, in order; empty for one connected by QR code."""

    platform: Platform
    connect_method: ConnectMethod
    secret_fields: list[ImSecretFieldResponse]
    account: ImAccountResponse | None

    @classmethod
    def of(cls, spec: PlatformSpec, account: ImAccount | None) -> "ImPlatformResponse":
        connector = spec.connect
        return cls(
            platform=spec.platform,
            connect_method=connect_method(spec),
            secret_fields=[
                ImSecretFieldResponse(name=field.name, masked=field.masked)
                for field in connector.fields
            ]
            if isinstance(connector, SecretConnect)
            else [],
            account=ImAccountResponse.of(account) if account else None,
        )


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
    """Where a QR login stands. ``connection`` once it is ``connected``."""

    status: Literal["pending", "scanned", "expired", "connected"]
    connection: ImConnectionResponse | None = None


class ImSecretConnectCreate(BaseModel):
    """Body of ``POST /api/im/accounts``: the secrets a platform connected
    that way asks for, by the names ``secret_fields`` lists."""

    platform: Platform
    secrets: dict[str, str] = Field(..., max_length=8)
