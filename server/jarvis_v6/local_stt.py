"""Local speech-to-text: faster-whisper on the box, no key, no per-clip cost.

Why this exists (v8, P0-1). 7.2.0 leaned on the browser Web Speech API, which
does not exist in the Windows WebView2 the desktop app runs in, so Rishan got
"Speech recognition unavailable" and voice was dead. The default path is now
whisper.cpp inside the Tauri app, but a client without a bundled engine
must still work: this is the server fallback, and it runs on this box rather
than at OpenRouter, so a turn costs no credits and no audio leaves the machine.

`faster-whisper` (CTranslate2, int8) is the same Whisper weights as
whisper.cpp; a 4-core box transcribes a 4 s utterance in well under a second
(measured: see notes/voice-decision.md). Nothing here is imported at module
scope, because the API image must still boot when the engine is absent — the
service then reports `unavailable` instead of crashing.

Configuration:
  JARVIS_WHISPER_DIR    default /opt/jarvis/models/whisper
  JARVIS_WHISPER_MODEL  default base.en   (a name, or a directory of an
                                           already-converted CT2 model)
  JARVIS_WHISPER_THREADS default 2
"""

from __future__ import annotations

import array
import io
import logging
import os
import threading
import time
import wave
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger("jarvis.local_stt")

TARGET_RATE = 16_000
_MISSING = object()


class EngineMissing(RuntimeError):
    """The engine or its model files are not installed. Never a runtime error."""


@dataclass(frozen=True)
class LocalTranscript:
    text: str
    language: Optional[str]
    duration_s: float
    ms: int
    model: str
    segments: int = 0


def _pcm_to_float(pcm: bytes, rate: int) -> Any:
    """PCM16 mono -> float32 mono at TARGET_RATE, without numpy in the caller."""
    import numpy as np

    samples = array.array("h")
    usable = len(pcm) - (len(pcm) % 2)
    samples.frombytes(pcm[:usable])
    data = np.frombuffer(samples, dtype=np.int16).astype("float32") / 32768.0
    if rate != TARGET_RATE and data.size:
        # Linear resample. Whisper resamples to 16 kHz internally anyway; this
        # only has to be good enough not to smear a consonant.
        ratio = TARGET_RATE / float(rate)
        new_len = max(1, int(round(data.size * ratio)))
        x_old = np.linspace(0.0, 1.0, data.size, endpoint=False)
        x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
        data = np.interp(x_new, x_old, data).astype("float32")
    return data


def decode_wav(audio: bytes) -> tuple[Any, float]:
    """WAV bytes -> (float32 samples at 16 kHz, duration seconds).

    Only `wave` from the stdlib, so a clip can be checked without ffmpeg. A
    malformed header raises ValueError rather than being treated as raw PCM:
    guessing the format is how you transcribe noise and call it a bug.
    """
    try:
        with wave.open(io.BytesIO(audio), "rb") as handle:
            if handle.getnchannels() != 1 or handle.getsampwidth() != 2:
                raise ValueError("audio must be mono PCM16")
            rate = handle.getframerate()
            frames = handle.readframes(handle.getnframes())
    except wave.Error as exc:
        raise ValueError(f"not a PCM16 WAV: {exc}") from exc
    if not frames:
        raise ValueError("the clip is empty")
    data = _pcm_to_float(frames, rate)
    return data, data.size / float(TARGET_RATE)


class LocalWhisper:
    """One lazily-loaded model per process, loaded under a lock, in a thread."""

    def __init__(
        self,
        model_dir: Optional[Path] = None,
        model_name: Optional[str] = None,
        threads: int = 2,
    ) -> None:
        self.model_dir = Path(
            model_dir or os.environ.get("JARVIS_WHISPER_DIR", "/opt/jarvis/models/whisper")
        )
        self.model_name = model_name or os.environ.get("JARVIS_WHISPER_MODEL", "base.en")
        self.threads = max(1, threads)
        self._model: Any = _MISSING
        self._lock = threading.Lock()
        self.load_ms: Optional[int] = None
        self._last_error: Optional[str] = None

    # -- availability -----------------------------------------------------
    def model_path(self) -> Path:
        candidate = Path(self.model_name)
        if candidate.is_absolute():
            return candidate
        return self.model_dir / candidate

    def availability(self) -> tuple[bool, str]:
        """(usable, reason). Cheap: no import of the engine unless files look right."""
        path = self.model_path()
        try:
            present = path.exists()
        except OSError as exc:
            # /opt/jarvis/models is 0750 jarvis: a process that is not the
            # service user gets EACCES, not False. `exists()` raises, and a
            # health check that 500s because it cannot stat a directory is
            # exactly the "pretends to be healthy" failure inverted.
            return False, f"cannot read {path} ({type(exc).__name__})"
        if not present:
            return False, f"no model at {path}"
        try:
            import faster_whisper  # type: ignore[import-not-found]  # noqa: F401
            import numpy  # type: ignore[import-not-found]  # noqa: F401
        except Exception as exc:  # noqa: BLE001 - any import failure means absent
            return False, f"local engine dependencies missing ({exc})"
        return True, "ok"

    # -- engine -----------------------------------------------------------
    def _load(self) -> Any:
        with self._lock:
            if self._model is not _MISSING:
                return self._model
            ok, reason = self.availability()
            if not ok:
                raise EngineMissing(reason)
            from faster_whisper import WhisperModel  # type: ignore[import-not-found]

            started = time.monotonic()
            self._model = WhisperModel(
                str(self.model_path()),
                device="cpu",
                compute_type="int8",
                cpu_threads=self.threads,
                local_files_only=True,
            )
            self.load_ms = int((time.monotonic() - started) * 1000)
            logger.info("whisper %s loaded in %d ms", self.model_name, self.load_ms)
            return self._model

    def warm(self) -> bool:
        """Load the model now. Returns False instead of raising."""
        try:
            self._load()
            return True
        except Exception as exc:  # noqa: BLE001
            self._last_error = str(exc)
            logger.warning("whisper unavailable: %s", exc)
            return False

    def transcribe_pcm(self, pcm: bytes, rate: int = TARGET_RATE) -> LocalTranscript:
        """PCM16 bytes at `rate`. Blocking; call from a thread (the API does)."""
        return self._transcribe_float(_pcm_to_float(pcm, rate))

    def _transcribe_float(self, audio: Any) -> LocalTranscript:
        model = self._load()
        if getattr(audio, "size", 0) == 0:
            raise ValueError("the clip is empty")
        started = time.monotonic()
        segments, info = model.transcribe(
            audio,
            beam_size=1,
            language="en",
            condition_on_previous_text=False,
            vad_filter=True,
        )
        parts = []
        for segment in segments:
            parts.append(segment.text)
        text = " ".join(part.strip() for part in parts if part.strip()).strip()
        return LocalTranscript(
            text=text,
            language=getattr(info, "language", None),
            duration_s=float(getattr(info, "duration", audio.size / TARGET_RATE) or 0.0),
            ms=int((time.monotonic() - started) * 1000),
            model=self.model_name,
            segments=len(parts),
        )

    def transcribe_wav(self, audio: bytes) -> LocalTranscript:
        data, _duration = decode_wav(audio)
        return self._transcribe_float(data)

    @property
    def loaded(self) -> bool:
        return self._model is not _MISSING

    def health(self) -> dict[str, Any]:
        ok, reason = self.availability()
        return {
            "engine": "faster-whisper",
            "model": self.model_name,
            "path": str(self.model_path()),
            "available": ok,
            "reason": reason,
            "loaded": self.loaded,
            "load_ms": self.load_ms,
            "last_error": self._last_error,
        }
