"""The paths whose correctness is the database's: unique-constraint races,
compare-and-swap writes, ``SKIP LOCKED`` claims fenced by a lease token.

Opt-in (``RUN_DB_TESTS=1``) against a scratch database at alembic head;
every test creates its own rows under fresh identities and leaves them.
"""

import asyncio
import dataclasses
import json
import uuid
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from sqlalchemy import select, update

from app.database import AsyncSessionLocal
from app.errors import MeetingGenerationBusyError, RecordingConflictError
from app.integrations.meeting.transport import MeetingSession
from app.models.meeting_recording import (
    ArchiveState,
    CaptionTarget,
    MeetingLiveSummary,
    MeetingRecording,
    MeetingRecordingLine,
    MeetingRecordingWindow,
    RecordingKind,
    RecordingStatus,
)
from app.models.meeting_settings import MinutesSource
from app.schemas.meeting import CaptionLine, LiveSummary
from app.schemas.meeting_library import TermDraft
from app.services.generation import Finished
from app.services.identity import signin
from app.services.identity.provider import ExternalIdentity, ProviderGrant
from app.services.meeting import live_summary, recordings, terms, topics
from app.services.meeting.delegation import meeting_actor
from app.services.meeting.settings import CurrentSettings
from app.workers import meeting_archiver
from config import settings
from tests.conftest import requires_database
from tests.meeting_fakes import FakeMeeting, FakeRedis, meeting_context_for

pytestmark = requires_database


def _provider(subject: str) -> MagicMock:
    provider = MagicMock()
    provider.authenticate = AsyncMock(
        return_value=ProviderGrant(
            identity=ExternalIdentity(
                provider="meeting",
                issuer="https://meeting.test",
                subject=subject,
                email=None,
                display_name="Tester",
            ),
            credential=MeetingSession("p1", "d1"),
        )
    )
    return provider


async def _sign_in(provider: MagicMock) -> signin.SignedIn:
    async with AsyncSessionLocal() as db:
        return await signin.sign_in(db, provider, account="a", password="b")


async def test_racing_first_sign_ins_create_one_account() -> None:
    provider = _provider(f"race-{uuid.uuid4()}")

    results = await asyncio.gather(*(_sign_in(provider) for _ in range(4)))

    assert len({result.user.id for result in results}) == 1


def _session_id(signed_in: signin.SignedIn) -> uuid.UUID:
    claims = jwt.decode(
        signed_in.access_token, settings.secret_key, algorithms=[settings.algorithm]
    )
    return uuid.UUID(claims["sid"])


async def test_a_rotated_credential_is_written_back_once() -> None:
    session_id = _session_id(await _sign_in(_provider(f"rotate-{uuid.uuid4()}")))
    first = await meeting_actor(session_id)
    second = await meeting_actor(session_id)
    assert first.actor.on_rotate and second.actor.on_rotate

    # Both copies saw "p1"; the first rotation wins, the second — made
    # against a value that has since changed — must not overwrite it.
    await first.actor.on_rotate(first.actor.session, MeetingSession("p2", "d1"))
    await second.actor.on_rotate(second.actor.session, MeetingSession("stale", "d1"))

    assert (await meeting_actor(session_id)).actor.session.passport == "p2"


async def _queued_recording(user_id: int) -> uuid.UUID:
    async with AsyncSessionLocal() as db:
        row = MeetingRecording(
            user_id=user_id,
            kind=RecordingKind.LIVE,
            status=RecordingStatus.ARCHIVING,
            title="t",
            meeting_time=datetime.now(UTC),
            units=1,
            samples=100,
        )
        db.add(row)
        await db.commit()
        return row.id


async def _claim_mine(recording_id: uuid.UUID) -> meeting_archiver._Claim:
    # Other rows may be queued too; claim until ours comes up, then hand
    # back every claim taken on the way so those rows stay claimable.
    skipped: list[meeting_archiver._Claim] = []
    try:
        while (claim := await meeting_archiver._claim()) is not None:
            if claim.recording_id == recording_id:
                return claim
            skipped.append(claim)
        raise AssertionError("the recording was never claimed")
    finally:
        async with AsyncSessionLocal() as db:
            for other in skipped:
                await db.execute(
                    update(MeetingRecording)
                    .where(
                        MeetingRecording.id == other.recording_id,
                        MeetingRecording.lease_token == other.token,
                    )
                    .values(lease_until=None, lease_token=None)
                )
            await db.commit()


