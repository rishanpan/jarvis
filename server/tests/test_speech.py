"""TTS: cache, silence detection, and the local Kokoro/Piper path (v8 P0-2)."""

from __future__ import annotations

import array

import httpx
import pytest

from jarvis_v6.errors import ToolError
from jarvis_v6.tts import SAMPLE_RATE, SpeechCache, SpeechEngine, is_silent, pcm_duration_s


def _pcm(seconds: float, rate: int = SAMPLE_RATE, amplitude: int = 8000) -> bytes:
    return array.array("h", [amplitude if i % 2 else -amplitude for i in range(int(rate * seconds))]).tobytes()


def _local_service(rate: int = SAMPLE_RATE, status: int = 200, body: bytes | None = None):
    """A stand-in for local_tts.py, with the same headers."""
    payload = _pcm(0.5) if body is None else body

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/health":
            return httpx.Response(200, json={"voice": "am_onyx", "sample_rate": rate})
        assert request.url.path == "/speak"
        return httpx.Response(
            status,
            content=payload,
            headers={"content-type": "audio/pcm", "x-sample-rate": str(rate), "x-audio-format": "pcm_s16le"},
        )

    return httpx.MockTransport(handler)


@pytest.fixture()
def engine(settings, upstream):
    return SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))


@pytest.mark.asyncio
async def test_mock_speech_is_audible_and_deterministic(engine) -> None:
    clip = await engine.synthesise("good morning Rishan")
    assert clip.audio and not is_silent(clip.audio)
    assert clip.content_type == "audio/pcm"
    assert pcm_duration_s(clip.audio) > 0.2
    again = await engine.synthesise("good morning Rishan")
    assert again.cached, "the second call must come from the cache"
    assert again.audio == clip.audio


@pytest.mark.asyncio
async def test_empty_text_is_refused(engine) -> None:
    with pytest.raises(ToolError) as caught:
        await engine.synthesise("   ")
    assert caught.value.code == "invalid_arguments"


@pytest.mark.asyncio
async def test_local_backend_speaks_without_a_key(settings, upstream) -> None:
    object.__setattr__(settings, "tts_backend", "local")
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))
    engine._transport = _local_service()
    clip = await engine.synthesise("hello there")
    assert clip.backend == "local-kokoro"
    assert clip.content_type == "audio/pcm"
    assert clip.usd == 0.0, "local speech must never be billed"
    assert not is_silent(clip.audio)
    again = await engine.synthesise("hello there")
    assert again.cached and again.audio == clip.audio


@pytest.mark.asyncio
async def test_local_backend_resamples_a_22khz_engine_to_24khz(settings, upstream) -> None:
    """Piper's British voices are 22.05 kHz; the wire contract says 24 kHz.

    Playing 22.05 kHz audio into a 24 kHz stream shortens a reply by 9 % and
    lifts the pitch, which is heard as a bad voice rather than a sample-rate
    bug. The engine's own rate is declared in a header and we honour it.
    """
    object.__setattr__(settings, "tts_backend", "local")
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))
    engine._transport = _local_service(rate=22_050, body=_pcm(1.0, rate=22_050))
    clip = await engine.synthesise("one second at twenty two k")
    assert abs(pcm_duration_s(clip.audio) - 1.0) < 0.05


@pytest.mark.asyncio
async def test_local_backend_down_is_a_typed_error(settings, upstream) -> None:
    object.__setattr__(settings, "tts_backend", "local")
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no service")

    engine._transport = httpx.MockTransport(boom)
    with pytest.raises(ToolError) as caught:
        await engine.synthesise("hello")
    assert caught.value.code == "upstream_unavailable"
    assert "jarvis-models" in caught.value.message


@pytest.mark.asyncio
async def test_local_backend_refuses_silence(settings, upstream) -> None:
    object.__setattr__(settings, "tts_backend", "local")
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))
    engine._transport = _local_service(body=b"")
    with pytest.raises(ToolError) as caught:
        await engine.synthesise("hello")
    assert caught.value.code == "upstream_unavailable"
    assert "silence" in caught.value.message


def test_is_silent() -> None:
    assert is_silent(b"")
    assert is_silent(b"\x00\x00" * 100)
    assert not is_silent(b"\x10\x00" * 100, threshold=8)


