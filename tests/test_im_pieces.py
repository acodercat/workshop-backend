"""Sending an answer as pieces without sending a piece twice."""

import pytest

from app.integrations.im.pieces import SentPieces


class _Platform:
    def __init__(self, failing_at: set[tuple[int, int]] | None = None) -> None:
        self.delivered: list[str] = []
        self.attempt = 0
        self.failing_at = failing_at or set()

    async def send_one(self, index: int, piece: str) -> None:
        if (self.attempt, index) in self.failing_at:
            raise RuntimeError("refused")
        self.delivered.append(piece)


async def test_a_retry_starts_from_the_first_piece_not_delivered() -> None:
    platform = _Platform(failing_at={(0, 1)})
    sent = SentPieces()

    with pytest.raises(RuntimeError):
        await sent.send("k", ["a", "b", "c"], platform.send_one)
    platform.attempt = 1
    await sent.send("k", ["a", "b", "c"], platform.send_one)

    assert platform.delivered == ["a", "b", "c"]


async def test_an_answer_delivered_whole_is_not_sent_again() -> None:
    platform = _Platform()
    sent = SentPieces()

    await sent.send("k", ["a", "b"], platform.send_one)
    await sent.send("k", ["a", "b"], platform.send_one)

    assert platform.delivered == ["a", "b"]


async def test_other_answers_are_their_own() -> None:
    platform = _Platform()
    sent = SentPieces()

    await sent.send("k1", ["a"], platform.send_one)
    await sent.send("k2", ["a"], platform.send_one)

    assert platform.delivered == ["a", "a"]


async def test_only_the_most_recent_answers_are_remembered() -> None:
    platform = _Platform()
    sent = SentPieces(answers_kept=2)

    for key in ("k1", "k2", "k3"):
        await sent.send(key, ["x"], platform.send_one)
    await sent.send("k1", ["x"], platform.send_one)  # forgotten: sent again
    await sent.send("k3", ["x"], platform.send_one)  # remembered: skipped

    assert platform.delivered == ["x"] * 4
