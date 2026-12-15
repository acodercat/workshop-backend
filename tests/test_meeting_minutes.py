"""Who writes and translates minutes, and what happens when they cannot."""

from collections.abc import AsyncIterator
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from app.errors import (
    MeetingGenerationFailedError,
    MeetingNoTranscriptError,
    MeetingSessionExpiredError,
)
from app.models.meeting_settings import MinutesSource
from app.schemas.meeting import MinutesDraft, MinutesDraftRequest
from app.services.generation import (
    Finished,
    GenerationEvent,
    Started,
    TextChunk,
    TextRestarted,
)
from app.services.meeting import hosted, minutes, templates
from app.services.meeting.settings import CurrentSettings
from tests.meeting_fakes import FakeMeeting, library_holding, meeting_context_for


class _TranslatingMeeting(FakeMeeting):
    def __init__(self, translation: httpx.Response) -> None:
        super().__init__()
        self.translation = translation
        self.record["list"][0]["overview_en"] = ""
        self.asked = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/meeting/api/v1/translate_overview":
            self.asked = True
            return self.translation
        return super().__call__(request)


_BROKEN = httpx.Response(
    200, headers={"content-type": "text/event-stream"}, content="event: ERROR\ndata: {}\n\n"
)


class _WritingMeeting(FakeMeeting):
    """Meeting writing minutes: it answers ``reload_overview`` with
    ``written`` and, as Meeting does, stores ``stored`` on the record."""

    def __init__(self, written: httpx.Response, *, stored: str = "") -> None:
        super().__init__()
        self.written = written
        self.stored = stored
        self.record["list"][0]["overview_tc"] = ""

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/meeting/api/v1/reload_overview":
            self.record["list"][0]["overview_tc"] = self.stored
            return self.written
        return super().__call__(request)


def _sse(*blocks: str) -> httpx.Response:
    return httpx.Response(
        200, headers={"content-type": "text/event-stream"}, content="\n\n".join(blocks) + "\n\n"
    )


_WRITTEN = _sse(
    'event: APPEND\ndata: {"answer": "新"}',
    'event: APPEND\ndata: {"answer": "紀要"}',
    'event: FINISH\ndata: {"answer": "新紀要"}',
)
_CUT_SHORT = _sse('event: APPEND\ndata: {"answer": "新"}')


def _model_writes(monkeypatch, *pieces: str) -> MagicMock:
    """The model writing minutes in ``pieces``."""

    async def stream(*_: Any, **__: Any) -> AsyncIterator[str]:
        for piece in pieces:
            yield piece

    writer = MagicMock(side_effect=stream)
    monkeypatch.setattr(minutes, "stream_completion", writer)
    return writer


async def _events(stream: AsyncIterator[GenerationEvent[Any]]) -> list[GenerationEvent[Any]]:
    return [event async for event in stream]


def _source(monkeypatch, source: MinutesSource) -> AsyncMock:
    current = CurrentSettings(source=source, model="test-model", revision=0)
    monkeypatch.setattr(minutes.settings, "read", AsyncMock(return_value=current))
    model = AsyncMock(return_value="from the model")
    monkeypatch.setattr(minutes, "complete", model)
    return model


async def test_stored_minutes_in_the_language_win(monkeypatch) -> None:
    model = _source(monkeypatch, MinutesSource.AUTO)
    async with meeting_context_for(FakeMeeting()) as ctx:
        text = await minutes.translate(
            ctx, AsyncMock(), "m1", language="tc", source_language=None, content="ignored"
        )

    assert text.content == "舊紀要"
    model.assert_not_awaited()


async def test_between_chinese_scripts_is_a_conversion(monkeypatch) -> None:
    model = _source(monkeypatch, MinutesSource.AUTO)
    async with meeting_context_for(FakeMeeting()) as ctx:
        text = await minutes.translate(
            ctx, AsyncMock(), "m1", language="sc", source_language="tc", content="會議紀錄"
        )

    assert text.content == "会议纪录"
    model.assert_not_awaited()


async def test_auto_falls_back_to_the_model_when_meeting_cannot(monkeypatch) -> None:
    model = _source(monkeypatch, MinutesSource.AUTO)
    async with meeting_context_for(_TranslatingMeeting(_BROKEN)) as ctx:
        text = await minutes.translate(
            ctx, AsyncMock(), "m1", language="en", source_language="tc", content="會議"
        )

    assert text.content == "from the model"
    model.assert_awaited_once()