def test_cache_sweeps_to_its_limit(tmp_path) -> None:
    cache = SpeechCache(tmp_path / "cache", limit_bytes=1000)
    for index in range(20):
        cache.put(f"k{index}", b"x" * 100)
    assert cache.stats()["bytes"] <= 1000
    assert cache.stats()["clips"] <= 10


# ------------------------------------------------- cloud Kokoro (P0-2 DECISION)
class FakeResponse:
    def __init__(self, status=200, content=b"", headers=None, payload=None):
        self.status_code = status
        self.content = content
        self.headers = headers or {"content-type": "audio/pcm"}
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


def cloud_engine(settings, upstream, response):
    """A SpeechEngine whose OpenRouter call returns `response` (or raises it)."""
    object.__setattr__(settings, "tts_backend", "cloud")
    object.__setattr__(settings, "mock_upstream", False)  # this is the real cloud path
    object.__setattr__(settings, "secrets", {"OPENROUTER_API_KEY": "sk-test-not-a-real-key"})
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))

    async def fake_request(*args, **kwargs):
        if isinstance(response, Exception):
            raise response
        return response

    upstream.request = fake_request  # type: ignore[assignment]
    return engine


@pytest.mark.asyncio
async def test_cloud_pcm_is_used_and_billed_per_character(settings, upstream) -> None:
    engine = cloud_engine(settings, upstream, FakeResponse(content=_pcm(0.4)))
    clip = await engine.synthesise("Good evening, Rishan.")
    assert clip.backend == settings.tts_model
    assert clip.content_type == "audio/pcm"
    assert clip.characters == len("Good evening, Rishan.")
    assert clip.usd > 0, "cloud speech is the one path that costs money and must say so"
    assert clip.words == []


@pytest.mark.asyncio
async def test_cloud_json_audio_and_word_timings_are_understood(settings, upstream) -> None:
    """A future voice that returns timestamps needs no code change.

    Kokoro's OpenRouter endpoints return none (`supported_parameters: []`), but
    the shape is documented: {audio: base64, media_type, words: [{text,start,end}]}
    with seconds. The orchestrator prefers these over the estimate when present.
    """
    import base64

    payload = {
        "audio": base64.b64encode(_pcm(0.6)).decode(),
        "media_type": "audio/pcm",
        "words": [
            {"text": "Good", "start": 0.0, "end": 0.21},
            {"text": "evening,", "start": 0.24, "end": 0.71},
        ],
    }
    engine = cloud_engine(
        settings, upstream, FakeResponse(headers={"content-type": "application/json"}, payload=payload)
    )
    clip = await engine.synthesise("Good evening,")
    assert clip.words == [
        {"t": "Good", "s": 0, "e": 210},
        {"t": "evening,", "s": 240, "e": 710},
    ]
    assert clip.content_type == "audio/pcm"


@pytest.mark.asyncio
async def test_cloud_compressed_audio_is_refused_not_labelled_pcm(settings, upstream) -> None:
    """The 7.2.0 bug: MP3 bytes answered as `audio/pcm` played as noise."""
    engine = cloud_engine(settings, upstream, FakeResponse(content=b"ID3....", headers={"content-type": "audio/mpeg"}))
    with pytest.raises(ToolError) as caught:
        await engine.synthesise("hello")
    assert caught.value.code == "upstream_unavailable"
    assert "not PCM" in caught.value.message


@pytest.mark.asyncio
async def test_a_cloud_failure_falls_back_to_the_local_voice(settings, upstream) -> None:
    engine = cloud_engine(settings, upstream, FakeResponse(status=500, headers={"content-type": "text/plain"}))
    calls = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == "/health":
            return httpx.Response(200, json={"voice": "am_onyx", "sample_rate": 24000})
        return httpx.Response(200, content=_pcm(0.3), headers={"content-type": "audio/pcm", "x-sample-rate": "24000"})

    engine._transport = httpx.MockTransport(handler)
    clip = await engine.synthesise("fallback please")
    assert clip.backend.startswith("local-kokoro-fallback")
    assert clip.usd == 0.0
    assert not is_silent(clip.audio)
    assert "/speak" in calls


