"""The credits an account is given for joining: its welcome grant, and the
reward its referrer is paid.

Both are attempted by :func:`app.services.identity.signin.sign_in` after a
new account's first sign-in commits, each in its own transaction and
best-effort: the account is in either way, and a missed grant is an
operator's manual one.
"""

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.services.credits.rates import micro_from_credits
from app.services.credits.referral import ReferralRewardAlreadyApplied, apply_referral_reward
from app.services.credits.topup import TopupAlreadyApplied, apply_topup
from config import settings

logger = logging.getLogger(__name__)


async def grant_welcome_credits(db: AsyncSession, *, user_id: int) -> None:
    """Credit a newly provisioned account. Best-effort, in its own transaction.

    Call **after** the provisioning transaction has committed, never inside
    it: ``apply_topup`` rolls the session back itself on a duplicate
    ``idempotency_key``, which composed into the provisioning transaction
    would take the new account with it. And a failure here is no reason
    to refuse a sign-in the provider has already approved — the user gets
    in with a zero balance and an operator tops them up.

    ``welcome-{user_id}`` makes a retry a no-op, so being called twice for
    one account (two first sign-ins racing) grants once.
    """
    welcome_credits = settings.credit_welcome_grant_credits
    if welcome_credits <= 0:
        return
    try:
        await apply_topup(
            db,
            user_id=user_id,
            amount_micro=micro_from_credits(welcome_credits),
            idempotency_key=f"welcome-{user_id}",
            reason="welcome grant",
            source="welcome_grant",
        )
        await db.commit()
    except TopupAlreadyApplied:
        pass
    except Exception:
        # Leave the session usable for whatever the caller does next.
        await db.rollback()
        logger.exception(
            "welcome grant failed for user %s — account created; manual topup required",
            user_id,
        )


async def grant_referral_reward(
    db: AsyncSession, *, referrer_user_id: int, invitee_user_id: int
) -> None:
    """Pay the owner of the referral code a new account registered with.

    Same posture as :func:`grant_welcome_credits`, for the same reasons:
    after the provisioning commit, in its own transaction, best-effort —
    the invitee is in either way, and a missed reward is an operator's
    manual grant. ``referral-{invitee}`` is unique by construction, so a
    retry pays once.
    """
    reward_credits = settings.invite_referral_reward_credits
    if reward_credits <= 0:
        return
    try:
        await apply_referral_reward(
            db,
            referrer_user_id=referrer_user_id,
            invitee_user_id=invitee_user_id,
            amount_micro=micro_from_credits(reward_credits),
            idempotency_key=f"referral-{invitee_user_id}",
        )
        await db.commit()
    except ReferralRewardAlreadyApplied:
        pass
    except Exception:
        await db.rollback()
        logger.exception(
            "referral reward failed: referrer=%s invitee=%s — account created; "
            "manual grant required",
            referrer_user_id,
            invitee_user_id,
        )
