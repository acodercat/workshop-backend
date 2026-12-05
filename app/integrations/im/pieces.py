"""Sending an answer that went out as several messages, without sending a
piece twice.

An answer longer than a platform takes in one message goes as pieces, and
any piece may fail; the outbox then sends the whole answer again, under the
same idempotency key. A platform that dedupes by a key per piece drops the
repeats; one that does not would show the user the first pieces twice. So
the pieces of each answer delivered are remembered, and skipped on the next
attempt.

One record per account, kept by the gateway across the account's channels,
so a resend after a reconnect skips them too; the outbox resends the very
pieces it composed the first time, so the count names the same text. Kept
by the process: after a restart an answer starts from its first piece
again, which a platform that dedupes still drops. Bounded, so a long-lived
account does not keep every answer it sent.
"""

from collections import OrderedDict
from collections.abc import Awaitable, Callable, Sequence

# Answers remembered: far more than are ever being retried at once.
_ANSWERS_KEPT = 256


class SentPieces:
    """Which pieces of an account's recent answers were delivered."""

    def __init__(self, answers_kept: int = _ANSWERS_KEPT) -> None:
        self._answers_kept = answers_kept
        # Idempotency key → how many of its pieces went, in order.
        self._sent: OrderedDict[str, int] = OrderedDict()

    async def send(
        self,
        idempotency_key: str,
        pieces: Sequence[str],
        send_one: Callable[[int, str], Awaitable[None]],
    ) -> None:
        """Send ``pieces`` in order with ``send_one(index, piece)``, from the
        first not yet delivered. A failure raises out of ``send_one`` with
        the pieces before it remembered."""
        for index in range(self._sent.get(idempotency_key, 0), len(pieces)):
            await send_one(index, pieces[index])
            self._remember(idempotency_key, index + 1)

    def _remember(self, idempotency_key: str, count: int) -> None:
        self._sent[idempotency_key] = count
        self._sent.move_to_end(idempotency_key)
        while len(self._sent) > self._answers_kept:
            self._sent.popitem(last=False)