@pytest.mark.asyncio
async def test_without_a_key_the_local_voice_still_speaks(settings, upstream) -> None:
    object.__setattr__(settings, "tts_backend", "cloud")
    object.__setattr__(settings, "mock_upstream", False)
    object.__setattr__(settings, "secrets", {})
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))
    engine._transport = _local_service(rate=24_000)
    clip = await engine.synthesise("no key today")
    assert clip.backend == "local-kokoro-nokey"


@pytest.mark.asyncio
async def test_word_timings_are_asked_for_by_default(settings, upstream) -> None:
    """The live 5b probe got HTTP 200 *with* timestamps from Kokoro on 8 Dec,
    even though the model's metadata says `supported_parameters: []`."""
    seen = {}

    async def fake_request(*args, **kwargs):
        seen.update(kwargs.get("json_body") or {})
        return FakeResponse(content=_pcm(0.2))

    object.__setattr__(settings, "tts_backend", "cloud")
    object.__setattr__(settings, "mock_upstream", False)
    object.__setattr__(settings, "secrets", {"OPENROUTER_API_KEY": "sk-test-not-a-real-key"})
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))
    upstream.request = fake_request  # type: ignore[assignment]
    await engine.synthesise("plain")
    assert seen["timestamp_granularities"] == ["word"]

    object.__setattr__(settings, "tts_timestamps", False)
    seen.clear()
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))
    upstream.request = fake_request  # type: ignore[assignment]
    await engine.synthesise("untimed")
    assert "timestamp_granularities" not in seen, "the setting must be able to turn it off"


@pytest.mark.asyncio
async def test_a_refusal_of_timestamps_costs_one_request_not_every_phrase(settings, upstream) -> None:
    """Asking a provider that cannot do timings must be paid for once.

    Every phrase is a separate request, so a 404 per phrase would add a round
    trip to every sentence of every reply for a feature the provider lacks.
    """
    bodies: list[dict] = []

    async def fake_request(*args, **kwargs):
        body = dict(kwargs.get("json_body") or {})
        bodies.append(body)
        if "timestamp_granularities" in body:
            return FakeResponse(status=404, content=b"", headers={"content-type": "application/json"})
        return FakeResponse(content=_pcm(0.2))

    object.__setattr__(settings, "tts_backend", "cloud")
    object.__setattr__(settings, "mock_upstream", False)
    object.__setattr__(settings, "secrets", {"OPENROUTER_API_KEY": "sk-test-not-a-real-key"})
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))
    upstream.request = fake_request  # type: ignore[assignment]

    first = await engine.synthesise("one")
    assert first.audio and not is_silent(first.audio), "a refused timing must not lose the audio"
    second = await engine.synthesise("two")
    assert second.audio
    asks = [body for body in bodies if "timestamp_granularities" in body]
    assert len(asks) == 1, bodies
    assert len(bodies) == 3, bodies


@pytest.mark.asyncio
async def test_a_provider_that_ignores_timings_is_asked_once(settings, upstream) -> None:
    """A 200 with no words is an answer too: stop asking, use the estimate."""
    bodies: list[dict] = []

    async def fake_request(*args, **kwargs):
        bodies.append(dict(kwargs.get("json_body") or {}))
        return FakeResponse(content=_pcm(0.2))

    object.__setattr__(settings, "tts_backend", "cloud")
    object.__setattr__(settings, "mock_upstream", False)
    object.__setattr__(settings, "secrets", {"OPENROUTER_API_KEY": "sk-test-not-a-real-key"})
    engine = SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir))
    upstream.request = fake_request  # type: ignore[assignment]
    await engine.synthesise("one")
    await engine.synthesise("two")
    assert sum(1 for body in bodies if "timestamp_granularities" in body) == 1, bodies


def test_the_default_speed_is_the_one_rishan_picked(settings) -> None:
    """9 Dec: he listened to v2-105 and v2-11 and chose 1.05 by ear.

    The videos measure 171 wpm and 1.10 matches them closest (172), so the
    default is deliberately *not* the numbers' pick: he is the one listening.
    """
    assert settings.tts_speed == 1.05
    assert settings.tts_pace_variation == 0.03
