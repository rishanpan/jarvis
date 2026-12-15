"""Kokoro speech: OpenRouter first (Rishan's pick), local Kokoro as the fallback.

v8 P0-2 DECISION: the voice is Kokoro, `hexgrad/kokoro-82m`, through
OpenRouter's `/audio/speech`, proxied by this backend. The key never leaves the
server: it is read from the existing secrets file into this process and used
only in an outbound header. The client gets PCM and nothing else.

Three providers, chosen with `JARVIS_TTS_BACKEND`:

  cloud  OpenRouter Kokoro (default). ~$0.99 per 1M characters; a normal reply
         is a few cents a day, and `db.add_usage("tts", characters=...)` counts
         every character so the Server tab can show it per day.
  local  kokoro-onnx or Piper over loopback, free and offline. Used as the
         automatic fallback when the cloud fails, so a reply is never silent.
  mock   a deterministic tone; tests only.

What Kokoro *cannot* do through OpenRouter (checked against the provider's own
model metadata, 8 Dec): its endpoints list `supported_parameters: []`, so there
is no `timestamp_granularities`, no `stream_format: "sse"` and no `speed`. Word
timings therefore come from `word_timing.py`, and Speed is a client playback
setting. If Rishan ever picks a model that does return word timings, this module
already understands the `{audio, words}` JSON shape and the orchestrator uses
those timings instead of the estimate.

Cache key is hash(text, voice, model) so a repeated phrase costs nothing, and the
cache is a bounded LRU on the data volume (Section B §8: 200 MB).
"""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from .errors import ToolError, not_configured, timed_out
from .upstream import Upstream, estimate_cost_usd

logger = logging.getLogger("jarvis.tts")

CACHE_LIMIT_BYTES = 200 * 1024 * 1024
SAMPLE_RATE = 24_000


@dataclass(frozen=True)
class SpeechClip:
    audio: bytes
    content_type: str
    cached: bool
    characters: int
    usd: float
    backend: str
    # Provider word timings, when the provider returns them: [{"text","start","end"}]
    # with seconds from the start of this clip. Empty for Kokoro, which has none.
    words: list[dict[str, Any]] = field(default_factory=list)


class SpeechCache:
    """Content-addressed files with an LRU sweep. Cheap because clips are small."""

    def __init__(self, directory: Path, limit_bytes: int = CACHE_LIMIT_BYTES) -> None:
        self.directory = Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.limit_bytes = limit_bytes

    def key(self, text: str, voice: str, model: str) -> str:
        digest = hashlib.sha256(f"{model}|{voice}|{text}".encode("utf-8")).hexdigest()
        return digest[:40]

    def path_for(self, key: str) -> Path:
        return self.directory / f"{key}.pcm"

    def get(self, key: str) -> Optional[bytes]:
        path = self.path_for(key)
        try:
            data = path.read_bytes()
        except OSError:
            return None
        try:
            os.utime(path, None)
        except OSError:
            pass
        return data or None

    def put(self, key: str, audio: bytes) -> None:
        path = self.path_for(key)
        tmp = path.with_suffix(".tmp")
        tmp.write_bytes(audio)
        tmp.replace(path)
        self._sweep()

    def _sweep(self) -> None:
        try:
            files = sorted(
                ((p.stat().st_mtime, p) for p in self.directory.glob("*.pcm")),
                key=lambda item: item[0],
            )
        except OSError:
            return
        total = sum(size for size, _ in ((p.stat().st_size, p) for _, p in files))
        for _, path in files:
            if total <= self.limit_bytes:
                break
            try:
                total -= path.stat().st_size
                path.unlink()
            except OSError:
                continue

    def stats(self) -> dict[str, int]:
        files = list(self.directory.glob("*.pcm"))
        return {"clips": len(files), "bytes": sum(p.stat().st_size for p in files)}


