"""This app's invite codes: issuing them, checking them, redeeming them.

Two code origins (see :class:`app.models.invite_code.InviteCode`):
``SYSTEM`` codes are issued by operators from the admin console,
``REFERRAL`` codes are each user's personal code, minted the first time
they ask for it (``GET /me/referral``).

Registering through this app takes one of these codes. The account itself
is created at the identity provider, which this app cannot enlist in a
transaction, so a registration uses a code in two steps:

1. :func:`check_redeemable` before anything is sent to the provider — a
   bad code is refused before an email goes out or an account exists.
2. :func:`redeem_invite` once the local account exists, in the
   transaction that creates it: a fenced claim on ``used_count`` plus the
   :class:`~app.models.invite_redemption.InviteRedemption` row.

A code that passes step 1 can still lose a race for its last use before
step 2; the caller decides what that means (see
:func:`app.services.identity.signin.sign_in`). Like the credits
internals, these helpers flush but never commit — the caller owns the
transaction.
"""

import logging
import secrets
from datetime import UTC, datetime
from typing import NoReturn

from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from app.errors import (
    InvalidInviteCodeError,
    InviteExhaustedError,
    InviteExpiredError,
)
from app.models.invite_code import InviteCode, InviteCodeOrigin
from app.models.invite_redemption import InviteRedemption
from config import settings

logger = logging.getLogger(__name__)

# Short, human-typeable codes (8 chars is the mainstream sweet spot for
# referral codes). Uppercase alphanumerics minus the ambiguous glyphs
# 0/O/1/I/L so a hand-typed or read-aloud code resolves unambiguously;
# lookups normalize to uppercase (:func:`_normalize_code`). 31^8 ≈ 8e11
# keeps codes unguessable at this app's scale; the UNIQUE column plus
# the collision retry below cover the birthday case.
_CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"
_CODE_LENGTH = 8
_MAX_CODE_ATTEMPTS = 5


def _generate_invite_code() -> str:
    return "".join(secrets.choice(_CODE_ALPHABET) for _ in range(_CODE_LENGTH))


def _normalize_code(code: str) -> str:
    """Codes are generated uppercase, so accept any-case / padded input."""
    return code.strip().upper()


async def create_invite_code(
    db: AsyncSession,
    *,
    origin: InviteCodeOrigin,
    owner_user_id: int | None = None,
    max_uses: int | None = None,
    expires_at: datetime | None = None,
    note: str | None = None,
) -> InviteCode:
    """INSERT an invite code. Shared by the referral and SYSTEM paths.

    Retries on the (astronomically rare) ``code`` collision under a
    SAVEPOINT so the outer transaction survives. Flushes (so ``id`` /
    constraint violations surface now) but does not commit. The
    ``origin``/``owner_user_id`` consistency CHECK and the
    one-referral-per-user partial-unique index are enforced by the
    schema, not re-validated here.
    """
    last_exc: IntegrityError | None = None
    for _ in range(_MAX_CODE_ATTEMPTS):
        invite = InviteCode(
            code=_generate_invite_code(),
            origin=origin,
            owner_user_id=owner_user_id,
            max_uses=max_uses,
            expires_at=expires_at,
            note=note,
        )
        try:
            async with db.begin_nested():
                db.add(invite)
                await db.flush()
        except IntegrityError as exc:
            # Likely a ``code`` collision — the SAVEPOINT rolled back, so
            # retry with a fresh code. A persistent violation (e.g. a
            # duplicate referral owner) re-raises its real cause below.
            last_exc = exc
            continue
        return invite
    assert last_exc is not None
    raise last_exc


async def get_or_create_referral_code(db: AsyncSession, *, user_id: int) -> InviteCode:
    """Return the user's personal referral code, minting one if absent.

    One per user (``uq_invite_code_referral_owner``), capped at
    ``settings.invite_referral_max_uses``. Minted on first request rather
    than at provisioning: an account can arrive by a first sign-in with
    no registration here at all, and one path covers both. Flushes on
    create, does not commit.
    """
    stmt = select(InviteCode).where(
        InviteCode.owner_user_id == user_id,
        InviteCode.origin == InviteCodeOrigin.REFERRAL,
    )
    existing = (await db.execute(stmt)).scalar_one_or_none()
    if existing is not None:
        return existing
    try:
        return await create_invite_code(
            db,
            origin=InviteCodeOrigin.REFERRAL,
            owner_user_id=user_id,
            max_uses=settings.invite_referral_max_uses,
        )
    except IntegrityError:
        # A concurrent first request created it (the one-per-user index);
        # re-read the winner.
        return (await db.execute(stmt)).scalar_one()