async def test_meeting_only_does_not_fall_back(monkeypatch) -> None:
    model = _source(monkeypatch, MinutesSource.MEETING)
    async with meeting_context_for(_TranslatingMeeting(_BROKEN)) as ctx:
        with pytest.raises(MeetingGenerationFailedError):
            await minutes.translate(
                ctx, AsyncMock(), "m1", language="en", source_language="tc", content="會議"
            )

    model.assert_not_awaited()


async def test_system_only_never_asks_meeting(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.SYSTEM)
    meeting = _TranslatingMeeting(httpx.Response(500))
    async with meeting_context_for(meeting) as ctx:
        text = await minutes.translate(
            ctx, AsyncMock(), "m1", language="en", source_language="tc", content="會議"
        )

    assert text.content == "from the model"
    assert not meeting.asked


async def test_a_translation_holds_no_database_connection_while_it_runs(monkeypatch) -> None:
    db = AsyncMock()
    _source(monkeypatch, MinutesSource.SYSTEM)

    async def translating(*_: Any, **__: Any) -> str:
        # The settings' read is over before the slow part starts.
        db.rollback.assert_awaited_once()
        return "translated"

    monkeypatch.setattr(minutes, "complete", translating)
    async with meeting_context_for(FakeMeeting()) as ctx:
        text = await minutes.translate(
            ctx, db, "m1", language="en", source_language="tc", content="會議"
        )

    assert text.content == "translated"


async def test_a_translation_of_the_stored_minutes_is_stored_with_them(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.SYSTEM)
    fake = FakeMeeting()
    async with meeting_context_for(fake) as ctx:
        before = await hosted.read(ctx, "m1")
        translated = await minutes.translate(
            ctx, AsyncMock(), "m1", language="en", source_language="tc", content="舊紀要"
        )
        after = await hosted.read(ctx, "m1")

    assert (translated.language, translated.content) == ("en", "from the model")
    # Answered at the revision after storing, as written minutes are.
    assert translated.revision == after.revision != before.revision
    assert (after.overviews.tc, after.overviews.en) == ("舊紀要", "from the model")


async def test_a_translation_of_other_text_is_not_stored(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.SYSTEM)
    fake = FakeMeeting()
    async with meeting_context_for(fake) as ctx:
        translated = await minutes.translate(
            ctx, AsyncMock(), "m1", language="en", source_language="tc", content="草稿"
        )

    assert translated.content == "from the model"
    assert fake.writes == []


async def test_minutes_already_stored_are_not_regenerated() -> None:
    async with meeting_context_for(FakeMeeting()) as ctx:
        events = await _events(minutes.stream_minutes(ctx, AsyncMock(), "m1", preferred="sc"))

    assert isinstance(events[0], Started)
    result = events[-1]
    assert isinstance(result, Finished)
    # No Simplified copy is stored; the Traditional one is returned with a
    # derived Simplified variant.
    assert result.result.language == "tc"
    assert result.result.variants["sc"] == "旧纪要"


async def test_no_transcript_is_refused_before_writing_starts() -> None:
    fake = FakeMeeting()
    fake.record["list"][0]["recognition_message"] = []
    async with meeting_context_for(fake) as ctx:
        with pytest.raises(MeetingNoTranscriptError):
            await anext(minutes.stream_draft(ctx, AsyncMock(), "m1", template=None))


async def test_meeting_writes_minutes_and_the_result_is_what_it_stored(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.MEETING)
    fake = _WritingMeeting(_WRITTEN, stored="新紀要（已存）")
    async with meeting_context_for(fake) as ctx:
        events = await _events(minutes.stream_minutes(ctx, AsyncMock(), "m1", preferred="tc"))

    assert [event.text for event in events if isinstance(event, TextChunk)] == ["新", "紀要"]
    result = events[-1]
    assert isinstance(result, Finished)
    assert result.result.content == "新紀要（已存）"


async def test_a_stream_cut_short_still_answers_with_what_meeting_stored(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.MEETING)
    fake = _WritingMeeting(_CUT_SHORT, stored="完整的紀要")
    async with meeting_context_for(fake) as ctx:
        events = await _events(minutes.stream_minutes(ctx, AsyncMock(), "m1", preferred="tc"))

    result = events[-1]
    assert isinstance(result, Finished)
    assert result.result.content == "完整的紀要"