async def test_an_archiver_whose_lease_lapsed_cannot_file_or_settle() -> None:
    user_id = (await _sign_in(_provider(f"lease-{uuid.uuid4()}"))).user.id
    recording_id = await _queued_recording(user_id)
    stale = await _claim_mine(recording_id)

    # The lease lapses and a second archiver takes the row over.
    async with AsyncSessionLocal() as db:
        await db.execute(
            update(MeetingRecording)
            .where(MeetingRecording.id == recording_id)
            .values(lease_until=None)
        )
        await db.commit()
    current = await _claim_mine(recording_id)

    # The first can neither mark the intent to file nor record an outcome.
    with pytest.raises(meeting_archiver._LostClaim):
        await meeting_archiver._mark_requested(stale)
    await meeting_archiver._settle(stale, meeting_archiver._Archived("duplicate"))

    # The second still can, exactly once.
    await meeting_archiver._mark_requested(current)
    with pytest.raises(meeting_archiver._LostClaim):
        await meeting_archiver._mark_requested(current)
    await meeting_archiver._settle(current, meeting_archiver._Archived("the-one"))

    async with AsyncSessionLocal() as db:
        row = (
            await db.execute(select(MeetingRecording).where(MeetingRecording.id == recording_id))
        ).scalar_one()
    assert row.status == RecordingStatus.ARCHIVED
    assert row.archive_state == ArchiveState.DONE
    assert row.archived_meeting_id == "the-one"
    assert row.lease_token is None


async def _recording(user_id: int, status: RecordingStatus) -> uuid.UUID:
    async with AsyncSessionLocal() as db:
        row = MeetingRecording(
            user_id=user_id,
            kind=RecordingKind.LIVE,
            status=status,
            title=status.value,
            meeting_time=datetime.now(UTC),
        )
        db.add(row)
        await db.commit()
        return row.id


async def test_the_list_holds_what_is_not_yet_a_meeting_newest_first() -> None:
    user_id = (await _sign_in(_provider(f"list-{uuid.uuid4()}"))).user.id
    other_id = (await _sign_in(_provider(f"list-other-{uuid.uuid4()}"))).user.id
    ids = {
        status: await _recording(user_id, status)
        for status in (
            RecordingStatus.RECORDING,
            RecordingStatus.ARCHIVED,
            RecordingStatus.ARCHIVING,
            RecordingStatus.FAILED,
        )
    }
    await _recording(other_id, RecordingStatus.FAILED)

    async with AsyncSessionLocal() as db:
        listed = await recordings.list_unsettled(db, user_id)

    # Created in that order, so newest first is the reverse; the archived
    # one is a meeting now, and the other user's is not this user's.
    assert [item.id for item in listed.items] == [
        str(ids[RecordingStatus.FAILED]),
        str(ids[RecordingStatus.ARCHIVING]),
        str(ids[RecordingStatus.RECORDING]),
    ]


async def test_a_dismissed_recording_takes_its_audio_with_it() -> None:
    user_id = (await _sign_in(_provider(f"dismiss-{uuid.uuid4()}"))).user.id
    recording_id = await _recording(user_id, RecordingStatus.FAILED)
    async with AsyncSessionLocal() as db:
        db.add(MeetingRecordingWindow(recording_id=recording_id, seq=0, pcm=b"\x00\x00"))
        await db.commit()

    async with AsyncSessionLocal() as db:
        await recordings.dismiss(db, user_id, str(recording_id))
        await db.commit()

    async with AsyncSessionLocal() as db:
        assert await db.get(MeetingRecording, recording_id) is None
        windows = (
            await db.execute(
                select(MeetingRecordingWindow).where(
                    MeetingRecordingWindow.recording_id == recording_id
                )
            )
        ).all()
    assert windows == []