class SpeechEngine:
    def __init__(self, upstream: Upstream, cache: SpeechCache) -> None:
        self.upstream = upstream
        self.settings = upstream.settings
        self.cache = cache
        # Tests inject an httpx.MockTransport here; production leaves it None
        # and the loopback call is a real one. No monkeypatching httpx itself.
        self._transport = None
        # Set once the provider has *explicitly* refused a timestamps request.
        # Kokoro's published metadata says it cannot, while a live probe said it
        # can; the only honest answer is to ask once per process and then stop,
        # rather than pay for a rejected request on every phrase of every turn.
        self._timestamps_refused = False

    @property
    def backend(self) -> str:
        return self.settings.tts_backend

    def local_ready(self) -> tuple[bool, str]:
        """Cheap reachability probe for /health; never raises."""
        import httpx

        try:
            with httpx.Client(timeout=1.5, transport=self._transport) as client:
                response = client.get(f"{self.settings.local_tts_url}/health")
            if response.status_code == 200:
                body = response.json()
                return True, f"{body.get('voice', '?')} @ {body.get('sample_rate', '?')} Hz"
            return False, f"local speech answered {response.status_code}"
        except Exception as exc:  # noqa: BLE001
            return False, f"local speech unreachable ({type(exc).__name__})"

    async def _local_speech(self, text: str, voice: str) -> bytes:
        """POST /speak on the loopback service and return PCM16 mono 24 kHz.

        The service holds one model and one voice; it ignores `voice` (the
        synth call has a single fixed voice), so we only pass text. A timeout
        here is a dead service or a stuck model, and the caller should show a
        speech error rather than hang the turn.
        """
        import httpx

        url = f"{self.settings.local_tts_url}/speak"
        try:
            async with httpx.AsyncClient(timeout=20.0, transport=self._transport) as client:
                response = await client.post(url, json={"text": text})
        except Exception as exc:  # noqa: BLE001
            logger.warning("local tts request failed: %s", exc)
            raise ToolError(
                "upstream_unavailable",
                "Local speech is not answering (is jarvis-models running?)",
                safe_to_retry=True,
            ) from exc
        if response.status_code >= 400:
            raise ToolError(
                "upstream_unavailable",
                "Local speech could not say that.",
                safe_to_retry=True,
            )
        audio = response.content
        if not audio:
            raise ToolError("upstream_unavailable", "Local speech returned silence.", safe_to_retry=True)
        rate = response.headers.get("x-sample-rate")
        if rate and rate.isdigit() and int(rate) != SAMPLE_RATE:
            audio = _resample_pcm16(audio, int(rate), SAMPLE_RATE)
        return audio

    async def synthesise(self, text: str, voice: Optional[str] = None) -> SpeechClip:
        """Return PCM16 mono 24 kHz. Never raises a raw error into the turn.

        Order (v8 P0-2 DECISION): cloud Kokoro, then local Kokoro, then a typed
        error. The fallback is automatic and silent to the caller, but it is
        *told* in the clip's `backend`, so the Server tab can show that a reply
        came from the fallback rather than pretending nothing happened.
        """
        text = (text or "").strip()
        voice = voice or self.settings.tts_voice
        if not text:
            raise ToolError("invalid_arguments", "There's nothing to say.")

        mode = self.backend
        model_id = f"local|{voice}" if mode == "local" else self.settings.tts_model
        key = self.cache.key(text, voice, model_id)
        hit = self.cache.get(key)
        if hit is not None:
            return SpeechClip(hit, "audio/pcm", True, len(text), 0.0, mode)

        if mode == "local":
            audio = await self._local_speech(text, voice)
            self.cache.put(key, audio)
            return SpeechClip(audio, "audio/pcm", False, len(text), 0.0, "local-kokoro")

        if mode == "mock" or self.settings.mock_upstream:
            audio = _mock_pcm(text)
            self.cache.put(key, audio)
            return SpeechClip(audio, "audio/pcm", False, len(text), 0.0, "mock")

        if not self.settings.has_key:
            # No key is not the same as no voice: the local model can still
            # speak, and a silent assistant is the one failure he already had.
            if self.local_ready()[0]:
                audio = await self._local_speech(text, voice)
                self.cache.put(key, audio)
                return SpeechClip(audio, "audio/pcm", False, len(text), 0.0, "local-kokoro-nokey")
            raise not_configured("Speech (no OpenRouter key yet)")

        try:
            clip = await self._cloud_speech(text, voice)
        except ToolError as error:
            ready, reason = self.local_ready()
            if not ready or not getattr(self.settings, "tts_fallback_local", True):
                raise
            logger.warning("cloud speech failed (%s); using the local voice (%s)", error.code, reason)
            audio = await self._local_speech(text, voice)
            self.cache.put(key, audio)
            return SpeechClip(
                audio, "audio/pcm", False, len(text), 0.0, f"local-kokoro-fallback:{error.code}"
            )
        self.cache.put(key, clip.audio)
        return clip

    @property
    def wants_timestamps(self) -> bool:
        """Ask for word timings until the provider says it cannot.

        The metadata for hexgrad/kokoro-82m advertises `supported_parameters: []`
        (no timestamps), but the live probe on 8 Dec got HTTP 200 *with* them,
        and a live answer beats a published one. So: on by default, off for the
        rest of the process after the first explicit refusal.
        """
        return bool(getattr(self.settings, "tts_timestamps", False)) and not self._timestamps_refused

    async def _cloud_speech(self, text: str, voice: str) -> SpeechClip:
        """OpenRouter `/audio/speech`, answered as raw PCM or as JSON with words."""
        body: dict[str, Any] = {
            "model": self.settings.tts_model,
            "input": text,
            "voice": voice,
            "response_format": "pcm",
        }
        if self.wants_timestamps:
            # Nonempty granularities make the response JSON with base64 audio
            # plus [{text,start,end}] in seconds (OpenRouter TTS docs).
            body["timestamp_granularities"] = ["word"]

        try:
            response = await self.upstream.request(
                "POST",
                f"{self.settings.openrouter_base}/audio/speech",
                name="openrouter-speech",
                json_body=body,
                timeout=25.0,
            )
        except ToolError:
            raise
        except Exception as exc:  # noqa: BLE001
            logger.warning("tts request failed: %s", exc)
            raise timed_out("Speech") from exc

        if "timestamp_granularities" in body and response.status_code in {400, 404, 415, 422}:
            # The endpoint does not take timings. Say so once, then speak the
            # sentence without them instead of failing the turn over a nicety.
            logger.info(
                "speech provider refused timestamps (%s); using estimated word timings",
                response.status_code,
            )
            self._timestamps_refused = True
            body.pop("timestamp_granularities", None)
            response = await self.upstream.request(
                "POST",
                f"{self.settings.openrouter_base}/audio/speech",
                name="openrouter-speech",
                json_body=body,
                timeout=25.0,
            )

        if response.status_code == 429:
            raise ToolError(
                "upstream_rate_limited",
                "Speech is rate limited for a moment.",
                retry_after_s=30,
                safe_to_retry=True,
            )
        if response.status_code >= 400:
            raise ToolError(
                "upstream_unavailable",
                "The speech provider refused that request.",
                safe_to_retry=True,
            )

        content_type = response.headers.get("content-type", "").split(";")[0].strip().lower()
        words: list[dict[str, Any]] = []
        rate = SAMPLE_RATE
        if "json" in content_type:
            try:
                payload = response.json()
            except Exception as exc:  # noqa: BLE001
                raise ToolError("upstream_unavailable", "The speech provider sent bad JSON.", safe_to_retry=True) from exc
            words = _normalise_words(payload.get("words"))
            if payload.get("audio"):
                try:
                    audio = base64.b64decode(payload["audio"], validate=False)
                except Exception as exc:  # noqa: BLE001
                    raise ToolError("upstream_unavailable", "The speech audio was not decodable.", safe_to_retry=True) from exc
            elif payload.get("url"):
                audio = await self._fetch_audio(str(payload["url"]))
            else:
                raise ToolError("upstream_unavailable", "The speech response carried no audio.", safe_to_retry=True)
            content_type = str(payload.get("media_type") or "audio/pcm").split(";")[0].lower()
        else:
            audio = response.content

        if "timestamp_granularities" in body and not words:
            # A 200 with no words means the provider took the request and ignored
            # the timings. Asking again every phrase would cost bandwidth for
            # nothing, so this process stops asking and the typewriter falls back
            # to word_timing.py, which is measured against real speech.
            logger.info("speech provider answered without word timings; estimating instead")
            self._timestamps_refused = True

        if not audio:
            raise ToolError("upstream_unavailable", "The speech provider returned silence.", safe_to_retry=True)
        if content_type in {"audio/mpeg", "audio/mp3", "audio/ogg", "audio/wav"}:
            # PCM was requested; anything else would be played as noise by a
            # client that was told audio/pcm, so this is an error, not a guess.
            raise ToolError(
                "upstream_unavailable",
                f"The speech provider returned {content_type}, not PCM.",
                safe_to_retry=True,
            )
        return SpeechClip(
            audio, "audio/pcm", False, len(text), estimate_cost_usd(0, 0, len(text)),
            self.settings.tts_model, words,
        )

    async def _fetch_audio(self, url: str) -> bytes:
        import httpx

        if not url.startswith("https://"):
            raise ToolError("upstream_unavailable", "The speech URL was not HTTPS.", safe_to_retry=True)
        try:
            async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                response = await client.get(url)
        except Exception as exc:  # noqa: BLE001
            raise ToolError("upstream_unavailable", "The speech file could not be fetched.", safe_to_retry=True) from exc
        if response.status_code >= 400 or not response.content:
            raise ToolError("upstream_unavailable", "The speech file was empty.", safe_to_retry=True)
        return response.content

