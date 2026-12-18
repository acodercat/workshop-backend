"""Pictures in minutes are logo uploads named by the editor's Markdown image URL."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from app.errors import MeetingLogoNotFoundError
from app.integrations.meeting.records import Overviews
from app.services.meeting import hosted, logos, minutes_backup, minutes_branding
from app.services.meeting.logos import referenced_logo_ids

_ONE = "11111111-1111-4111-8111-111111111111"
_TWO = "22222222-2222-4222-8222-222222222222"


def test_referenced_logo_ids_keep_embedded_pictures_once_in_order() -> None:
    content = (
        f"见 ![现场](/api/meeting-library/logos/{_ONE})。\n\n"
        f"再来一张 ![重复](/api/meeting-library/logos/{_ONE.upper()})\n\n"
        f'![板书](/api/meeting-library/logos/{_TWO} "白板")\n\n'
        "![外链](https://example.com/a.png)\n"
    )
    assert referenced_logo_ids(content) == [_ONE, _TWO]


def test_referenced_logo_ids_ignore_prose_and_non_image_links() -> None:
    assert referenced_logo_ids("纪要里没有图片。") == []
    assert referenced_logo_ids(f"纯文字提到 /api/meeting-library/logos/{_ONE}") == []
    assert referenced_logo_ids(f"[链接](/api/meeting-library/logos/{_ONE})") == []
    assert referenced_logo_ids("![坏链接](/api/meeting-library/logos/not-a-uuid)") == []


async def test_save_minutes_retains_embedded_pictures_before_remote_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = MagicMock(user_id=7)
    db = AsyncMock()
    db.scalar.return_value = True
    monkeypatch.setattr(minutes_branding, "read_binding", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(minutes_backup, "_keep", AsyncMock())

    calls: list[str] = []

    async def fake_retain(session, user_id: int, content: str) -> None:
        assert session is db and user_id == 7
        assert referenced_logo_ids(content) == [_ONE]
        calls.append("retain")

    async def fake_save(*_args, **_kwargs) -> Overviews:
        calls.append("save")
        return Overviews(tc="旧纪要", sc="", en="")

    monkeypatch.setattr(logos, "retain_referenced", fake_retain)
    monkeypatch.setattr(hosted, "save_minutes", fake_save)

    await minutes_backup.save_minutes(
        ctx,
        db,
        "m1",
        content=f"![图](/api/meeting-library/logos/{_ONE})",
        revision="rev1",
    )
    assert calls == ["retain", "save"]


async def test_save_minutes_aborts_before_remote_write_when_embedded_picture_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ctx = MagicMock(user_id=7)
    db = AsyncMock()
    db.scalar.return_value = True
    monkeypatch.setattr(minutes_branding, "read_binding", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(
        logos,
        "retain_referenced",
        AsyncMock(side_effect=MeetingLogoNotFoundError("expired")),
    )
    remote_save = AsyncMock()
    monkeypatch.setattr(hosted, "save_minutes", remote_save)

    with pytest.raises(MeetingLogoNotFoundError):
        await minutes_backup.save_minutes(
            ctx,
            db,
            "m1",
            content=f"![图](/api/meeting-library/logos/{_ONE})",
            revision="rev1",
        )
    remote_save.assert_not_awaited()
