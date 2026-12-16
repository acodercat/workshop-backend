"""Dictation: a clip goes to speech_recognize and the text comes back."""

import asyncio
from io import BytesIO
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock
from wave import open as open_wave

import httpx
import pytest
from fastapi import FastAPI
from pydantic import SecretStr, ValidationError

from app.api.dependencies import get_db
from app.api.public import speech as speech_api
from app.auth import authenticate_and_get_user
from app.errors import SpeechNotConfiguredError, SpeechUnavailableError
from app.exception_handlers import install_error_handlers
from app.models.user import User
from app.services import speech
from config import Settings, settings


def _wav(frame: bytes = b"\x01\x00") -> bytes:
    buf = BytesIO()
    with open_wave(buf, "wb") as wav:
        wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        wav.writeframes(frame)
    return buf.getvalue()


_ROUTE = "/speech/transcribe"
_PREVIEW = "/speech/preview"
_WAV_HEADERS = {"Content-Type": "audio/wav"}


@pytest.fixture
def api(counted_in_memory: None) -> tuple[FastAPI, MagicMock]:
    db = MagicMock(new=[], dirty=[], deleted=[], commit=AsyncMock())
    app = FastAPI()
    install_error_handlers(app)
    app.include_router(speech_api.router)
    app.dependency_overrides[get_db] = lambda: db
    app.dependency_overrides[authenticate_and_get_user] = lambda: User(id=7)
    return app, db


def _api_client(app: FastAPI) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


@pytest.mark.parametrize(
    ("content", "limit", "error"),
    [
        (b"", 1000, "speech_audio_empty"),
        (_wav()[:-1], 1000, "speech_audio_invalid"),
        (b"not a wav", 1000, "speech_audio_invalid"),
        (_wav(), len(_wav()) - 1, "speech_audio_too_large"),
    ],
)
async def test_rejects_bad_audio_before_the_provider(
    monkeypatch: pytest.MonkeyPatch,
    api: tuple[FastAPI, MagicMock],
    content: bytes,
    limit: int,
    error: str,
) -> None:
    monkeypatch.setattr(settings, "speech_max_audio_bytes", limit)
    provider = AsyncMock()
    monkeypatch.setattr(speech_api, "transcribe", provider)

    # No Content-Length: even chunked uploads have the same size limit.
    async def chunks():
        yield content[:16]
        yield content[16:]

    async with _api_client(api[0]) as client:
        response = await client.post(_ROUTE, content=chunks(), headers=_WAV_HEADERS)
    assert response.status_code == (413 if error == "speech_audio_too_large" else 400)
    assert response.json()["error"]["type"] == error
    provider.assert_not_awaited()


async def test_default_limit_accepts_five_minutes_of_dictation(
    monkeypatch: pytest.MonkeyPatch, api: tuple[FastAPI, MagicMock]
) -> None:
    limit = Settings.model_fields["speech_max_audio_bytes"].default
    monkeypatch.setattr(settings, "speech_max_audio_bytes", limit)
    audio = _wav(b"\x01\x00" * (16_000 * 300))
    provider = AsyncMock(return_value="transcript")
    monkeypatch.setattr(speech_api, "transcribe", provider)

    async with _api_client(api[0]) as client:
        response = await client.post(_ROUTE, content=audio, headers=_WAV_HEADERS)

    assert response.status_code == 200
    provider.assert_awaited_once_with(audio)


@pytest.mark.parametrize("route", [_ROUTE, _PREVIEW])
async def test_unauthenticated_upload_is_not_read(
    api: tuple[FastAPI, MagicMock], route: str
) -> None:
    app, _ = api
    del app.dependency_overrides[authenticate_and_get_user]

    async def unread():
        pytest.fail("read an unauthenticated upload")
        yield b""

    async with _api_client(app) as client:
        response = await client.post(route, content=unread(), headers=_WAV_HEADERS)
    assert response.status_code == 401


async def test_preview_has_a_short_clip_cap_and_separate_rate_budget(
    monkeypatch: pytest.MonkeyPatch, api: tuple[FastAPI, MagicMock]
) -> None:
    monkeypatch.setattr(settings, "speech_max_in_flight_per_worker", 2)
    provider = AsyncMock(return_value="draft")
    monkeypatch.setattr(speech_api, "transcribe", provider)
    async with _api_client(api[0]) as client:
        oversized = _wav(b"\x01\x00" * (16_000 * 12 + 1))
        response = await client.post(_PREVIEW, content=oversized, headers=_WAV_HEADERS)
        assert response.status_code == 413
        provider.assert_not_awaited()
        for _ in range(21):
            preview = await client.post(_PREVIEW, content=_wav(), headers=_WAV_HEADERS)
            assert preview.status_code == 200
            assert preview.headers["Cache-Control"] == "private, no-store"
        final = await client.post(_ROUTE, content=oversized, headers=_WAV_HEADERS)
        assert final.status_code == 200


