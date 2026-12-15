"""Local speech synthesis on loopback: Piper (default) or Kokoro.

Why two engines (v8 P0-2). Rishan's bar is "does it sound like trash", and the
two things that decide that are the voice and whether the audio arrives in time
to sound like a conversation. Measured on this 4-core box:

  piper en_GB-alan-medium   RTF 0.16-0.18   ~63 MB   load 2.2 s
  kokoro am_onyx (onnx)     RTF 1.9-3.5     350 MB   load 5.3 s

A reply is spoken a sentence at a time, so an engine slower than real time
means the first sentence arrives after it should already have finished — Kokoro
is the better voice but on *this* CPU it cannot keep up. So Piper is the
default here, and Kokoro stays selectable for a machine with headroom (it is
the same model the cloud path used). The app bundles its own engine, so this
service is the box side, not the only side.

Clipping: Piper's int16 output can reach full scale and hard-clip (measured
peak 32767 on a long sentence). We synthesise to float, scale to -1 dBFS peak
with a soft ceiling, and then convert once. `evidence/P0-2/` records the peak
and any clipped samples per sentence, so "no clipping" is a number, not a
listening impression.

Protocol: POST /speak {"text": "...", "voice": "..."} -> audio/pcm, with
`x-sample-rate` and `x-audio-format` headers so a client never has to guess
(7.2.0 hardcoded 24 kHz and would have played a different rate at the wrong
speed). GET /health reports the engine, voice and rate that are actually
loaded. Exits non-zero with a readable message when no engine is installed,
because a service that pretends to be healthy is worse than one that says what
it needs.
"""

from __future__ import annotations

import array
import json
import logging
import os
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Optional

LOG = logging.getLogger("jarvis.local_tts")

MODEL_DIR = Path(os.environ.get("JARVIS_MODEL_DIR", "/opt/jarvis/models"))
PIPER_DIR = Path(os.environ.get("JARVIS_PIPER_DIR", str(MODEL_DIR / "piper")))
PIPER_VOICE = os.environ.get("JARVIS_PIPER_VOICE", "en_GB-alan-medium")
PORT = int(os.environ.get("JARVIS_LOCAL_TTS_PORT", "8790"))
ENGINE = os.environ.get("JARVIS_TTS_ENGINE", "auto").strip().lower()
VOICE = os.environ.get("JARVIS_TTS_VOICE", "am_onyx")
SAMPLE_RATE = 24_000  # what the API and the client speak; engines differ
PEAK_CEILING = 0.891  # -1 dBFS


