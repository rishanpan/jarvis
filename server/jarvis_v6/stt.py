"""Server-side transcription: local Whisper first, OpenRouter as the fallback.

Client whisper.cpp stays the default (Section C) — nothing should have to
upload a clip to be understood. This is the server path for a client that has
no bundled engine, and since v8 it prefers `local_stt.LocalWhisper` on this box
(free, offline, no audio leaves the machine) and only reaches OpenRouter when
the local engine is not installed and a key exists.

The OpenRouter path is capped so a phone cannot turn the box into a dictation
service: 15 s and 2 MiB per clip, 6 clips a minute per device (enforced by the
caller, `state.utterance_limiter`).
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Optional

from .errors import ToolError, not_configured
from .local_stt import EngineMissing, LocalWhisper
from .upstream import Upstream

logger = logging.getLogger("jarvis.stt")


@dataclass(frozen=True)
class Transcript:
    text: str
    language: Optional[str]
    duration_s: Optional[float]
    backend: str


class TranscriptionEngine:
    def __init__(self, upstream: Upstream, local: Optional[LocalWhisper] = None) -> None:
        self.upstream = upstream
        self.settings = upstream.settings
        self.local = local or LocalWhisper()

    @property
    def backend(self) -> str:
        """`auto` (default), `local` or `cloud`.

        `auto` is the honest default: use the box when the model is installed,
        otherwise the cloud when there is a key, otherwise say what is missing.
        """
        return getattr(self.settings, "stt_backend", "auto")

    def local_ready(self) -> tuple[bool, str]:
        return self.local.availability()

    async def transcribe(
        self, audio: bytes, filename: str = "utterance.wav", content_type: str = "audio/wav"
    ) -> Transcript:
        if not audio:
            raise ToolError("invalid_arguments", "That recording was empty.")
        if self.backend == "mock":
            return Transcript(
                text=f"mock transcript of {len(audio)} bytes", language="en", duration_s=None, backend="mock"
            )

        if self.backend != "cloud":
            ready, reason = self.local.availability()
            if ready:
                try:
                    result = await asyncio.to_thread(self.local.transcribe_wav, audio)
                except EngineMissing as exc:  # model vanished between check and use
                    logger.warning("local stt unavailable: %s", exc)
                except ValueError as exc:
                    # A malformed clip is the caller's answer, not a cloud retry:
                    # uploading garbage would only cost a request to fail twice.
                    raise ToolError("invalid_arguments", str(exc)) from exc
                else:
                    return Transcript(
                        text=result.text,
                        language=result.language,
                        duration_s=result.duration_s,
                        backend=f"local-whisper:{result.model}",
                    )
            elif self.backend == "local":
                raise not_configured(f"Local transcription ({reason})")
            else:
                logger.info("local stt not used (%s), trying the cloud", reason)

        # A mocked *upstream* is about the paid provider, not about the ears: an
        # instance with a local model still transcribes for real, which is how
        # the v8 voice smoke exercised the real path while offline.
        if self.settings.mock_upstream:
            return Transcript(
                text=f"mock transcript of {len(audio)} bytes", language="en", duration_s=None, backend="mock"
            )
        if not self.settings.has_key:
            raise not_configured("Transcription")

        files = {"file": (filename, audio, content_type)}
        data = {"model": self.settings.stt_model, "response_format": "json"}
        if self.upstream.client is None:
            await self.upstream.start()
        breaker = self.upstream.breaker("openrouter-stt")
        if breaker.is_open:
            raise ToolError(
                "upstream_unavailable",
                "Transcription is cooling down after repeated failures.",
                retry_after_s=120,
                safe_to_retry=True,
            )
        try:
            assert self.upstream.client is not None
            response = await self.upstream.client.post(
                f"{self.settings.openrouter_base}/audio/transcriptions",
                data=data,
                files=files,
                headers=self.upstream.auth_headers(),
                timeout=45.0,
            )
        except Exception as exc:  # noqa: BLE001
            breaker.record_failure()
            logger.warning("stt request failed: %s", exc)
            raise ToolError("upstream_unavailable", "Transcription didn't answer.", safe_to_retry=True) from exc

        if response.status_code >= 400:
            breaker.record_failure()
            raise ToolError("upstream_unavailable", "Transcription was refused.", safe_to_retry=True)
        breaker.record_ok()
        try:
            payload = response.json()
        except Exception:  # noqa: BLE001
            return Transcript(text=response.text.strip(), language=None, duration_s=None, backend="cloud")
        return Transcript(
            text=str(payload.get("text") or "").strip(),
            language=payload.get("language"),
            duration_s=payload.get("duration"),
            backend="cloud",
        )
