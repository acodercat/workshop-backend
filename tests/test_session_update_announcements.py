"""``session.updated``: a session's row, as the list reads it, for the
user's other tabs and devices once it was renamed, pinned or moved —
without its status, which ``session.status_changed`` owns."""

import json
import uuid
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from app.models.session import AgentType, SessionStatus, Tier
from app.schemas.session import SessionResponse
from app.services.redis import USER_EVENTS_CHANNEL
from app.services.user import publish_session_update


def _session() -> SessionResponse:
    now = datetime.now(UTC)
    return SessionResponse(
        id=uuid.uuid4(),
        user_id=7,
        title="Quarterly plan",
        status=SessionStatus.COMPLETE,
        tier=Tier.FAST,
        agent_type=AgentType.FULL,
        project_id=None,
        expert_id=None,
        created_at=now,
        updated_at=now,
        pinned_at=None,
        im_platform=None,
        mail_conversation=False,
        thinking_effort=None,
    )


async def test_the_payload_is_the_row_as_the_list_reads_it_but_its_status() -> None:
    redis = AsyncMock()
    session = _session()

    await publish_session_update(redis, user_id=7, session=session)

    channel, raw = redis.publish.await_args.args
    assert channel == USER_EVENTS_CHANNEL
    payload = json.loads(raw)
    assert payload["user_id"] == 7
    assert payload["event"]["type"] == "session.updated"
    # A rename read RUNNING just before the turn ended must not put a
    # spinner back on a finished session in the user's other tabs.
    assert payload["event"]["session"] == session.model_dump(mode="json", exclude={"status"})
    assert isinstance(payload["event"]["ts"], float)


async def test_a_failed_publish_does_not_raise() -> None:
    # Called after a commit: the write already happened and must not 500.
    redis = AsyncMock()
    redis.publish.side_effect = ConnectionError("redis down")

    await publish_session_update(redis, user_id=7, session=_session())