async def test_preview_leaves_the_last_slot_for_a_final(
    monkeypatch: pytest.MonkeyPatch, api: tuple[FastAPI, MagicMock]
) -> None:
    monkeypatch.setattr(settings, "speech_max_in_flight_per_worker", 2)
    entered = asyncio.Event()
    finish = asyncio.Event()
    audio = _wav()

    async def recognize(clip: bytes) -> str:
        if clip == audio:
            entered.set()
            await finish.wait()
        return "words"

    monkeypatch.setattr(speech_api, "transcribe", recognize)
    async with _api_client(api[0]) as client:
        first = asyncio.create_task(client.post(_PREVIEW, content=audio, headers=_WAV_HEADERS))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            other = _wav(b"\x02\x00")
            busy = await client.post(_PREVIEW, content=other, headers=_WAV_HEADERS)
            assert busy.status_code == 503
            assert busy.json()["error"]["type"] == "speech_busy"
            final = await client.post(_ROUTE, content=other, headers=_WAV_HEADERS)
            assert final.json() == {"text": "words"}
        finally:
            finish.set()
            assert (await first).status_code == 200


async def test_one_slot_still_previews_when_idle(
    monkeypatch: pytest.MonkeyPatch, api: tuple[FastAPI, MagicMock]
) -> None:
    monkeypatch.setattr(settings, "speech_max_in_flight_per_worker", 1)
    monkeypatch.setattr(speech_api, "transcribe", AsyncMock(return_value="draft"))
    async with _api_client(api[0]) as client:
        response = await client.post(_PREVIEW, content=_wav(), headers=_WAV_HEADERS)
    assert response.status_code == 200
    assert response.json() == {"text": "draft"}


async def test_provider_failure_does_not_hold_the_database_connection(
    monkeypatch: pytest.MonkeyPatch, api: tuple[FastAPI, MagicMock]
) -> None:
    app, db = api
    audio = _wav()
    monkeypatch.setattr(settings, "speech_max_audio_bytes", len(audio))

    async def unavailable(clip: bytes) -> str:
        db.commit.assert_awaited_once()
        assert clip == audio
        raise SpeechUnavailableError("The provider is down.")

    monkeypatch.setattr(speech_api, "transcribe", unavailable)
    async with _api_client(app) as client:
        response = await client.post(_ROUTE, content=audio, headers=_WAV_HEADERS)

    assert response.status_code == 502
    assert response.json()["error"]["type"] == "speech_unavailable"


async def test_saturated_voice_rejects_before_reading_and_recovers(
    monkeypatch: pytest.MonkeyPatch, api: tuple[FastAPI, MagicMock]
) -> None:
    app, _ = api
    monkeypatch.setattr(settings, "speech_max_in_flight_per_worker", 1)
    entered = asyncio.Event()
    finish = asyncio.Event()
    audio = _wav()
    next_audio = _wav(b"\x02\x00")

    @app.get("/other")
    async def other():
        return "still available"

    async def transcribe(clip: bytes) -> str:
        if clip == audio:
            entered.set()
            await finish.wait()
            raise SpeechUnavailableError("The provider is down.")
        assert clip == next_audio
        return "second transcript"

    async def unread():
        pytest.fail("read an upload while at capacity")
        yield b""

    monkeypatch.setattr(speech_api, "transcribe", transcribe)
    async with _api_client(app) as client:
        first = asyncio.create_task(client.post(_ROUTE, content=audio, headers=_WAV_HEADERS))
        try:
            await asyncio.wait_for(entered.wait(), 1)
            busy = await client.post(_ROUTE, content=unread(), headers=_WAV_HEADERS)
            assert busy.status_code == 503
            assert busy.json()["error"]["type"] == "speech_busy"
            assert (await client.get("/other")).json() == "still available"
        finally:
            finish.set()
            failed = await first
        assert failed.status_code == 502
        retried = await client.post(_ROUTE, content=next_audio, headers=_WAV_HEADERS)
        assert retried.json() == {"text": "second transcript"}
        assert retried.headers["Cache-Control"] == "private, no-store"


