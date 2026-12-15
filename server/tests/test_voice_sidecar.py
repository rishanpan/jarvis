"""The loopback voice service the desktop app talks to (v8 on-device voice).

No models here: a stub engine proves the routes, the refusals and the formats,
which are the parts that have to be right before the desktop client is wired to it.
"""

from __future__ import annotations

import http.client
import io
import json
import struct
import threading
import wave
from http.server import ThreadingHTTPServer

import pytest

from jarvis_v6.local_stt import LocalTranscript
from jarvis_v6.voice_sidecar import Handler, SidecarError, VoiceSidecar, _wav_seconds


def wav_bytes(seconds: float = 0.2, rate: int = 16_000, channels: int = 1) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(channels)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(b"".join(struct.pack("<h", 900 * (1 if i % 2 else -1)) for i in range(int(rate * seconds))))
    return buffer.getvalue()


class StubWhisper:
    model_name = "tiny.en"
    loaded = True

    def availability(self):
        return True, "ok"

    def transcribe_wav(self, audio: bytes) -> LocalTranscript:
        return LocalTranscript("Okay, Jarvis, are you up?", "en", 2.0, 120, "tiny.en")


class StubSynth:
    engine = "kokoro"
    voice = "bm_george"

    def synth(self, text: str, voice=None):
        return b"\x00\x01" * 1200, {"clipped_out": 0}


