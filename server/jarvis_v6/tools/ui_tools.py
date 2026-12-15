"""Native UI control: the ten `ui.*` tools, executed by the desktop client.

Each one is a client-class tool: the server sends a `tool.call` down the socket
and the app runs the matching `JarvisUI` hook. The full contract, including the
exact ack shape per tool, is `backend/UI-TOOLS.md` — this module is the server
half of it and nothing here renders anything.
"""

from __future__ import annotations

import base64
import math
from typing import Any

from ..errors import ToolError
from . import vision
from .base import ToolContext, ToolResult
from .client import _delegate

CAPABILITY = "ui"

VIEWS = (
    "news", "map", "map3d", "vision", "research", "document", "history",
    "pcb", "studio", "weather", "flights", "satellites", "ships", "settings",
    # V8.1 §6.2: the new view ids, in the same wave as the client registry (F04).
    "home", "calendar", "chat", "spotify", "files", "cloud_desktop",
    # V8.2 desktop: the PC widget's view id (CONTRACTS-v82). The client owns
    # what it renders; the server only has to accept the name.
    "pc",
)
LAYOUTS = ("grid", "stack", "focus", "reset", "split-left", "split-right")
LAYERS = ("aircraft", "satellites", "ships", "weather-radar", "airports", "events")
TRACK_MODES = ("chase", "orbit", "cockpit", "stop")
THEMES = ("jarvis", "rose")
LEVELS = ("info", "success", "warning", "error")


async def _call(name: str, args: dict[str, Any], ctx: ToolContext, deadline_ms: int = 3500) -> ToolResult:
    return await _delegate(name, args, ctx, deadline_ms)


def _meta_get(ctx: ToolContext, key: str, default: str = "") -> str:
    try:
        return str(ctx.db.get_meta(f"{key}:{ctx.device_id}", default) or default)
    except Exception:  # noqa: BLE001
        return default


def _meta_set(ctx: ToolContext, key: str, value: str) -> None:
    try:
        ctx.db.set_meta(f"{key}:{ctx.device_id}", value)
    except Exception:  # noqa: BLE001
        pass


def _remember_view(ctx: ToolContext, view: str | None) -> None:
    """The active view is context, not a fact about the client.

    A follow-up turn ("zoom in", "which one is that") asks about what is on
    screen. Recording it here means routing can see the map or the chat window
    without asking the client a question mid-turn. Best effort: a failed write
    must not fail the UI call.
    """
    try:
        if view:
            ctx.db.set_meta(f"view:{ctx.device_id}", str(view))
        else:
            ctx.db.set_meta(f"view:{ctx.device_id}", "")
    except Exception:  # noqa: BLE001
        pass


def _open_views(ctx: ToolContext) -> list[str]:
    """Windows the client has acknowledged opening, newest last.

    The desktop app can have the news and the weather view open at once and then
    ask "close one of those two". Only the acks are trusted: an open_view that
    failed is not an open window.
    """
    import json

    raw = _meta_get(ctx, "views", "[]")
    try:
        loaded = json.loads(raw)
    except (TypeError, ValueError):
        return []
    return [str(view) for view in loaded if isinstance(view, str)] if isinstance(loaded, list) else []


def _store_views(ctx: ToolContext, views: list[str]) -> None:
    import json

    _meta_set(ctx, "views", json.dumps(views[-8:]))


def _view_opened(ctx: ToolContext, view: str) -> None:
    views = [item for item in _open_views(ctx) if item != view]
    views.append(view)
    _store_views(ctx, views)


def _view_closed(ctx: ToolContext, view: str) -> None:
    _store_views(ctx, [item for item in _open_views(ctx) if item != view])


def _remember_follow(ctx: ToolContext, **values: Any) -> None:
    """One small JSON record of what a follow-up can attach to."""
    import json

    try:
        loaded = json.loads(_meta_get(ctx, "state", "{}") or "{}")
    except (TypeError, ValueError):
        loaded = {}
    record = loaded if isinstance(loaded, dict) else {}
    record.update(values)
    _meta_set(ctx, "state", json.dumps(record))