# Every way a code can be refused — what a caller that tolerates a refused
# code catches, rather than listing the types itself.
INVITE_REFUSALS = (InvalidInviteCodeError, InviteExpiredError, InviteExhaustedError)


def _refusal(
    invite: InviteCode | None,
) -> InvalidInviteCodeError | InviteExpiredError | InviteExhaustedError | None:
    """Why ``invite`` cannot be redeemed now, or ``None`` if it can.

    The same rule as the fence in :func:`redeem_invite`'s ``WHERE``, which
    is the one that decides; this one only names the reason. Change both
    together."""
    if invite is None or not invite.enabled:
        return InvalidInviteCodeError("Invite code not found")
    if invite.expires_at is not None and invite.expires_at <= datetime.now(UTC):
        return InviteExpiredError("Invite code expired")
    if invite.max_uses is not None and invite.used_count >= invite.max_uses:
        return InviteExhaustedError("Invite code exhausted")
    return None


async def _find(db: AsyncSession, normalized_code: str) -> InviteCode | None:
    return (
        await db.execute(select(InviteCode).where(InviteCode.code == normalized_code))
    ).scalar_one_or_none()


async def check_redeemable(db: AsyncSession, *, code: str) -> None:
    """Raise the typed refusal for a code that cannot be redeemed now.

    A read, not a claim: it reserves nothing, so it is only the early
    answer that spares the user a provider round trip on a bad code —
    :func:`redeem_invite` is the gate.
    """
    refusal = _refusal(await _find(db, _normalize_code(code)))
    if refusal is not None:
        raise refusal


async def _raise_unredeemable(db: AsyncSession, *, normalized_code: str) -> NoReturn:
    """Raise the precise refusal for a code the fenced claim didn't match.
    Only on the claim's failure path, so the extra SELECT costs nothing on
    the happy path."""
    refusal = _refusal(await _find(db, normalized_code))
    # ``None``: redeemable again by now (the blocker cleared concurrently),
    # so the claim lost a race for the last use.
    raise refusal if refusal is not None else InviteExhaustedError("Invite code exhausted")


async def redeem_invite(db: AsyncSession, *, code: str, invitee_user_id: int) -> InviteRedemption:
    """Claim one use of ``code`` for ``invitee_user_id`` and record it.

    The fenced ``UPDATE ... WHERE used_count < max_uses ... RETURNING`` is
    the authoritative gate and the only read on the happy path — it
    serializes only against concurrent redemptions of the *same* code.
    No row back raises the precise typed refusal. Flushes, never
    commits: the use rolls back with the transaction if a later step
    fails. The redemption's ``referrer_user_id`` is the code's owner,
    ``None`` for a ``SYSTEM`` code.
    """
    normalized = _normalize_code(code)
    row = (
        await db.execute(
            update(InviteCode)
            .where(
                InviteCode.code == normalized,
                InviteCode.enabled.is_(True),
                or_(
                    InviteCode.expires_at.is_(None),
                    InviteCode.expires_at > func.now(),
                ),
                or_(
                    InviteCode.max_uses.is_(None),
                    InviteCode.used_count < InviteCode.max_uses,
                ),
            )
            .values(used_count=InviteCode.used_count + 1)
            .returning(InviteCode.id, InviteCode.owner_user_id)
        )
    ).first()
    if row is None:
        await _raise_unredeemable(db, normalized_code=normalized)

    redemption = InviteRedemption(
        invite_code_id=row.id,
        invitee_user_id=invitee_user_id,
        referrer_user_id=row.owner_user_id,
    )
    db.add(redemption)
    await db.flush()
    logger.info(
        "invite redeemed: code_id=%s invitee=%s referrer=%s",
        row.id,
        invitee_user_id,
        row.owner_user_id,
    )
    return redemption