@pytest.fixture()
def server():
    Handler.sidecar = VoiceSidecar(whisper=StubWhisper(), synth=StubSynth())

    class Server(ThreadingHTTPServer):
        request_queue_size = 8
        daemon_threads = True

    httpd = Server(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    yield httpd.server_address[1]
    httpd.shutdown()
    httpd.server_close()
    Handler.sidecar = None


def call(port: int, method: str, path: str, body: bytes | None = None, headers: dict | None = None):
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    connection.request(method, path, body=body, headers=headers or {})
    response = connection.getresponse()
    payload = response.read()
    connection.close()
    return response.status, dict(response.getheaders()), payload


def test_health_says_what_is_loaded(server) -> None:
    status, headers, body = call(server, "GET", "/health")
    assert status == 200
    payload = json.loads(body)
    assert payload["status"] == "ok"
    assert payload["stt"]["model"] == "tiny.en"
    assert payload["tts"]["voice"] == "bm_george"
    assert payload["formats"]["output"].endswith("24000")
    assert headers["Access-Control-Allow-Origin"] == "*", "the WebView origin has to be allowed"


def test_stt_returns_a_transcript(server) -> None:
    status, headers, body = call(server, "POST", "/stt", wav_bytes(), {"content-type": "audio/wav"})
    assert status == 200
    payload = json.loads(body)
    assert payload["transcript"].startswith("Okay, Jarvis")
    assert payload["backend"].startswith("local-whisper")


def test_stt_refuses_a_clip_that_is_not_a_wav(server) -> None:
    status, _, body = call(server, "POST", "/stt", b"not a wav", {"content-type": "audio/wav"})
    assert status == 422
    assert json.loads(body)["code"] == "invalid_arguments"


def test_stt_refuses_a_clip_that_is_too_long(server) -> None:
    status, _, body = call(server, "POST", "/stt", wav_bytes(seconds=16.0), {"content-type": "audio/wav"})
    assert status == 413


def test_tts_returns_24k_pcm_with_the_rate_declared(server) -> None:
    status, headers, body = call(
        server, "POST", "/tts", json.dumps({"text": "Good evening."}).encode(), {"content-type": "application/json"}
    )
    assert status == 200
    assert headers["content-type"] == "audio/pcm"
    assert headers["x-sample-rate"] == "24000"
    assert headers["x-audio-format"] == "pcm_s16le"
    assert headers["x-voice"] == "bm_george"
    assert len(body) > 100


def test_tts_can_hand_back_a_wav_for_a_client_that_asks(server) -> None:
    status, headers, body = call(
        server,
        "POST",
        "/tts",
        json.dumps({"text": "Good evening."}).encode(),
        {"content-type": "application/json", "accept": "audio/wav"},
    )
    assert status == 200
    assert headers["content-type"] == "audio/wav"
    assert body[:4] == b"RIFF"
    with wave.open(io.BytesIO(body), "rb") as handle:
        assert handle.getframerate() == 24_000 and handle.getnchannels() == 1


def test_tts_refuses_empty_text(server) -> None:
    status, _, body = call(server, "POST", "/tts", json.dumps({"text": "   "}).encode())
    assert status == 422
    assert json.loads(body)["code"] == "invalid_arguments"


def test_tts_refuses_a_body_that_is_not_json(server) -> None:
    status, _, body = call(server, "POST", "/tts", b"{oops")
    assert status == 400


def test_unknown_route_is_404(server) -> None:
    assert call(server, "POST", "/nope", b"{}")[0] == 404
    assert call(server, "GET", "/nope")[0] == 404


def test_without_engines_it_reports_degraded_and_refuses_work() -> None:
    sidecar = VoiceSidecar(whisper=None, synth=None)
    health = sidecar.health()
    assert health["status"] == "degraded"
    assert health["tts"]["reason"] and health["stt"]["reason"], (
        "the client shows these verbatim; an empty one is a blank message"
    )
    with pytest.raises(SidecarError) as caught:
        sidecar.transcribe(wav_bytes())
    assert caught.value.status == 503
    with pytest.raises(SidecarError):
        sidecar.speak("hello")


def test_wav_seconds_reads_and_refuses() -> None:
    assert abs(_wav_seconds(wav_bytes(0.5)) - 0.5) < 0.01
    with pytest.raises(ValueError):
        _wav_seconds(b"nope")
    with pytest.raises(ValueError):
        _wav_seconds(wav_bytes(0.1, channels=2))


def test_cors_preflight_is_answered_with_the_headers_a_fetch_needs(server) -> None:
    """The client fetches cross-origin (tauri://localhost or a loopback http origin).

    the stub omitted Access-Control-Allow-Origin once and every state
    collapsed to "not running" — a misleading error for a working engine. This
    pins the wildcard and the preflight so tightening it cannot be silent.
    """
    status, headers, _body = call(
        server,
        "OPTIONS",
        "/tts",
        headers={
            "origin": "tauri://localhost",
            "access-control-request-method": "POST",
            "access-control-request-headers": "content-type, accept",
        },
    )
    assert status in {200, 204}
    assert headers["Access-Control-Allow-Origin"] == "*"
    assert "POST" in headers["Access-Control-Allow-Methods"]
    allowed = headers["Access-Control-Allow-Headers"].lower()
    assert "content-type" in allowed and "accept" in allowed


def test_the_health_keys_the_client_parses_are_stable(server) -> None:
    """ui/src/tts.js reads status and tts.ready, and shows `reason` verbatim.

    A key rename here is a broken client with a plausible-looking message, so
    the shape is a contract, not an implementation detail.
    """
    status, _headers, body = call(server, "GET", "/health")
    assert status == 200
    payload = json.loads(body)
    assert set(payload) >= {"status", "stt", "tts", "formats"}
    assert payload["status"] in {"ok", "degraded"}
    assert {"engine", "voice", "sample_rate", "ready", "reason"} <= set(payload["tts"])
    assert isinstance(payload["tts"]["reason"], str) and payload["tts"]["reason"]
    assert {"engine", "model", "ready", "reason", "loaded"} <= set(payload["stt"])
    assert isinstance(payload["tts"]["ready"], bool)
    assert payload["formats"]["output"].endswith("24000")


def test_an_engine_that_failed_to_load_still_has_a_reason(server) -> None:
    """Models not downloaded is the normal failure on a fresh install.

    `build()` swallows the SystemExit from the engine loader and leaves
    `engine` empty; the client then says "the on-device voice is <reason>", so a
    missing reason is a blank sentence in the Doctor.
    """
    class BrokenSynth:
        engine = ""
        voice = "bm_george"

        def synth(self, text, voice=None):  # pragma: no cover - must not be reached
            raise AssertionError("a broken engine must not be called")

    sidecar = VoiceSidecar(whisper=StubWhisper(), synth=BrokenSynth())
    health = sidecar.health()
    assert health["tts"]["ready"] is False
    assert "not installed" in health["tts"]["reason"]
    with pytest.raises(SidecarError) as caught:
        sidecar.speak("hello")
    assert caught.value.status == 503
