"""Close out open reservations: settle with actual cost or full-refund.

Entry points:

- :func:`settle_turn` — given a reservation id + actual token counts,
  post the two settle ledger rows and flip state. **Idempotent** —
  re-entry on an already-settled reservation is a no-op.
- :func:`refund_reservation` — full refund (zero actual cost). Used
  for turns with no measured usage, and reservations whose session is
  gone.
- :func:`settle_open_for_session` — settle the single OPEN reservation
  for one session, if any. Called by the background sweeper (poll)
  and subscriber (push) when a terminal session is detected.
- :func:`settle_open_for_user` — lazy sweep called from user-facing
  endpoints (``GET /credits``, ``queue_user_message``) to catch any of
  this user's open reservations whose sessions are already terminal.

**Where actual usage comes from**: V2 architecture reads
``session_turn.input_tokens`` / ``output_tokens``, written by the
worker in the same fenced transaction that flips
``session_turn.status`` to a terminal value. This is durable
billing-grade storage — no race with the Redis stream's TTL/delete
semantics.

V1 used to read from the Redis stream's terminal ``agent.stopped``
event, which made settle racy against ``queue_user_message`` deleting
the stream for the next turn. V2 removes that dependency entirely.
"""

import logging
from uuid import UUID

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from app.models.credit_ledger import CreditLedgerKind
from app.models.credit_reservation import (
    CreditReservation,
    CreditReservationState,
)
from app.models.session import Session, SessionStatus
from app.models.session_turn import SessionTurn
from app.services.credits._internal import insert_ledger_and_bump_balance
from app.services.credits.rates import (
    RateSnapshot,
    cost_micro_credits,
    normalize_rate_snapshot,
)

logger = logging.getLogger(__name__)


# A session in one of these has no more turns coming, so its reservation
# is safe to settle from ``session_turn``.
_TERMINAL_SESSION_STATUSES = (
    SessionStatus.COMPLETE,
    SessionStatus.FAILED,
    SessionStatus.CANCELLED,
)


def _is_session_terminal(status: SessionStatus | None) -> bool:
    """Session has no more turns coming — safe to settle from
    ``session_turn``. ``None`` is *not* terminal in this sense;
    deleted-session reservations are handled by their own branch."""
    return status in _TERMINAL_SESSION_STATUSES


