"""Loopback voice service for the desktop app.

The client has no engine and should not need one compiled into it: it records a
clip and asks a local process to hear it, exactly as it asks the server today.
This module is that process on the MSI (and on any dev box), and the same routes
work against the deployed service, so the client has one contract whether the
engine is on his laptop or on the VPS.

Routes, loopback only (127.0.0.1), no auth — the same trust model as the flight
bridge the shell already talks to:

  GET  /health                     engine state, models, sample rates, ready-or-not
  POST /stt   body: WAV, mono PCM16, <= 15 s / 2 MiB
              -> {"transcript", "duration_s", "ms", "backend"}
  POST /tts   json {"text": "...", "voice": "bm_george"?}
              -> audio/pcm (PCM16 mono 24 kHz) with x-sample-rate + x-audio-format,
                 or a WAV body when Accept: audio/wav

Why HTTP rather than a pipe: the desktop shell already has a loopback bridge for flights,
`fetch` from the WebView is one call, and the same code runs as a systemd unit on
the server (`jarvis-models`) without a second implementation. A pipe would need
a second protocol, a second error model and a second set of tests.

Formats are fixed on purpose so the resampling lives in one place:
  in   anything mono PCM16 WAV up to 15 s; 16 kHz is what the mic sends
  out  PCM16 mono 24 kHz, always, with the rate declared on every response

Run:
  python -m jarvis_v6.voice_sidecar --port 8790 \
      --whisper-dir /opt/jarvis/models/whisper --whisper-model tiny.en \
      --tts-engine kokoro --voice bm_george --model-dir /opt/jarvis/models
"""

from __future__ import annotations

import argparse
import io
import json
import logging
import os
import sys
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

from .local_stt import LocalWhisper
from .local_tts import SAMPLE_RATE, Synth

LOG = logging.getLogger("jarvis.voice_sidecar")

MAX_AUDIO_BYTES = 2 * 1024 * 1024
MAX_TEXT_BYTES = 16_384
MAX_CLIP_SECONDS = 15.0

CORS = {
    # The WebView's origin is the app's own (tauri://localhost or file://), so a
    # loopback service has to allow it. This is a 127.0.0.1-only listener with no
    # secrets in it; anything on the machine could call it anyway.
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "content-type, accept",
}


class VoiceSidecar:
    """Engines + the small amount of policy the routes need. Testable without HTTP."""

    def __init__(
        self,
        whisper: Optional[LocalWhisper] = None,
        synth: Optional[Synth] = None,
    ) -> None:
        self.whisper = whisper
        self.synth = synth
        self._lock = threading.Lock()

    # -- state -----------------------------------------------------------
    def health(self) -> dict[str, Any]:
        stt: dict[str, Any] = {"engine": "none", "ready": False, "reason": "not configured"}
        if self.whisper is not None:
            ready, reason = self.whisper.availability()
            stt = {
                "engine": "faster-whisper",
                "model": self.whisper.model_name,
                "ready": ready,
                "reason": reason,
                "loaded": self.whisper.loaded,
            }
        tts: dict[str, Any] = {"engine": "none", "ready": False, "reason": "not configured"}
        if self.synth is not None:
            ready_tts = bool(self.synth.engine)
            tts = {
                "engine": self.synth.engine or "none",
                "voice": self.synth.voice,
                "sample_rate": SAMPLE_RATE,
                "ready": ready_tts,
                # The client prints this verbatim ("the on-device voice is …"),
                # so it must always be a sentence, never undefined. An engine
                # that failed to load leaves `engine` empty, and that is the
                # common case on a machine whose models were not downloaded.
                "reason": "ready" if ready_tts else "not installed in this build (no TTS model)",
            }
        ready = bool(stt.get("ready")) or bool(tts.get("ready"))
        return {
            "status": "ok" if ready else "degraded",
            "stt": stt,
            "tts": tts,
            "formats": {
                "input": "audio/wav; mono; pcm_s16le; <= 15 s",
                "output": "audio/pcm; mono; pcm_s16le; 24000",
            },
        }

    # -- speech in -------------------------------------------------------
    def transcribe(self, audio: bytes) -> dict[str, Any]:
        if self.whisper is None:
            raise SidecarError(503, "not_configured", "no local STT engine in this build")
        ready, reason = self.whisper.availability()
        if not ready:
            raise SidecarError(503, "not_configured", f"local STT unavailable ({reason})")
        if len(audio) > MAX_AUDIO_BYTES:
            raise SidecarError(413, "invalid_arguments", "the clip is larger than 2 MiB")
        try:
            seconds = _wav_seconds(audio)
        except ValueError as exc:
            raise SidecarError(422, "invalid_arguments", str(exc)) from exc
        if seconds > MAX_CLIP_SECONDS:
            raise SidecarError(413, "invalid_arguments", f"the clip is longer than {MAX_CLIP_SECONDS:.0f} s")
        result = self.whisper.transcribe_wav(audio)
        return {
            "transcript": result.text,
            "duration_s": round(result.duration_s, 2),
            "ms": result.ms,
            "backend": f"local-whisper:{result.model}",
        }

    # -- speech out ------------------------------------------------------
    def speak(self, text: str, voice: Optional[str] = None) -> tuple[bytes, dict[str, str]]:
        if self.synth is None or not self.synth.engine:
            raise SidecarError(503, "not_configured", "no local TTS engine in this build")
        text = (text or "").strip()
        if not text:
            raise SidecarError(422, "invalid_arguments", "there is nothing to say")
        with self._lock:  # one ONNX session, one request at a time
            pcm, stats = self.synth.synth(text, voice)
        headers = {
            "x-sample-rate": str(SAMPLE_RATE),
            "x-audio-format": "pcm_s16le",
            "x-engine": self.synth.engine,
            "x-voice": voice or self.synth.voice,
            "x-clipped": str(stats.get("clipped_out", 0)),
        }
        return pcm, headers


