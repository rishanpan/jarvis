"""Client-delegated tools: the hardware moved to the client in v6.

`system.stats`, `nowplaying.status` and `vision.look` read the machine and the
camera that are now on Rishan's desk, not on this box. They travel down the
socket as `tool.call` and come back as `tool.result`, and "no client attached" is
a legitimate answer the model reads out, not an error to retry.
"""

from __future__ import annotations

from typing import Any

from ..errors import ToolError, client_unavailable
from .base import ToolContext, ToolResult


async def _delegate(name: str, args: dict[str, Any], ctx: ToolContext, deadline_ms: int) -> ToolResult:
    if ctx.client_call is None:
        raise client_unavailable(name.replace(".", " "))
    result = await ctx.client_call(name, args, deadline_ms)
    if not result or not result.get("ok", False):
        error = (result or {}).get("error") or {}
        code = error.get("code") or "client_unavailable"
        # `upstream_unavailable` is the code the desktop sends when its own feed
        # is down or empty (CONTRACTS §2 @568bf4e). Coercing it to
        # `client_unavailable` erased the one difference the server needs: a dead
        # feed is not a bad callsign, and BUG-25 spoke a failure as a selection
        # because the reason never arrived.
        if code not in {
            "client_unavailable",
            "permission_denied",
            "timeout",
            "not_supported",
            "invalid_arguments",
            "upstream_unavailable",
            "upstream_rate_limited",
            "not_configured",
        }:
            code = "client_unavailable"
        raise ToolError(code, error.get("message") or f"Your device couldn't answer {name}.")
    return ToolResult(ok=True, data=result.get("data") or {})


async def system_stats(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return await _delegate("system.stats", args, ctx, deadline_ms=3000)


async def nowplaying_status(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return await _delegate("nowplaying.status", args, ctx, deadline_ms=3000)


async def vision_look(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """One shot, never a stream. A camera that refuses is `permission_denied`."""
    return await _delegate("vision.look", args, ctx, deadline_ms=20000)


async def vision_objects_detect(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Detected objects from the client's local model.

    The client owns the camera and the model, so this is a delegation like
    `vision.look`: whatever boxes it returns are the boxes the model may read,
    and `not_supported` from an older client is an honest answer, not an error
    to retry. One short inference (~300 ms) or the live overlay's last frame.
    """
    return await _delegate("vision.objects.detect", args, ctx, deadline_ms=4000)