def _client(response: httpx.Response | Exception) -> AsyncMock:
    client = AsyncMock()
    client.__aenter__.return_value = client
    if isinstance(response, Exception):
        client.post.side_effect = response
    else:
        client.post.return_value = response
    return client


def _ready(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "speech_recognize_api_key", SecretStr("test-key"))
    monkeypatch.setattr(
        settings, "speech_recognize_url", "https://openspeech.example/api/v1/speech_recognize"
    )


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 200, "msg": "SUCCESS", "data": {"result": "  "}},
        # What OpenSpeech actually sends for a clip with no speech in it.
        {"code": 200, "msg": "SUCCESS", "data": {"status_desc": "STATUS_OK"}},
        {"code": 200, "data": {"result": None}},
    ],
)
def test_no_speech_is_silence(payload: object) -> None:
    assert speech.read_transcript(payload) == ""


@pytest.mark.parametrize(
    "payload",
    [
        {"code": 401, "msg": "invalid Authorization key"},
        ["not", "an", "object"],
        {"code": 200, "data": {"result": 7}},
        {"code": 200},
    ],
)
def test_a_refusal_or_unreadable_answer_is_a_failure(payload: object) -> None:
    with pytest.raises(SpeechUnavailableError):
        speech.read_transcript(payload)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("speech_recognize_api_key", SecretStr("")),
        ("speech_recognize_url", ""),
    ],
)
async def test_missing_configuration_does_not_call_out(
    monkeypatch: pytest.MonkeyPatch, field: str, value: str | SecretStr
) -> None:
    _ready(monkeypatch)
    monkeypatch.setattr(settings, field, value)
    monkeypatch.setattr(
        speech.httpx, "AsyncClient", lambda **_: pytest.fail("called without configuration")
    )
    with pytest.raises(SpeechNotConfiguredError):
        await speech.transcribe(b"wav")


def test_a_plain_http_address_is_refused_at_startup() -> None:
    with pytest.raises(ValidationError):
        Settings(speech_recognize_url="http://openspeech.example/api/v1/speech_recognize")


async def test_transcribe_uses_the_address_and_key_from_dotenv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    for name in ("speech_recognize_api_key", "speech_recognize_url"):
        monkeypatch.delenv(name, raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text(
        "speech_recognize_api_key=key-from-dotenv\n"
        "speech_recognize_url=https://openspeech.example/custom/transcribe\n",
        encoding="utf-8",
    )
    configuration = Settings(_env_file=(".env", env_file))
    monkeypatch.setattr(speech, "settings", configuration)
    assert "key-from-dotenv" not in repr(configuration.speech_recognize_api_key)
    client = _client(
        httpx.Response(
            200,
            json={"code": 200, "msg": "SUCCESS", "data": {"result": "整理这份纪要"}},
        )
    )
    monkeypatch.setattr(speech.httpx, "AsyncClient", lambda **_: client)

    assert await speech.transcribe(b"wav-bytes") == "整理这份纪要"

    url = client.post.call_args.args[0]
    headers = client.post.call_args.kwargs["headers"]
    body = client.post.call_args.kwargs["json"]
    assert url == "https://openspeech.example/custom/transcribe"
    assert headers["Authorization"] == "key-from-dotenv"
    assert client.post.call_args.kwargs["follow_redirects"] is False
    assert body["resource"]["type"] == 2
    assert body["resource"]["data"]


async def test_a_down_service_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _ready(monkeypatch)
    monkeypatch.setattr(
        speech.httpx,
        "AsyncClient",
        lambda **_: _client(httpx.ConnectError("down")),
    )
    with pytest.raises(SpeechUnavailableError):
        await speech.transcribe(b"wav")


async def test_a_stalled_service_hits_the_total_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    _ready(monkeypatch)
    monkeypatch.setattr(settings, "speech_recognize_timeout_seconds", 0.01)
    client = _client(httpx.Response(200))

    async def stalled(*_args: object, **_kwargs: object) -> httpx.Response:
        return await asyncio.Future()

    client.post.side_effect = stalled
    monkeypatch.setattr(speech.httpx, "AsyncClient", lambda **_: client)

    with pytest.raises(SpeechUnavailableError) as failure:
        await speech.transcribe(b"wav")
    assert isinstance(failure.value.__cause__, TimeoutError)
    client.__aexit__.assert_awaited_once()


async def test_an_error_status_is_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    _ready(monkeypatch)
    monkeypatch.setattr(
        speech.httpx,
        "AsyncClient",
        lambda **_: _client(httpx.Response(502, json={"msg": "no"})),
    )
    with pytest.raises(SpeechUnavailableError):
        await speech.transcribe(b"wav")
