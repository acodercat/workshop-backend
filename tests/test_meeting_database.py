"""The paths whose correctness is the database's: unique-constraint races,
compare-and-swap writes, ``SKIP LOCKED`` claims fenced by a lease token.

Opt-in (``RUN_DB_TESTS=1``) against a scratch database at alembic head;
every test creates its own rows under fresh identities and leaves them.
"""

import asyncio
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
from sqlalchemy import select, update

from app.database import AsyncSessionLocal
from app.integrations.meeting.transport import MeetingSession
from app.models.meeting_recording import (
    ArchiveState,
    MeetingRecording,
    MeetingRecordingWindow,
    RecordingKind,
    RecordingStatus,
)
from app.services.identity import signin
from app.services.identity.provider import ExternalIdentity, ProviderGrant
from app.services.meeting import recordings
from app.services.meeting.delegation import meeting_actor
from app.workers import meeting_archiver
from config import settings
from tests.conftest import requires_database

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