async def _stored_lines(recording_id: uuid.UUID, *seqs: int) -> None:
    async with AsyncSessionLocal() as db:
        for seq in seqs:
            db.add(
                MeetingRecordingLine(
                    recording_id=recording_id, seq=seq, start_ms=seq * 1000, text=f"line {seq}"
                )
            )
        await db.commit()


async def test_a_caption_line_is_stored_as_heard_and_shown_as_the_terms_spell_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = (await _sign_in(_provider(f"terms-{uuid.uuid4()}"))).user.id
    async with AsyncSessionLocal() as db:
        recording = MeetingRecording(
            user_id=user_id,
            kind=RecordingKind.LIVE,
            status=RecordingStatus.RECORDING,
            title="live",
            meeting_time=datetime.now(UTC),
            target=CaptionTarget.EN_US,
        )
        db.add(recording)
        await terms.create(db, user_id, TermDraft(text="HKGAI", variants=["HK GI"]))
        await db.commit()

    async with meeting_context_for(FakeMeeting(), user_id=user_id) as ctx:
        translate = AsyncMock(return_value="HKGAI's model")
        monkeypatch.setattr(ctx.meetings, "translate_line", translate)
        async with AsyncSessionLocal() as db:
            line = CaptionLine(start_ms=0, text="HK GI 的模型")
            answered = await recordings.add_line(ctx, db, str(recording.id), seq=0, line=line)
            await db.commit()
            shown = await recordings.detail(db, user_id, str(recording.id))
            stored = await db.get(MeetingRecordingLine, (recording.id, 0))

    assert (answered.text, answered.translation) == ("HKGAI 的模型", "HKGAI's model")
    assert translate.await_args.kwargs["text"] == "HKGAI 的模型"
    assert [line.text for line in shown.transcript] == ["HKGAI 的模型"]
    # As heard, so the same line sent again is the same line.
    assert stored is not None and stored.text == "HK GI 的模型"


def _model_writes(monkeypatch: pytest.MonkeyPatch, write: Any) -> None:
    """The deployment's model, as ``write`` answers."""
    monkeypatch.setattr(live_summary, "stream_completion", write)
    monkeypatch.setattr(
        live_summary.settings,
        "read",
        AsyncMock(return_value=CurrentSettings(source=MinutesSource.AUTO, model="m", revision=0)),
    )


async def _written(ctx: Any, recording_id: uuid.UUID) -> LiveSummary:
    async with AsyncSessionLocal() as db:
        events = [
            event
            async for event in live_summary.stream_summary(
                ctx, db, str(recording_id), language="sc"
            )
        ]
    finished = events[-1]
    assert isinstance(finished, Finished)
    return finished.result


async def test_a_running_summary_takes_each_line_in_once_late_ones_too(monkeypatch) -> None:
    user_id = (await _sign_in(_provider(f"summary-{uuid.uuid4()}"))).user.id
    recording_id = await _recording(user_id, RecordingStatus.RECORDING)
    ctx = SimpleNamespace(user_id=user_id, redis=FakeRedis())
    asked: list[dict[str, Any]] = []

    async def write(model: str, *, instructions: str, material: dict[str, Any]):
        asked.append(material)
        yield f"summary {len(asked)}"

    _model_writes(monkeypatch, write)

    # Lines 0 and 2 arrive; 1 is still on its way.
    await _stored_lines(recording_id, 0, 2)
    first = await _written(ctx, recording_id)
    assert (first.version, first.content) == (1, "summary 1")
    assert [c["text"] for c in asked[0]["new_captions"]] == ["line 0", "line 2"]

    # Line 1 arrives late: the next version takes it in, on top of the first.
    await _stored_lines(recording_id, 1)
    second = await _written(ctx, recording_id)
    assert second.version == 2
    assert asked[1]["previous_summary"] == "summary 1"
    assert [c["text"] for c in asked[1]["new_captions"]] == ["line 1"]

    # Nothing new: the latest version, and the model is not asked.
    again = await _written(ctx, recording_id)
    assert again.version == 2 and len(asked) == 2

    async with AsyncSessionLocal() as db:
        kept = (
            await db.execute(
                select(MeetingLiveSummary.version)
                .where(MeetingLiveSummary.recording_id == recording_id)
                .order_by(MeetingLiveSummary.version)
            )
        ).scalars()
        recording = await recordings.detail(db, user_id, str(recording_id))
    # Every version is kept; the recording shows the latest.
    assert list(kept) == [1, 2]
    assert recording.live_summary == second


