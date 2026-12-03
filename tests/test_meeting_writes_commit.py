"""Every meeting write commits in its endpoint.

The meeting services flush and leave the commit to the endpoint, as the
project's services do; an endpoint that forgot would answer 2xx and lose
the change with the request's session. The services are patched out: what
they do has its own tests, and what is under test here is only whether the
endpoint persists it.
"""

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.api.public import meeting, meeting_library
from app.services.meeting import recordings, templates

_PRINCIPAL = SimpleNamespace(user=SimpleNamespace(id=1), session_id="s")
_USER = SimpleNamespace(id=1)
_CTX = SimpleNamespace(user_id=1)

# (service module, function patched, endpoint called with the db)
_WRITES: list[tuple[Any, str, Callable[[Any], Awaitable[Any]]]] = [
    (recordings, "start_live", lambda db: meeting.start_live_recording(MagicMock(), _CTX, db)),
    (
        recordings,
        "register_upload",
        lambda db: meeting.register_recording_upload(MagicMock(), _PRINCIPAL, db),
    ),
    (
        recordings,
        "append_audio",
        lambda db: meeting.append_recording_audio(MagicMock(), "r", 0, _PRINCIPAL, db),
    ),
    (recordings, "add_line", lambda db: meeting.add_recording_line(MagicMock(), "r", 0, _CTX, db)),
    (
        recordings,
        "finish",
        lambda db: meeting.finish_recording(MagicMock(units=1), "r", _PRINCIPAL, db),
    ),
    (recordings, "retry", lambda db: meeting.retry_recording("r", _PRINCIPAL, db)),
    (recordings, "dismiss", lambda db: meeting.dismiss_recording("r", _PRINCIPAL, db)),
    (templates, "create", lambda db: meeting_library.create_template(MagicMock(), db, _USER)),
    (
        templates,
        "set_default",
        lambda db: meeting_library.set_default_template(MagicMock(), db, _USER),
    ),
    (
        templates,
        "update_template",
        lambda db: meeting_library.update_template("t", MagicMock(), db, _USER),
    ),
    (templates, "copy", lambda db: meeting_library.copy_template("t", db, _USER)),
    (templates, "remove", lambda db: meeting_library.delete_template("t", db, _USER)),
]


@pytest.mark.parametrize(
    ("module", "name", "call"), _WRITES, ids=[f"{m.__name__}.{n}" for m, n, _ in _WRITES]
)
async def test_the_endpoint_commits(monkeypatch, module, name, call) -> None:
    monkeypatch.setattr(module, name, AsyncMock(return_value=None))
    monkeypatch.setattr(meeting, "read_capped_body", AsyncMock(return_value=b"\x00\x00"))
    monkeypatch.setattr(meeting, "LineTranslation", MagicMock())
    monkeypatch.setattr(meeting, "RecordingCreated", MagicMock())
    db = AsyncMock()

    await call(db)

    db.commit.assert_awaited_once()
