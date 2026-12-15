"""Shared HTTP plumbing for every upstream: timeout, jittered retry, breaker.

Section F §4 asks for four things and this is all four in one place: a per-call
timeout, one retry with jitter on 5xx, a circuit breaker after five consecutive
failures for five minutes, and a counter so a quiet degradation is visible
before anyone complains.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from typing import Any, Optional

import httpx

from .config import Settings
from .errors import ToolError

logger = logging.getLogger("jarvis.upstream")

# Prices fetched 6 Dec 2026, US$ per unit.
PRICE_INPUT_PER_M = 0.0503
PRICE_OUTPUT_PER_M = 0.48
PRICE_TTS_PER_M_CHARS = 0.99


def estimate_cost_usd(input_tokens: int, output_tokens: int, characters: int = 0) -> float:
    return (
        input_tokens / 1_000_000 * PRICE_INPUT_PER_M
        + output_tokens / 1_000_000 * PRICE_OUTPUT_PER_M
        + characters / 1_000_000 * PRICE_TTS_PER_M_CHARS
    )


@dataclass
class Breaker:
    """Per-upstream circuit breaker: closed -> open for `cooldown_s` after `threshold`."""

    name: str
    threshold: int = 5
    cooldown_s: float = 300.0
    failures: int = 0
    opened_at: float = 0.0
    total: int = 0
    errors: int = 0

    @property
    def is_open(self) -> bool:
        if self.opened_at == 0.0:
            return False
        if time.time() - self.opened_at > self.cooldown_s:
            self.opened_at = 0.0
            self.failures = 0
            return False
        return True

    def record_ok(self) -> None:
        self.total += 1
        self.failures = 0

    def record_failure(self) -> None:
        self.total += 1
        self.errors += 1
        self.failures += 1
        if self.failures >= self.threshold and self.opened_at == 0.0:
            self.opened_at = time.time()
            logger.warning("upstream %s breaker opened after %d failures", self.name, self.failures)

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "open": self.is_open,
            "failures": self.failures,
            "calls": self.total,
            "errors": self.errors,
        }


@dataclass
class Upstream:
    """One httpx client and one breaker. Injected so tests never touch the network."""

    settings: Settings
    client: Optional[httpx.AsyncClient] = None
    breakers: dict[str, Breaker] = field(default_factory=dict)
    _owned: bool = False

    def breaker(self, name: str) -> Breaker:
        if name not in self.breakers:
            self.breakers[name] = Breaker(name)
        return self.breakers[name]

    async def start(self) -> None:
        if self.client is None:
            self.client = httpx.AsyncClient(
                timeout=httpx.Timeout(30.0, connect=10.0),
                headers={"User-Agent": "JarvisV6/0.1"},
            )
            self._owned = True

    async def close(self) -> None:
        if self._owned and self.client is not None:
            await self.client.aclose()
            self.client = None
            self._owned = False

    @property
    def configured(self) -> bool:
        return self.settings.mock_upstream or self.settings.has_key

    def auth_headers(self) -> dict[str, str]:
        key = self.settings.api_key
        if not key:
            return {}
        return {
            "Authorization": f"Bearer {key}",
            "HTTP-Referer": "https://jarvis.local",
            "X-Title": "Jarvis v6",
        }

    async def request(
        self,
        method: str,
        url: str,
        *,
        name: str,
        json_body: Optional[dict] = None,
        content: Optional[bytes] = None,
        headers: Optional[dict[str, str]] = None,
        timeout: float = 30.0,
        retry: bool = True,
    ) -> httpx.Response:
        """One retry with jitter on 5xx/connect errors, breaker-aware, never raises raw."""
        breaker = self.breaker(name)
        if breaker.is_open:
            raise _breaker_error(name)
        if self.client is None:
            await self.start()

        last_exc: Optional[Exception] = None
        attempts = 2 if retry else 1
        for attempt in range(attempts):
            try:
                assert self.client is not None
                response = await self.client.request(
                    method,
                    url,
                    json=json_body,
                    content=content,
                    headers={**self.auth_headers(), **(headers or {})},
                    timeout=timeout,
                )
                if response.status_code >= 500 and attempt + 1 < attempts:
                    await asyncio.sleep(0.5 + random.random())
                    continue
                if response.status_code >= 500:
                    breaker.record_failure()
                elif response.status_code == 429:
                    breaker.record_failure()
                else:
                    breaker.record_ok()
                return response
            except (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError) as exc:
                last_exc = exc
                if attempt + 1 < attempts:
                    await asyncio.sleep(0.5 + random.random())
                    continue
                breaker.record_failure()
        assert last_exc is not None
        raise ToolError("upstream_unavailable", f"{name} isn't answering right now.", safe_to_retry=True)


def _breaker_error(name: str) -> ToolError:
    return ToolError(
        "upstream_unavailable",
        f"{name} is having a bad time, so I'm holding off for a few minutes.",
        retry_after_s=120,
        safe_to_retry=True,
    )


class RateLimiter:
    """Token bucket per key (device or upstream). Cheap, and enough for a UI bug."""

    def __init__(self, rate: float, burst: int) -> None:
        self.rate = rate
        self.burst = float(burst)
        self._state: dict[str, tuple[float, float]] = {}

    def allow(self, key: str, now: Optional[float] = None) -> bool:
        now = time.time() if now is None else now
        tokens, last = self._state.get(key, (self.burst, now))
        tokens = min(self.burst, tokens + (now - last) * self.rate)
        if tokens < 1.0:
            self._state[key] = (tokens, now)
            return False
        self._state[key] = (tokens - 1.0, now)
        return True