async def _load_reservation_for_update(
    db: AsyncSession,
    reservation_id: int,
) -> CreditReservation | None:
    """Lock a reservation row by id and read its **current** state.

    ``populate_existing`` is load-bearing for correctness under concurrency.
    ``settle_open_for_session`` pre-loads the reservation into this session's
    identity map (its ``SELECT`` runs before the lock). Without a forced
    refresh, ``FOR UPDATE`` still takes the row lock, but the ORM hands back
    that stale cached instance — so if a concurrent settle committed
    ``state = SETTLED`` while we were blocked on the lock, we don't see it,
    the ``state is OPEN`` guard in :func:`settle_turn` / :func:`refund_reservation`
    passes on stale data, and the settle rows get double-posted. Refreshing
    the attributes from the just-locked tuple is what makes the
    lock-then-check read-modify-write actually serialize.

    Returns ``None`` if the row is missing.
    """
    result = await db.execute(
        select(CreditReservation)
        .where(CreditReservation.id == reservation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return result.scalar_one_or_none()


async def _read_usage_and_duration_from_session_turn(
    db: AsyncSession,
    turn_id: int,
) -> tuple[int, int, float] | None:
    """Pull settle inputs for ``turn_id``:
    ``(input_tokens, output_tokens, turn_seconds)``.

    Returns ``None`` when:

    - the turn row no longer exists (cascade delete);
    - the row exists but tokens are ``NULL`` — meaning no usage was
      *measured*: the turn ended before any metered call, or its worker
      was lost before reporting any (a lost turn otherwise carries the
      usage its last lease renewal reported).

    Both cases route to refund — the user shouldn't pay for a turn
    whose cost we can't measure. Note a FAILED turn *with* measured usage
    now carries its tokens (the worker's charge-for-produced-tokens
    policy) and settles as a normal debit, so it never reaches this NULL
    branch — only genuinely unmeasured turns refund.

    ``turn_seconds`` is ``terminated_at - created_at`` when
    ``terminated_at`` is set; ``0.0`` for legacy rows that pre-date
    the ``terminated_at`` migration (they get charged for tokens
    only — no infra-occupancy fee on grandfathered turns).
    """
    result = await db.execute(
        select(
            SessionTurn.input_tokens,
            SessionTurn.output_tokens,
            SessionTurn.created_at,
            SessionTurn.terminated_at,
        ).where(SessionTurn.id == turn_id)
    )
    row = result.one_or_none()
    if row is None or row[0] is None or row[1] is None:
        return None
    in_tokens, out_tokens, created_at, terminated_at = row
    turn_seconds = (
        (terminated_at - created_at).total_seconds() if terminated_at is not None else 0.0
    )
    return int(in_tokens), int(out_tokens), turn_seconds


async def settle_turn(
    db: AsyncSession,
    *,
    reservation_id: int,
    actual_input_tokens: int,
    actual_output_tokens: int,
    turn_seconds: float,
) -> None:
    """Close ``reservation_id`` with the actual three-factor cost.

    Posts **two** ledger rows in one transaction (under the user-row
    lock used by the internal helper):

    1. ``+reserved`` reversing the original RESERVE.
    2. ``-actual``  debiting real cost computed from the snapshot
       (tokens + duration + model fee).

    Net balance delta: ``+reserved - actual`` (typically positive —
    the user gets the over-reserved difference back).

    Idempotent: a reservation already in a terminal state is a no-op.
    Does **not** commit — caller owns transaction lifetime.
    """
    reservation = await _load_reservation_for_update(db, reservation_id)
    if reservation is None:
        logger.warning("settle_turn: reservation %s not found", reservation_id)
        return
    if reservation.state is not CreditReservationState.OPEN:
        logger.info(
            "settle_turn: reservation %s already %s — no-op",
            reservation_id,
            reservation.state.value,
        )
        return

    rate: RateSnapshot = normalize_rate_snapshot(reservation.rate_snapshot)
    actual = cost_micro_credits(
        rate,
        input_tokens=actual_input_tokens,
        output_tokens=actual_output_tokens,
        turn_seconds=turn_seconds,
    )

    # Two paired rows. The sign + ``kind=SETTLE`` already
    # disambiguates them (positive = reservation reversal, negative =
    # actual debit), so no extra discriminator on ``reference``.
    await insert_ledger_and_bump_balance(
        db,
        user_id=reservation.user_id,
        amount=+reservation.reserved,
        kind=CreditLedgerKind.SETTLE,
        reservation_id=reservation.id,
    )
    await insert_ledger_and_bump_balance(
        db,
        user_id=reservation.user_id,
        amount=-actual,
        kind=CreditLedgerKind.SETTLE,
        reservation_id=reservation.id,
        reference={
            "turn_id": reservation.turn_id,
            "actual": {
                "input_tokens": actual_input_tokens,
                "output_tokens": actual_output_tokens,
                "turn_seconds": turn_seconds,
            },
        },
    )

    reservation.state = CreditReservationState.SETTLED
    reservation.settled_at = func.now()
    await db.flush()

    logger.info(
        "credit settled: reservation=%s user=%s reserved=%s actual=%s delta=%s",
        reservation.id,
        reservation.user_id,
        reservation.reserved,
        actual,
        reservation.reserved - actual,
    )


async def refund_reservation(
    db: AsyncSession,
    *,
    reservation_id: int,
    reason: dict | str,
) -> None:
    """Close ``reservation_id`` with **zero** actual cost (full refund).

    One ``+reserved`` REFUND ledger row, state → CANCELLED. Used when
    the turn failed, was cancelled, or the worker was lost mid-flight
    — the user got no value, so we don't charge.

    ``reason`` is structured (dict goes verbatim into ``reference``;
    a bare string is wrapped as ``{"cause": reason}`` for backward
    compatibility). Prefer the dict form so callers don't have to
    parse f-string-encoded fields downstream.

    Idempotent in the same way as :func:`settle_turn`.
    """
    reservation = await _load_reservation_for_update(db, reservation_id)
    if reservation is None:
        logger.warning("refund: reservation %s not found", reservation_id)
        return
    if reservation.state is not CreditReservationState.OPEN:
        logger.info(
            "refund: reservation %s already %s — no-op",
            reservation_id,
            reservation.state.value,
        )
        return

    reason_payload = reason if isinstance(reason, dict) else {"cause": reason}
    await insert_ledger_and_bump_balance(
        db,
        user_id=reservation.user_id,
        amount=+reservation.reserved,
        kind=CreditLedgerKind.REFUND,
        reservation_id=reservation.id,
        reference=reason_payload,
    )
    reservation.state = CreditReservationState.CANCELLED
    reservation.settled_at = func.now()
    await db.flush()

    logger.info(
        "credit refunded: reservation=%s user=%s reserved=%s reason=%s",
        reservation.id,
        reservation.user_id,
        reservation.reserved,
        reason_payload,
    )


async def settle_open_for_session(
    db: AsyncSession,
    session_id: UUID,
) -> None:
    """Close the OPEN reservation for ``session_id``, if any.

    **Self-contained safety**: verifies the session is in a terminal
    state before settling/refunding. A premature trigger (e.g. an
    errant ``settle:notify`` publish, a mistaken manual call, a
    future producer that fires before the worker's terminal commit)
    is a no-op rather than a wrong refund — the next legitimate
    trigger (sweeper poll, real terminal publish, lazy sweep) picks
    the reservation up once the session is genuinely terminal.

    Reads usage from ``session_turn`` (durable) — never touches Redis.
    Idempotent: if no OPEN reservation matches, returns. Does **not**
    commit — caller owns the transaction.
    """
    result = await db.execute(
        select(CreditReservation, Session.status)
        .join(Session, Session.id == CreditReservation.session_id, isouter=True)
        .where(
            CreditReservation.session_id == session_id,
            CreditReservation.state == CreditReservationState.OPEN,
        )
    )
    row = result.one_or_none()
    if row is None:
        return  # nothing to settle — no OPEN reservation for this session
    reservation, session_status = row

    if not _is_session_terminal(session_status):
        # Turn still running (or session row missing, which the
        # outer join surfaces as NULL status). A premature trigger
        # lands here — leave the reservation OPEN for the legitimate
        # trigger to settle once the worker actually commits terminal.
        return

    usage = await _read_usage_and_duration_from_session_turn(
        db,
        reservation.turn_id,
    )
    if usage is None:
        await refund_reservation(
            db,
            reservation_id=reservation.id,
            reason={"cause": "usage_missing_from_session_turn"},
        )
        return
    actual_in, actual_out, turn_seconds = usage
    await settle_turn(
        db,
        reservation_id=reservation.id,
        actual_input_tokens=actual_in,
        actual_output_tokens=actual_out,
        turn_seconds=turn_seconds,
    )


async def settle_open_for_user(
    db: AsyncSession,
    user_id: int,
) -> None:
    """Lazy sweep: settle any of ``user_id``'s OPEN reservations whose
    session is already terminal (or deleted).

    Called from user-facing endpoints (``GET /credits``,
    ``queue_user_message``). The sweeper uses a similar but
    user-agnostic scan path.

    Routing:

    - session hard-deleted (``session_id IS NULL`` after the SET-NULL FK
      kicked in — an operator or test teardown; the app only soft-deletes,
      settling first) → refund, nothing is left to measure;
    - session non-terminal → not selected, the turn isn't finished;
    - session terminal + usage on ``session_turn`` → settle with that
      usage (a FAILED turn that recorded measured tokens settles here too);
    - session terminal + ``session_turn`` usage NULL (no measurement —
      worker died before the fenced write, or a failure with no captured
      usage) → refund.

    **Lock order.** Every reservation this sweep will close is locked by
    the selecting statement, in id order, before any of them is settled.
    Each settle then takes the user-row lock, so the sweep holds its
    reservations before the user row — the order every single-reservation
    path keeps (the sweeper, the settle subscriber, recovery). Locking
    them one per iteration instead would ask for the next reservation
    while holding the user row, and deadlock against any of those paths
    holding that reservation and waiting for the user row. The id order
    keeps two concurrent sweeps for one user (a ``GET /credits`` racing
    ``queue_user_message``) from crossing each other.

    Typical N here is 0 or 1; partial index keeps the lookup cheap.
    """
    rows = await db.execute(
        select(
            CreditReservation.id,
            CreditReservation.turn_id,
            CreditReservation.session_id,
            Session.status,
        )
        .join(Session, Session.id == CreditReservation.session_id, isouter=True)
        .where(
            CreditReservation.user_id == user_id,
            CreditReservation.state == CreditReservationState.OPEN,
            or_(
                CreditReservation.session_id.is_(None),
                Session.status.in_(_TERMINAL_SESSION_STATUSES),
            ),
        )
        .order_by(CreditReservation.id.asc())
        .with_for_update(of=CreditReservation)
    )
    for reservation_id, turn_id, session_id, session_status in rows.all():
        if session_id is None:
            # FK was SET NULL by a hard delete — nothing left to
            # measure cost against, so refund.
            await refund_reservation(
                db,
                reservation_id=reservation_id,
                reason={"cause": "session_deleted"},
            )
            continue

        usage = await _read_usage_and_duration_from_session_turn(db, turn_id)
        if usage is None:
            await refund_reservation(
                db,
                reservation_id=reservation_id,
                reason={
                    "cause": "usage_missing_from_session_turn",
                    "session_status": session_status.value,
                },
            )
            continue
        actual_in, actual_out, turn_seconds = usage
        await settle_turn(
            db,
            reservation_id=reservation_id,
            actual_input_tokens=actual_in,
            actual_output_tokens=actual_out,
            turn_seconds=turn_seconds,
        )