async def test_a_closed_recordings_summary_is_not_written() -> None:
    user_id = (await _sign_in(_provider(f"summary-closed-{uuid.uuid4()}"))).user.id
    recording_id = await _recording(user_id, RecordingStatus.ARCHIVING)
    ctx = SimpleNamespace(user_id=user_id, redis=FakeRedis())

    with pytest.raises(RecordingConflictError):
        async with AsyncSessionLocal() as db:
            await anext(live_summary.stream_summary(ctx, db, str(recording_id), language="sc"))


async def test_a_version_stored_first_by_another_writer_is_a_conflict(monkeypatch) -> None:
    # The lock outlived: while this version is written, another writer
    # stores the same version number first.
    user_id = (await _sign_in(_provider(f"summary-race-{uuid.uuid4()}"))).user.id
    recording_id = await _recording(user_id, RecordingStatus.RECORDING)
    ctx = SimpleNamespace(user_id=user_id, redis=FakeRedis())

    async def write(model: str, *, instructions: str, material: dict[str, Any]):
        async with AsyncSessionLocal() as db:
            db.add(
                MeetingLiveSummary(recording_id=recording_id, version=1, language="sc", content="x")
            )
            await db.commit()
        yield "mine"

    _model_writes(monkeypatch, write)
    await _stored_lines(recording_id, 0)

    with pytest.raises(MeetingGenerationBusyError):
        await _written(ctx, recording_id)
    async with AsyncSessionLocal() as db:
        line = await db.get(MeetingRecordingLine, (recording_id, 0))
    assert line is not None and line.summarized_in is None


async def test_a_meetings_topics_are_kept_per_user_and_replaced_when_redone(
    monkeypatch,
) -> None:
    owner = (await _sign_in(_provider(f"topics-{uuid.uuid4()}"))).user.id
    other = (await _sign_in(_provider(f"topics-other-{uuid.uuid4()}"))).user.id
    remote_id = f"m-{uuid.uuid4()}"
    answers = iter(["一", "二"])

    async def write(model: str, *, instructions: str, material: dict[str, Any]):
        point = {"kind": "question", "text": "t", "lines": [1]}
        topic = {"title": next(answers), "status": "open", "summary": "s", "points": [point]}
        yield json.dumps({"topics": [topic]})

    monkeypatch.setattr(topics, "stream_completion", write)
    monkeypatch.setattr(
        topics.settings,
        "read",
        AsyncMock(return_value=CurrentSettings(source=MinutesSource.AUTO, model="m", revision=0)),
    )

    meeting = FakeMeeting()
    meeting.record["meeting_info"]["meeting_id"] = remote_id
    async with meeting_context_for(meeting) as fake_ctx:
        ctx = dataclasses.replace(fake_ctx, user_id=owner)
        for _ in range(2):
            async with AsyncSessionLocal() as db:
                events = [
                    event async for event in topics.stream_topics(ctx, db, remote_id, language="tc")
                ]
    finished = events[-1]
    assert isinstance(finished, Finished)
    assert [topic.title for topic in finished.result.items] == ["二"]

    async with AsyncSessionLocal() as db:
        kept = await topics.read_topics(db, owner, remote_id)
        theirs = await topics.read_topics(db, other, remote_id)
    assert kept == finished.result
    assert kept.items[0].points[0].lines == [0]
    assert theirs is None

    # Deleted from the recycle bin: what was kept about it goes too.
    async with AsyncSessionLocal() as db:
        await topics.forget(db, owner, [remote_id])
        assert await topics.read_topics(db, owner, remote_id) is None
