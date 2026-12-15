"""The one error model every tool and every frame uses (Section F §1.4).

The rule from the v5.2.6 audit: nothing raises into the turn loop, and the model
gets a sentence it can read aloud, never a stack trace and never a key.
"""

from __future__ import annotations

import re
from typing import Any, Optional

# The closed set from the plan. A new code is a contract change, not a typo.
CODES = frozenset(
    {
        "invalid_arguments",
        "not_configured",
        "upstream_unavailable",
        "upstream_rate_limited",
        "timeout",
        "client_unavailable",
        "not_supported",
        "permission_denied",
        "tool_limit_reached",
        "conflict",
        "internal",
    }
)

_TAG = re.compile(r"<[^>]{0,200}>")
_SECRET = re.compile(r"(sk-or-[A-Za-z0-9_\-]{4,}|Bearer\s+[A-Za-z0-9._\-]{8,})")


def scrub(text: str, limit: int = 200) -> str:
    """Strip tags, keys and control characters, then truncate."""
    if not text:
        return ""
    cleaned = _TAG.sub(" ", str(text))
    cleaned = _SECRET.sub("[redacted]", cleaned)
    cleaned = " ".join(cleaned.split())
    if len(cleaned) > limit:
        cleaned = cleaned[: limit - 1].rstrip() + "\u2026"
    return cleaned


class ToolError(Exception):
    """A typed, speakable failure. An Exception so tools can raise it."""

    def __init__(
        self,
        code: str,
        message: str,
        retry_after_s: Optional[int] = None,
        safe_to_retry: bool = False,
    ) -> None:
        if code not in CODES:
            raise ValueError(f"unknown tool error code: {code}")
        super().__init__(message)
        self.code = code
        self.message = message
        self.retry_after_s = retry_after_s
        self.safe_to_retry = safe_to_retry

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "code": self.code,
            "message": scrub(self.message),
            "safe_to_retry": bool(self.safe_to_retry),
        }
        if self.retry_after_s is not None:
            payload["retry_after_s"] = int(self.retry_after_s)
        return payload


def not_configured(what: str) -> ToolError:
    return ToolError(
        "not_configured",
        f"{what} isn't set up on the server yet.",
        safe_to_retry=False,
    )


def upstream_unavailable(what: str) -> ToolError:
    return ToolError("upstream_unavailable", f"{what} isn't answering right now.", safe_to_retry=True)


def timed_out(what: str) -> ToolError:
    return ToolError("timeout", f"{what} took too long, so I stopped waiting.", safe_to_retry=True)


def client_unavailable(what: str) -> ToolError:
    return ToolError(
        "client_unavailable",
        f"I can't reach your device for {what} right now.",
        safe_to_retry=False,
    )