async def test_auto_restarts_with_the_model_when_meeting_fails_mid_way(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.AUTO)
    _model_writes(monkeypatch, "from ", "the model")
    fake = _WritingMeeting(_sse('event: APPEND\ndata: {"answer": "新"}', "event: ERROR\ndata: {}"))
    async with meeting_context_for(fake) as ctx:
        events = await _events(minutes.stream_draft(ctx, AsyncMock(), "m1", template=None))

    assert events[1:] == [
        TextChunk("新"),
        TextRestarted(),
        TextChunk("from "),
        TextChunk("the model"),
        Finished(MinutesDraft(content="from the model", language="tc")),
    ]


@pytest.mark.parametrize(
    ("locale", "language", "prompt", "heading"),
    [
        ("zh-HK", "tc", "繁体中文", "會議概覽"),
        ("zh-CN", "sc", "简体中文", "会议概览"),
        ("en-US", "en", "英文", "Meeting Overview"),
    ],
)
async def test_localized_draft_uses_preview_language_and_saves_to_its_slot(
    monkeypatch, locale, language, prompt, heading
) -> None:
    _source(monkeypatch, MinutesSource.SYSTEM)
    monkeypatch.setattr(templates, "_rows", AsyncMock(return_value=[]))
    monkeypatch.setattr(templates, "_default_id", AsyncMock(return_value="public-general"))
    public = (await templates.list_templates(AsyncMock(), 1, locale)).public[0]
    request = MinutesDraftRequest.model_validate({"template": public.model_dump()})
    writer = _model_writes(monkeypatch, f"## {heading}")
    fake = FakeMeeting()
    async with meeting_context_for(fake) as ctx:
        events = await _events(
            minutes.stream_draft(ctx, AsyncMock(), "m1", template=request.template)
        )
        draft = events[-1].result
        assert draft == MinutesDraft(language=language, content=f"## {heading}")
        assert prompt in writer.call_args.kwargs["instructions"]
        assert writer.call_args.kwargs["material"]["template"]["sections"] == public.sections
        assert not fake.writes
        before = await hosted.read(ctx, "m1")
        await hosted.save_minutes(
            ctx,
            "m1",
            content=draft.content,
            revision=before.revision,
            language=None if draft.language == "tc" else draft.language,
        )
        after = await hosted.read(ctx, "m1")
        assert getattr(after.overviews, language) == draft.content
        if language != "tc":
            assert after.overviews.tc == before.overviews.tc


async def test_system_source_writes_and_stores_minutes_with_the_model(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.SYSTEM)
    writer = _model_writes(monkeypatch, "from ", "the model ")
    fake = _TranslatingMeeting(httpx.Response(500))
    fake.record["list"][0]["overview_tc"] = ""
    async with meeting_context_for(fake) as ctx:
        before = await minutes.hosted.read(ctx, "m1")
        events = await _events(minutes.stream_minutes(ctx, AsyncMock(), "m1", preferred="tc"))
        after = await minutes.hosted.read(ctx, "m1")

    result = events[-1]
    assert isinstance(result, Finished)
    assert result.result.content == "from the model"
    # The meeting's first minutes are stored, whoever wrote them, and the
    # result is at the record's revision after storing.
    assert after.overviews.tc == "from the model"
    assert result.result.revision == after.revision != before.revision
    writer.assert_called_once()


async def test_the_model_is_told_the_meetings_title_and_time(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.SYSTEM)
    writer = _model_writes(monkeypatch, "from the model")
    fake = FakeMeeting()
    # 2026-12-09 01:30 UTC: 09:30 in the business timezone (UTC+8).
    fake.record["meeting_info"]["meeting_time_sec"] = 1796779800
    async with meeting_context_for(fake) as ctx:
        await _events(minutes.stream_draft(ctx, AsyncMock(), "m1", template=None))

    meeting = writer.call_args.kwargs["material"]["meeting"]
    assert meeting == {"title": "Board", "time": "2026-12-09 09:30"}


async def test_a_meeting_time_without_a_zone_is_told_as_it_reads(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.SYSTEM)
    writer = _model_writes(monkeypatch, "from the model")
    fake = FakeMeeting()
    fake.record["meeting_info"].pop("meeting_time_sec", None)
    fake.record["meeting_info"]["meeting_time"] = "2026-12-09T10:00:00"
    async with meeting_context_for(fake) as ctx:
        await _events(minutes.stream_draft(ctx, AsyncMock(), "m1", template=None))

    # Not shifted by the server's own zone.
    assert writer.call_args.kwargs["material"]["meeting"]["time"] == "2026-12-09 10:00"