class Synth:
    """One engine, loaded once, serialised: ONNX sessions are not thread-safe."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.engine = ""
        self.voice = ""
        self.rate = SAMPLE_RATE
        self._kokoro: Any = None
        self._piper: Any = None

    # -- loading ----------------------------------------------------------
    def load(self) -> None:
        choice = ENGINE
        if choice == "auto":
            choice = "piper" if self._piper_files() else "kokoro"
        if choice == "piper":
            self._load_piper()
        elif choice == "kokoro":
            self._load_kokoro()
        else:
            raise SystemExit(f"unknown JARVIS_TTS_ENGINE={choice!r} (auto|piper|kokoro)")

    def _piper_files(self) -> Optional[tuple[Path, Path]]:
        model = PIPER_DIR / f"{PIPER_VOICE}.onnx"
        config = PIPER_DIR / f"{PIPER_VOICE}.onnx.json"
        if model.is_file() and config.is_file():
            return model, config
        return None

    def _load_piper(self) -> None:
        files = self._piper_files()
        if files is None:
            print(
                f"piper voice missing: put {PIPER_VOICE}.onnx and .onnx.json in {PIPER_DIR}",
                file=sys.stderr,
            )
            raise SystemExit(4)
        try:
            from piper import PiperVoice  # type: ignore[import-not-found]
        except ImportError as exc:
            print(f"piper is not installed ({exc}). pip install piper-tts", file=sys.stderr)
            raise SystemExit(3)
        self._piper = PiperVoice.load(str(files[0]), config_path=str(files[1]))
        self.engine = "piper"
        self.voice = PIPER_VOICE
        self.rate = int(getattr(self._piper.config, "sample_rate", 22_050))
        LOG.info("piper %s ready at %d Hz", self.voice, self.rate)

    def _load_kokoro(self) -> None:
        try:
            from kokoro_onnx import Kokoro  # type: ignore[import-not-found]
        except ImportError:
            print(
                "kokoro-onnx is not installed. Install it into the service venv:\n"
                "  /opt/jarvis/.venv/bin/pip install kokoro-onnx\n"
                f"then place kokoro-v1.0.onnx and voices-v1.0.bin in {MODEL_DIR}.",
                file=sys.stderr,
            )
            raise SystemExit(3)
        model = MODEL_DIR / "kokoro-v1.0.onnx"
        voices = MODEL_DIR / "voices-v1.0.bin"
        missing = [str(path) for path in (model, voices) if not path.is_file()]
        if missing:
            print(f"model files missing: {', '.join(missing)}", file=sys.stderr)
            raise SystemExit(4)
        self._kokoro = Kokoro(str(model), str(voices))
        self.engine = "kokoro"
        self.voice = VOICE
        self.rate = 24_000
        LOG.info("kokoro %s ready at %d Hz", self.voice, self.rate)

    # -- synthesis --------------------------------------------------------
    def synth(self, text: str, voice: Optional[str] = None) -> tuple[bytes, dict[str, int]]:
        """Return (PCM16 mono at SAMPLE_RATE, stats). Raises on engine failure.

        Always 24 kHz out, whoever the engine is: the wire contract says 24 kHz
        and the client plays what it is told. Piper's British voices are 22.05
        kHz, and handing 22.05 kHz PCM to a 24 kHz player shortens the reply by
        9 % and lifts the pitch — a small mistake that sounds like a bad voice.
        """
        with self.lock:
            if self.engine == "piper":
                floats = self._synth_piper(text)
            else:
                floats = self._synth_kokoro(text, voice)
        pcm, stats = _float_to_pcm16(floats, PEAK_CEILING)
        if self.rate != SAMPLE_RATE:
            pcm = _resample_pcm16(pcm, self.rate, SAMPLE_RATE)
        stats["rate"] = SAMPLE_RATE
        return pcm, stats

    def _synth_piper(self, text: str) -> list[float]:
        chunks = []
        for chunk in self._piper.synthesize(text):
            audio = getattr(chunk, "audio_float_array", None)
            if audio is not None:
                chunks.extend(float(value) for value in audio)
            else:  # older piper: int16 bytes only
                raw = chunk.audio_int16_bytes
                samples = array.array("h")
                samples.frombytes(raw)
                chunks.extend(value / 32768.0 for value in samples)
        return chunks

    def _synth_kokoro(self, text: str, voice: Optional[str]) -> list[float]:
        samples, _rate = self._kokoro.create(
            text, voice=voice or VOICE, speed=1.0, lang="en-us"
        )
        return [float(value) for value in samples]


def _float_to_pcm16(floats: list[float], ceiling: float) -> tuple[bytes, dict[str, int]]:
    """Peak-limit to `ceiling`, then convert once. Returns (pcm, stats).

    Scaling before conversion is what prevents the hard clips Piper produced at
    0 dBFS; the count of samples that were already at or beyond full scale is
    reported, so a reader can tell a genuinely over-driven chunk from a clean
    one that we merely turned down.
    """
    if not floats:
        return b"", {"samples": 0, "peak": 0, "clipped_in": 0, "clipped_out": 0}
    peak = max(abs(value) for value in floats)
    clipped_in = sum(1 for value in floats if abs(value) >= 1.0)
    gain = (ceiling / peak) if peak > ceiling else 1.0
    out = array.array("h")
    clipped_out = 0
    for value in floats:
        sample = int(round(value * gain * 32767.0))
        if sample > 32767 or sample < -32768:
            sample = 32767 if sample > 0 else -32768
            clipped_out += 1
        out.append(sample)
    return out.tobytes(), {
        "samples": len(floats),
        "peak": int(round(peak * 1000)),
        "clipped_in": clipped_in,
        "clipped_out": clipped_out,
    }


def _resample_pcm16(pcm: bytes, rate_from: int, rate_to: int) -> bytes:
    """Windowed-sinc resample of PCM16 mono.

    A linear resample at 22.05 -> 24 kHz folds high frequencies back as a faint
    metallic edge on sibilants, which is exactly the artefact a listener calls
    "bad voice". A 16-tap Blackman-sinc is cheap (a 5 s clip takes tens of ms)
    and flat to about 9 kHz.
    """
    import math

    import numpy as np

    if rate_from == rate_to or not pcm:
        return pcm
    data = np.frombuffer(pcm, dtype="<i2").astype("float64") / 32768.0
    if data.size == 0:
        return pcm
    ratio = rate_to / float(rate_from)
    out_len = max(1, int(round(data.size * ratio)))
    taps = 16
    half = taps // 2
    cutoff = min(1.0, ratio) * 0.94  # anti-alias below the lower Nyquist
    window = np.blackman(taps)
    # Vectorised: one row per output sample, 16 taps wide. A per-sample Python
    # loop cost 20 s for a 10 s sentence; this is milliseconds.
    positions = np.arange(out_len, dtype="float64") / ratio
    base = np.floor(positions).astype(np.int64)
    frac = positions - base
    offsets = np.arange(-half + 1, half + 1)
    idx = base[:, None] + offsets[None, :]
    kernel = np.sinc(cutoff * (offsets[None, :] - frac[:, None])) * window[None, :]
    kernel /= np.sum(kernel, axis=1, keepdims=True)
    inside = (idx >= 0) & (idx < data.size)
    gathered = data[np.clip(idx, 0, data.size - 1)] * inside
    out = np.sum(gathered * kernel, axis=1) * 32767.0
    return np.clip(out, -32768, 32767).astype("<i2").tobytes()


class Handler(BaseHTTPRequestHandler):
    synth_engine: Optional[Synth] = None
    server_version = "jarvis-local-tts/0.2"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - stdlib signature
        LOG.debug("%s - %s", self.address_string(), fmt % args)

    def _json(self, code: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 - stdlib signature
        engine = self.synth_engine
        if self.path == "/health" and engine is not None:
            self._json(
                200,
                {
                    "status": "ok",
                    "engine": engine.engine,
                    "voice": engine.voice,
                    "sample_rate": engine.rate,
                    "audio_format": "pcm_s16le",
                },
            )
            return
        self.send_error(404)

    def do_POST(self) -> None:  # noqa: N802 - stdlib signature
        engine = self.synth_engine
        if self.path != "/speak" or engine is None:
            self.send_error(404)
            return
        length = int(self.headers.get("content-length") or 0)
        if length <= 0 or length > 16_384:
            self.send_error(400, "body must be JSON with a text field")
            return
        try:
            payload = json.loads(self.rfile.read(length))
            text = str(payload.get("text") or "").strip()
            voice = payload.get("voice")
        except (json.JSONDecodeError, UnicodeDecodeError):
            self.send_error(400, "body must be JSON")
            return
        if not text:
            self.send_error(422, "no text")
            return
        try:
            pcm, stats = engine.synth(text, voice if isinstance(voice, str) else None)
        except Exception as exc:  # noqa: BLE001 - report, never crash the unit
            LOG.warning("synthesis failed: %s", exc)
            self.send_error(500, "synthesis failed")
            return
        self.send_response(200)
        self.send_header("content-type", "audio/pcm")
        self.send_header("x-sample-rate", str(stats["rate"]))
        self.send_header("x-audio-format", "pcm_s16le")
        self.send_header("x-peak-milli", str(stats["peak"]))
        self.send_header("x-clipped", str(stats["clipped_out"]))
        self.send_header("content-length", str(len(pcm)))
        self.end_headers()
        self.wfile.write(pcm)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    synth = Synth()
    synth.load()
    Handler.synth_engine = synth

    class Server(ThreadingHTTPServer):
        # Kokoro takes seconds per sentence on a small box. The default backlog
        # of 5 turns a busy moment into "connection refused" for the next caller,
        # which reads like a dead service rather than a queued one.
        request_queue_size = 32

    server = Server(("127.0.0.1", PORT), Handler)
    LOG.info("local tts ready on 127.0.0.1:%d (%s)", PORT, synth.engine)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