class SidecarError(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def _wav_seconds(audio: bytes) -> float:
    """Validate the clip and return its length. Raises ValueError with a reason."""
    try:
        with wave.open(io.BytesIO(audio), "rb") as handle:
            if handle.getnchannels() != 1 or handle.getsampwidth() != 2:
                raise ValueError("audio must be mono PCM16")
            return handle.getnframes() / float(handle.getframerate() or 1)
    except (wave.Error, EOFError) as exc:
        # A truncated body raises EOFError from the stdlib reader, not wave.Error.
        raise ValueError(f"not a PCM16 WAV: {exc}") from exc


def _to_wav(pcm: bytes, rate: int) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(rate)
        handle.writeframes(pcm)
    return buffer.getvalue()


class Handler(BaseHTTPRequestHandler):
    sidecar: Optional[VoiceSidecar] = None
    server_version = "jarvis-voice/0.1"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - stdlib signature
        LOG.debug("%s - %s", self.address_string(), fmt % args)

    # -- helpers ---------------------------------------------------------
    def _send(self, status: int, body: bytes, content_type: str, extra: Optional[dict[str, str]] = None) -> None:
        self.send_response(status)
        self.send_header("content-type", content_type)
        self.send_header("content-length", str(len(body)))
        for key, value in {**CORS, **(extra or {})}.items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, status: int, payload: dict[str, Any]) -> None:
        self._send(status, json.dumps(payload).encode(), "application/json")

    def _error(self, error: SidecarError) -> None:
        self._json(error.status, {"code": error.code, "message": error.message})

    def do_OPTIONS(self) -> None:  # noqa: N802 - stdlib signature
        self._send(204, b"", "text/plain")

    # -- routes ----------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 - stdlib signature
        if self.path.split("?")[0] != "/health" or self.sidecar is None:
            self.send_error(404)
            return
        self._json(200, self.sidecar.health())

    def do_POST(self) -> None:  # noqa: N802 - stdlib signature
        if self.sidecar is None:
            self.send_error(503)
            return
        length = int(self.headers.get("content-length") or 0)
        route = self.path.split("?")[0]
        try:
            if route == "/stt":
                if length <= 0 or length > MAX_AUDIO_BYTES:
                    raise SidecarError(413, "invalid_arguments", "the clip is empty or larger than 2 MiB")
                self._json(200, self.sidecar.transcribe(self.rfile.read(length)))
                return
            if route == "/tts":
                if length <= 0 or length > MAX_TEXT_BYTES:
                    raise SidecarError(413, "invalid_arguments", "the request body is empty or too large")
                try:
                    payload = json.loads(self.rfile.read(length))
                except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                    raise SidecarError(400, "invalid_arguments", "the body must be JSON") from exc
                if not isinstance(payload, dict):
                    raise SidecarError(400, "invalid_arguments", "the body must be a JSON object")
                voice = payload.get("voice")
                pcm, headers = self.sidecar.speak(str(payload.get("text") or ""), voice if isinstance(voice, str) else None)
                accept = (self.headers.get("accept") or "").lower()
                if "audio/wav" in accept:
                    self._send(200, _to_wav(pcm, SAMPLE_RATE), "audio/wav", headers)
                else:
                    self._send(200, pcm, "audio/pcm", headers)
                return
            self.send_error(404)
        except SidecarError as error:
            self._error(error)
        except Exception as exc:  # noqa: BLE001 - never kill the listener on one request
            LOG.warning("voice request failed: %s", exc)
            self._json(500, {"code": "internal", "message": "the voice engine failed on that request"})


def build(whisper_dir: str, whisper_model: str, model_dir: str, engine: str, voice: str) -> VoiceSidecar:
    whisper = LocalWhisper(Path(whisper_dir), whisper_model, threads=int(os.environ.get("JARVIS_WHISPER_THREADS", "2")))
    os.environ.setdefault("JARVIS_MODEL_DIR", model_dir)
    os.environ.setdefault("JARVIS_TTS_ENGINE", engine)
    os.environ.setdefault("JARVIS_TTS_VOICE", voice)
    synth = Synth()
    try:
        synth.load()
    except SystemExit as exc:
        LOG.error("TTS unavailable in this build (%s); /stt still works", exc)
        synth.engine = ""
    return VoiceSidecar(whisper=whisper, synth=synth)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")  # never 0.0.0.0: loopback only
    parser.add_argument("--port", type=int, default=int(os.environ.get("JARVIS_VOICE_PORT", "8790")))
    parser.add_argument("--whisper-dir", default=os.environ.get("JARVIS_WHISPER_DIR", "/opt/jarvis/models/whisper"))
    parser.add_argument("--whisper-model", default=os.environ.get("JARVIS_WHISPER_MODEL", "tiny.en"))
    parser.add_argument("--model-dir", default=os.environ.get("JARVIS_MODEL_DIR", "/opt/jarvis/models"))
    parser.add_argument("--tts-engine", default=os.environ.get("JARVIS_TTS_ENGINE", "auto"))
    parser.add_argument("--voice", default=os.environ.get("JARVIS_TTS_VOICE", "bm_george"))
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    sidecar = build(args.whisper_dir, args.whisper_model, args.model_dir, args.tts_engine, args.voice)
    Handler.sidecar = sidecar

    class Server(ThreadingHTTPServer):
        request_queue_size = 32
        daemon_threads = True

    server = Server((args.host, args.port), Handler)
    LOG.info("voice sidecar on %s:%d — %s", args.host, args.port, json.dumps(sidecar.health()))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