async def test_minutes_meeting_wrote_but_did_not_store_are_stored(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.MEETING)
    fake = _WritingMeeting(_WRITTEN)
    async with meeting_context_for(fake) as ctx:
        events = await _events(minutes.stream_minutes(ctx, AsyncMock(), "m1", preferred="tc"))
        after = await minutes.hosted.read(ctx, "m1")

    result = events[-1]
    assert isinstance(result, Finished)
    assert after.overviews.tc == result.result.content == "新紀要"
    assert result.result.revision == after.revision


async def test_minutes_meeting_refuses_to_store_are_answered_unsaved(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.SYSTEM)
    _model_writes(monkeypatch, "from the model")
    fake = FakeMeeting()
    fake.record["list"][0]["overview_tc"] = ""
    fake.drop_writes = True
    async with meeting_context_for(fake) as ctx:
        before = await minutes.hosted.read(ctx, "m1")
        events = await _events(minutes.stream_minutes(ctx, AsyncMock(), "m1", preferred="tc"))

    result = events[-1]
    assert isinstance(result, Finished)
    assert result.result.content == "from the model"
    # Unsaved: still at the revision read before writing, for the user to save.
    assert result.result.revision == before.revision


async def test_a_session_meeting_ended_while_storing_signs_the_user_out(monkeypatch) -> None:
    # Not an unsaved draft: every later request would fail the same way.
    _source(monkeypatch, MinutesSource.SYSTEM)
    _model_writes(monkeypatch, "from the model")
    monkeypatch.setattr(
        minutes.hosted,
        "save_minutes",
        AsyncMock(side_effect=MeetingSessionExpiredError("Meeting ended this session.")),
    )
    fake = FakeMeeting()
    fake.record["list"][0]["overview_tc"] = ""
    async with meeting_context_for(fake) as ctx:
        with pytest.raises(MeetingSessionExpiredError):
            await _events(minutes.stream_minutes(ctx, AsyncMock(), "m1", preferred="tc"))


async def test_a_client_leaving_mid_way_releases_the_lock(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.MEETING)
    async with meeting_context_for(_WritingMeeting(_WRITTEN)) as ctx:
        stream = minutes.stream_minutes(ctx, AsyncMock(), "m1", preferred="tc")
        assert isinstance(await anext(stream), Started)
        assert isinstance(await anext(stream), TextChunk)
        assert ctx.redis.values  # type: ignore[attr-defined]
        await stream.aclose()

        assert not ctx.redis.values  # type: ignore[attr-defined]


async def test_a_concurrent_writer_is_waited_for_not_duplicated(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.MEETING)
    fake = FakeMeeting()
    fake.record["list"][0]["overview_tc"] = ""
    async with meeting_context_for(fake) as ctx:
        detail = await minutes.hosted.meeting_detail(ctx, library_holding(), "m1")
        key = f"meeting_minutes:{ctx.user_id}:m1:{detail.remote.revision}"
        ctx.redis.values[key] = "another request"  # type: ignore[attr-defined]

        async def other_writer_finishes(_: float) -> None:
            fake.record["list"][0]["overview_tc"] = "由另一個請求寫成"
            del ctx.redis.values[key]  # type: ignore[attr-defined]

        monkeypatch.setattr(minutes.asyncio, "sleep", other_writer_finishes)
        events = await _events(minutes.stream_minutes(ctx, AsyncMock(), "m1", preferred="tc"))

    assert isinstance(events[0], Started)
    result = events[-1]
    assert isinstance(result, Finished)
    assert result.result.content == "由另一個請求寫成"


async def test_model_draft_sends_transcript_without_line_numbers(monkeypatch) -> None:
    _source(monkeypatch, MinutesSource.SYSTEM)
    writer = _model_writes(monkeypatch, "## 概覽\n\n摘要")
    async with meeting_context_for(FakeMeeting()) as ctx:
        events = await _events(minutes.stream_draft(ctx, AsyncMock(), "m1", template=None))

    assert isinstance(events[-1], Finished)
    material = writer.call_args.kwargs["material"]
    assert material["extracted_notes"] == "A: hi"