async def ui_open_view(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    result = await _call("ui.open_view", args, ctx)
    view = str(args.get("view") or "")
    if result.ok and view:
        _remember_view(ctx, view)
        _view_opened(ctx, view)
        if view in ("map", "map3d"):
            centre: dict[str, Any] = {}
            for key in ("lat", "lon"):
                if args.get(key) is not None:
                    centre[key] = args[key]
            if args.get("zoom") is not None:
                centre["zoom"] = args["zoom"]
            if centre:
                _remember_follow(ctx, map=centre)
    return result


async def ui_close_view(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    result = await _call("ui.close_view", args, ctx)
    if result.ok:
        current = ctx.db.get_meta(f"view:{ctx.device_id}", "") or ""
        closing = str(args.get("view") or "")
        if not closing:
            _store_views(ctx, [])
        else:
            _view_closed(ctx, closing)
        if not closing or closing == current:
            _remember_view(ctx, None)
    return result


async def ui_arrange(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    result = await _call("ui.arrange", args, ctx)
    if result.ok:
        # B2-021 turn 3 "the other one on the left" needs the split the last
        # arrange really produced, not the one that was asked for.
        data = result.data if isinstance(result.data, dict) else {}
        placed = data.get("views")
        if isinstance(placed, list):
            _remember_follow(
                ctx,
                placement={
                    "layout": str(args.get("layout") or ""),
                    "views": [str(view) for view in placed],
                },
            )
    return result


async def ui_show_window(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return await _call("ui.show_window", args, ctx)


async def ui_map_navigate(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    result = await _call("ui.map_navigate", args, ctx)
    if result.ok:
        _remember_view(ctx, "map")
        centre: dict[str, Any] = {
            "lat": args.get("lat"),
            "lon": args.get("lon"),
            "zoom": args.get("zoom"),
        }
        if centre["lat"] is not None and centre["lon"] is not None:
            _remember_follow(ctx, map=centre)
    return result


async def ui_map_layer(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    result = await _call("ui.map_layer", args, ctx)
    if result.ok and str(args.get("layer") or ""):
        # "Turn that layer off again" needs the layer the last turn touched.
        _remember_follow(ctx, layer=str(args.get("layer")))
    return result


async def ui_track_flight(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    mode = str(args.get("mode") or "chase")
    if mode != "stop" and not (args.get("callsign") or args.get("icao24")):
        raise ToolError("invalid_arguments", "Which flight? I need a callsign or an icao24 code.")
    return await _call("ui.track_flight", args, ctx)


async def ui_set_theme(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    result = await _call("ui.set_theme", args, ctx)
    theme = str(args.get("theme") or "")
    if result.ok and theme:
        # "go back to the previous theme" needs both ends of the switch.
        current = _meta_get(ctx, "theme", "")
        if not current:
            current = "jarvis"  # the theme the app ships with
        if current == theme:
            # Asking for the theme that is already on is not a switch: the way
            # back must still point at the one before it.
            _remember_follow(ctx, theme=theme)
        else:
            _remember_follow(ctx, theme=theme, theme_previous=current)
        _meta_set(ctx, "theme", theme)
    return result


async def ui_notify(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return await _call("ui.notify", args, ctx)


MAX_REGIONS = 12
REGION_TTL_MS = (200, 30_000)
DEFAULT_REGION_TTL_MS = 8_000


def _image_problem(image: str) -> str | None:
    """Why this frame cannot be analysed, or None if it can. Cheap checks only."""
    if not isinstance(image, str) or not image:
        return "The app sent an empty screenshot."
    if len(image) > vision.MAX_FRAME_B64:
        return "That screenshot is too big to look at."
    try:
        base64.b64decode(image[:64] + "==" * (len(image[:64]) % 4 != 0), validate=False)
    except Exception:  # noqa: BLE001
        return "The screenshot wasn't valid image data."
    return None


async def ui_screenshot_app(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Capture the app window, then actually look at it (F12).

    V8.0.1 popped `image` and told the model "a picture exists", so "what's on my
    screen?" was answered by a model that had never seen the screen. The frame now
    goes to the vision model, and what comes back is bounded text plus a frame id
    the client can annotate. The base64 still never enters the brain's context: it
    would evict every other tool schema in the turn.
    """
    result = await _call("ui.screenshot_app", args, ctx, deadline_ms=6000)
    if not result.ok:
        return result
    image = result.data.pop("image", None)
    result.data["image_available"] = bool(image)
    if not image:
        return result
    result.data["bytes"] = len(image) * 3 // 4
    problem = _image_problem(image)
    if problem:
        result.data["analysis_error"] = {"code": "invalid_arguments", "message": problem}
        return result

    frame_id = vision.remember_frame(
        image,
        width=result.data.get("width"),
        height=result.data.get("height"),
        source="app",
    )
    try:
        analysis = await vision.describe_frame(ctx, image, vision.SCREEN_PROMPT)
    except ToolError as exc:
        # The frame is real even when the look failed; say which part failed rather
        # than reporting an image the model cannot use.
        result.data["frame_id"] = frame_id
        result.data["analysis_error"] = exc.as_payload()
        return result

    for key in ("description", "objects", "identification", "details", "model", "ms", "usd"):
        if key in analysis:
            result.data[key] = analysis[key]
    # Same boxes, in the shape `ui.vision.annotate` accepts, so a highlight does not
    # need the model to re-derive x/y/w/h from a box array and get the order wrong.
    regions = []
    for index, item in enumerate(result.data.get("objects") or []):
        box = item.get("box") or []
        if len(box) != 4:
            continue
        regions.append({
            "id": f"r{index + 1}",
            "label": item.get("label") or "",
            "x": box[0], "y": box[1], "w": box[2], "h": box[3],
            "confidence": item.get("confidence", 1.0),
        })
    if regions:
        result.data["regions"] = regions
    result.data["frame_id"] = frame_id
    result.data["regions_are_normalized"] = True
    return result


def _check_regions(value: Any) -> list[dict[str, Any]]:
    """Validate the regions here, not only in the schema: bounds are cross-field."""
    if not isinstance(value, list) or not value:
        raise ToolError("invalid_arguments", "I need at least one region to highlight.")
    if len(value) > MAX_REGIONS:
        raise ToolError("invalid_arguments", f"At most {MAX_REGIONS} regions at once.")
    clean: list[dict[str, Any]] = []
    for index, item in enumerate(value):
        if not isinstance(item, dict):
            raise ToolError("invalid_arguments", f"Region {index + 1} isn't an object.")
        try:
            x = float(item.get("x"))
            y = float(item.get("y"))
            w = float(item.get("w"))
            h = float(item.get("h"))
        except (TypeError, ValueError):
            raise ToolError("invalid_arguments", f"Region {index + 1} needs x, y, w and h.") from None
        if not all(math.isfinite(n) for n in (x, y, w, h)):
            raise ToolError("invalid_arguments", f"Region {index + 1} has a non-finite number.")
        if any(n < 0.0 or n > 1.0 for n in (x, y, w, h)):
            raise ToolError("invalid_arguments",
                            f"Region {index + 1} must be fractions between 0 and 1.")
        if w <= 0.0 or h <= 0.0:
            raise ToolError("invalid_arguments", f"Region {index + 1} has no area.")
        if x + w > 1.0001 or y + h > 1.0001:
            raise ToolError("invalid_arguments",
                            f"Region {index + 1} runs outside the frame.")
        confidence = item.get("confidence", 1.0)
        try:
            confidence = float(confidence)
        except (TypeError, ValueError):
            confidence = 1.0
        clean.append({
            "id": str(item.get("id") or f"r{index + 1}")[:32],
            "label": str(item.get("label") or "")[:80],
            "x": round(x, 4), "y": round(y, 4), "w": round(w, 4), "h": round(h, 4),
            "confidence": round(min(1.0, max(0.0, confidence)), 2),
        })
    return clean


async def ui_vision_annotate(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Put labelled boxes on the frame the user is actually looking at.

    The frame id comes from this server's own `ui.screenshot_app` or `vision.*`
    result, so an annotation cannot target a frame the server never saw or one
    whose overlay has already expired (A24: valid coordinates, expiry, no stale
    overlay). The client owns the drawing; this only validates and asks it.
    """
    frame_id = str(args.get("frame_id") or "")
    info = vision.frame_info(frame_id)
    if info is None:
        raise ToolError("invalid_arguments",
                        "That frame has expired. Take a new screenshot first.")
    regions = _check_regions(args.get("regions"))
    try:
        ttl_ms = int(args.get("ttl_ms") or DEFAULT_REGION_TTL_MS)
    except (TypeError, ValueError):
        raise ToolError("invalid_arguments", "ttl_ms must be a whole number of milliseconds.") from None
    low, high = REGION_TTL_MS
    if not low <= ttl_ms <= high:
        raise ToolError("invalid_arguments",
                        f"ttl_ms must be between {low} and {high}.")

    result = await _call(
        "ui.vision.annotate",
        {"frame_id": frame_id, "regions": regions, "ttl_ms": ttl_ms},
        ctx,
        deadline_ms=3000,
    )
    # A postcondition, not an echo: the overlay must say it drew something.
    if not result.data.get("rendered"):
        raise ToolError("internal", "The overlay didn't confirm it drew the regions.")
    data = {
        "rendered": True,
        "frame_id": frame_id,
        "regions": len(regions),
        "ttl_ms": ttl_ms,
        "expires_at": info.get("expires_at"),
    }
    if "state_revision" in result.data:
        data["state_revision"] = result.data["state_revision"]
    return ToolResult(ok=True, data=data)
