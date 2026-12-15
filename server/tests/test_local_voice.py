"""Local ears and mouth: the parts that must be honest when the model is absent.

No test here loads a Whisper model or speaks: a CI box has neither, and the
point of these tests is the *decision* code — which engine is used, what a
client is told when the engine is missing, and that a malformed clip is refused
rather than retried at a paid provider.
"""

from __future__ import annotations

import io
import struct
import wave

import pytest

from jarvis_v6.errors import ToolError
from jarvis_v6.local_stt import EngineMissing, LocalWhisper, LocalTranscript, decode_wav
from jarvis_v6.stt import TranscriptionEngine


def wav_bytes(seconds: float = 0.2, rate: int = 16_000, channels: int = 1) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        frames = b"".join(struct.pack("<h", 1200 * (1 if i % 2 else -1)) for i in range(int(rate * seconds)))
        handle.writeframes(frames)
    return buffer.getvalue()


def test_a_missing_model_is_reported_not_raised(tmp_path) -> None:
    whisper = LocalWhisper(tmp_path / "nowhere", "base.en")
    ready, reason = whisper.availability()
    assert ready is False
    assert "no model" in reason
    health = whisper.health()
    assert health["available"] is False and health["loaded"] is False


def test_transcribing_without_a_model_raises_engine_missing(tmp_path) -> None:
    whisper = LocalWhisper(tmp_path / "nowhere", "base.en")
    with pytest.raises(EngineMissing):
        whisper.transcribe_wav(wav_bytes())


def test_decode_wav_reads_pcm16_mono() -> None:
    data, duration = decode_wav(wav_bytes(seconds=0.5))
    assert data.size == 8_000
    assert abs(duration - 0.5) < 0.01


@pytest.mark.parametrize(
    "payload,match",
    [
        (b"RIFF????", "not a PCM16 WAV"),
        (wav_bytes(0.1, channels=2), "mono PCM16"),
    ],
)
def test_decode_wav_refuses_what_it_cannot_read(payload, match) -> None:
    with pytest.raises(ValueError, match=match):
        decode_wav(payload)


class FakeLocal:
    """Stands in for a loaded model; records that it was used."""

    def __init__(self, text: str = "Okay, Jarvis, open the news.") -> None:
        self.text = text
        self.calls = 0

    def availability(self) -> tuple[bool, str]:
        return True, "ok"

    def transcribe_wav(self, audio: bytes) -> LocalTranscript:
        decode_wav(audio)  # same refusal a real model would make
        self.calls += 1
        return LocalTranscript(text=self.text, language="en", duration_s=0.2, ms=12, model="fake")

    def health(self) -> dict:
        return {"engine": "fake", "available": True}


@pytest.mark.asyncio
async def test_auto_prefers_the_local_engine(settings, upstream) -> None:
    engine = TranscriptionEngine(upstream, FakeLocal())
    transcript = await engine.transcribe(wav_bytes())
    assert transcript.backend == "local-whisper:fake"
    assert transcript.text.startswith("Okay, Jarvis")


@pytest.mark.asyncio
async def test_auto_falls_back_to_the_cloud_when_no_model(settings, upstream) -> None:
    engine = TranscriptionEngine(upstream, LocalWhisper(settings.whisper_dir, "absent.en"))
    transcript = await engine.transcribe(wav_bytes())
    # The mock upstream is the cloud path in tests; the point is which branch ran.
    assert transcript.backend == "mock"


@pytest.mark.asyncio
async def test_stt_backend_local_refuses_instead_of_paying(settings, upstream) -> None:
    object.__setattr__(settings, "stt_backend", "local")
    engine = TranscriptionEngine(upstream, LocalWhisper(settings.whisper_dir, "absent.en"))
    with pytest.raises(ToolError) as caught:
        await engine.transcribe(wav_bytes())
    assert caught.value.code == "not_configured"
    assert "Local transcription" in caught.value.message


@pytest.mark.asyncio
async def test_a_malformed_clip_is_not_sent_upstream(settings, upstream) -> None:
    engine = TranscriptionEngine(upstream, FakeLocal())
    with pytest.raises(ToolError) as caught:
        await engine.transcribe(b"not a wav at all")
    assert caught.value.code == "invalid_arguments"