def _normalise_words(raw: Any) -> list[dict[str, Any]]:
    """Provider `[{text,start,end}]` in seconds -> the wire shape `[{t,s,e}]` in ms.

    Tolerant on purpose: a provider that adds keys or sends strings must not take
    the turn down, because the typewriter is a nicety and the audio is not.
    """
    if not isinstance(raw, list):
        return []
    out: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        try:
            start = float(item.get("start") or 0.0)
            end = float(item.get("end") or start)
        except (TypeError, ValueError):
            continue
        out.append({"t": text, "s": int(round(start * 1000)), "e": int(round(end * 1000))})
    out.sort(key=lambda word: word["s"])
    return out


def _resample_pcm16(pcm: bytes, rate_from: int, rate_to: int) -> bytes:
    """Linear resample of PCM16 mono. Used only when the local voice is not 24 kHz."""
    import array

    if rate_from == rate_to or not pcm:
        return pcm
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return pcm
    new_len = max(1, int(round(len(samples) * rate_to / float(rate_from))))
    try:
        import numpy as np
    except Exception:  # noqa: BLE001 - the API venv is deliberately small
        # Pure Python so a *missing* numpy cannot silently mislabel the rate:
        # a wrong rate plays fast and high, which is heard as a bad voice.
        out = array.array("h")
        ratio = (len(samples) - 1) / float(max(1, new_len - 1))
        for index in range(new_len):
            position = index * ratio
            left = int(position)
            right = min(left + 1, len(samples) - 1)
            fraction = position - left
            value = samples[left] * (1.0 - fraction) + samples[right] * fraction
            out.append(max(-32768, min(32767, int(round(value)))))
        return out.tobytes()
    data = np.frombuffer(samples, dtype=np.int16).astype("float32")
    x_old = np.linspace(0.0, 1.0, data.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, new_len, endpoint=False)
    out = np.interp(x_new, x_old, data).clip(-32768, 32767).astype("int16")
    return out.tobytes()


def _mock_pcm(text: str) -> bytes:
    """A quiet 240 Hz tone shaped by the text length: non-silent, deterministic."""
    import math
    import struct

    seconds = min(3.0, max(0.25, len(text) / 40.0))
    frames = int(SAMPLE_RATE * seconds)
    out = bytearray()
    for i in range(frames):
        envelope = min(1.0, i / 240.0) * min(1.0, (frames - i) / 480.0)
        sample = int(6000 * envelope * math.sin(2 * math.pi * 240 * i / SAMPLE_RATE))
        out += struct.pack("<h", sample)
    return bytes(out)


def is_silent(pcm: bytes, threshold: int = 32) -> bool:
    """Gate 0 in one function: a clip with no sample above `threshold` is silence."""
    import array

    if len(pcm) < 2:
        return True
    samples = array.array("h")
    samples.frombytes(pcm[: len(pcm) - (len(pcm) % 2)])
    if not samples:
        return True
    peak = max(abs(s) for s in samples)
    return peak <= threshold


def pcm_duration_s(pcm: bytes) -> float:
    return len(pcm) / 2 / SAMPLE_RATE
