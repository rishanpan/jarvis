"""Desk and screen vision: one frame in, objects and an identification out.

The frame comes from the client (a `vision.frame` tool.call answered by the
desktop app), so the server never holds a camera open and never sees a stream.
The model call is the only paid part of the turn, so it is capped per turn and
its cost is read back from OpenRouter's own `usage.cost` rather than estimated
from a price table that would be wrong within a week.

`vision.desk` also builds the floating research windows the inspo videos show:
`windows` is a list of ready-made `window.show` payloads (one per identified
object) and, with `research: true`, the web and image results that fill them. The
client only has to honour `window.show` and `ui.arrange`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from typing import Any, Optional

from ..errors import ToolError, client_unavailable
from .base import ToolContext, ToolResult

logger = logging.getLogger("jarvis.tools.vision")

MAX_FRAME_B64 = 400_000  # ~300 KB of JPEG, the client cap is 256 KB
VISION_MAX_PER_TURN = 3

# The budget, in seconds, and why each number is what it is. A vision turn is the
# one turn that can be slow for reasons that are all the server's to bound, and
# I8 AT1 waits 45 s for the reply: it asks "open Deskview and tell me what you
# see" and counts the answer, over the same socket, as the app's reaction.
#
#   frame   6.0  the app answers in well under a second when the camera is live
#                (ui/src/vision.js waits up to 4 s for the first frame itself)
#   model  14.0  max_tokens 600 with one image; 14 s is a slow answer, not a fast one
#   tool   26.0  registry ceiling in tools/__init__.py: frame + model + slack
#   total  30.0  a second model round trip to speak the result, inside the 45 s wait
#
# These used to be 9.0 / 20.0 against a 24 s registry ceiling, which meant the
# ceiling could cut a call that was still inside its own budget, and the model
# answered a cut tool call by trying again (VISION_MAX_PER_TURN is 3).
FRAME_DEADLINE_MS = 6_000
VISION_TIMEOUT_S = 14.0
VISION_TOOL_TIMEOUT_S = 26.0  # mirrors the ToolSpec; a test asserts they agree
RESEARCH_BUDGET_S = 5.0

DESK_PROMPT = """\
You are looking at a photo from a camera pointed at a desk where an electronics
student works. Identify what is in the frame, most important object first.

Answer with JSON only, no prose and no code fence:
{"description":"one or two sentences, plain language",
 "objects":[{"label":"short name","confidence":0.0,"box":[x,y,w,h]}],
 "identification":{"name":"the specific part or product if you are confident","category":"board|component|tool|device|other","confidence":0.0},
 "details":{"text":["any readable labels, part numbers or markings"],"notes":"one sentence"}}

Boxes are fractions of the frame width and height, origin top-left, so a part in
the middle is [0.4,0.4,0.2,0.2]. If you cannot name a part, say what it looks
like and leave identification.name empty. Never invent a part number.
"""

SCREEN_PROMPT = """\
You are looking at a screenshot of a desktop application. Describe what is on
screen and what the user is looking at, then list the interface regions you can
see.

Answer with JSON only, no prose and no code fence:
{"description":"one or two sentences",
 "objects":[{"label":"region or element","confidence":0.0,"box":[x,y,w,h]}],
 "identification":{"name":"","category":"screen","confidence":0.0},
 "details":{"text":["visible headings, numbers or errors"],"notes":"one sentence"}}

Boxes are fractions of the image, origin top-left. Read text exactly; if a label
is unreadable, leave it out rather than guessing.
"""


# Frames the server has actually seen, so an annotation can only target one of them.
# The client draws the overlay; the server keeps the id and the expiry, which is what
# stops "annotate the thing I saw ten minutes ago" from painting a stale box.
FRAME_TTL_S = 120.0
FRAME_CAP = 8
_FRAMES: dict[str, tuple[float, dict[str, Any]]] = {}


def reset_cache() -> None:
    _FRAMES.clear()


def remember_frame(image: str, *, width: Any = None, height: Any = None,
                   source: str = "app") -> str:
    """Register a frame this server analysed; return the id the client annotates."""
    frame_id = "f_" + hashlib.sha1(image.encode("ascii", "ignore")).hexdigest()[:12]
    now = time.time()
    for key, (expiry, _meta) in list(_FRAMES.items()):
        if expiry <= now:
            _FRAMES.pop(key, None)
    if len(_FRAMES) >= FRAME_CAP:
        _FRAMES.pop(min(_FRAMES, key=lambda key: _FRAMES[key][0]), None)
    _FRAMES[frame_id] = (now + FRAME_TTL_S, {
        "width": int(width) if isinstance(width, (int, float)) else None,
        "height": int(height) if isinstance(height, (int, float)) else None,
        "source": _clip(source, 20),
        "observed_at": round(now, 3),
    })
    return frame_id


def frame_info(frame_id: str) -> Optional[dict[str, Any]]:
    """The frame, if it is one this server analysed and it has not expired."""
    entry = _FRAMES.get(str(frame_id or ""))
    if not entry:
        return None
    expiry, meta = entry
    if expiry <= time.time():
        _FRAMES.pop(str(frame_id), None)
        return None
    return {"frame_id": str(frame_id), "expires_at": round(expiry, 3), **meta}


def _clip(value: Any, limit: int = 200) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def _slug(text: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")
    return slug[:40] or "object"


async def _frame(ctx: ToolContext, source: str, max_width: int) -> str:
    if ctx.client_call is None:
        raise client_unavailable("the camera")
    result = await ctx.client_call(
        "vision.frame", {"source": source, "max_width": max_width}, FRAME_DEADLINE_MS
    )
    if not result or not result.get("ok"):
        error = (result or {}).get("error") or {}
        code = error.get("code") or "client_unavailable"
        if code not in {"client_unavailable", "permission_denied", "timeout", "not_supported"}:
            code = "client_unavailable"
        raise ToolError(code, error.get("message") or "The camera didn't send a frame.")
    data = result.get("data") or {}
    image = data.get("image") or data.get("frame") or ""
    if not image:
        raise ToolError("client_unavailable", "The camera sent an empty frame.")
    if image.startswith("data:"):
        _, _, image = image.partition(",")
    image = image.strip()
    if len(image) > MAX_FRAME_B64:
        raise ToolError("invalid_arguments", "That frame is too big for me to look at.")
    try:
        base64.b64decode(image[:64] + "==" * (len(image[:64]) % 4 != 0), validate=False)
    except Exception as exc:  # noqa: BLE001
        raise ToolError("invalid_arguments", "That frame isn't valid image data.") from exc
    return image


def _parse_json(text: str) -> dict[str, Any]:
    cleaned = (text or "").strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[a-zA-Z]*\n?", "", cleaned)
        cleaned = re.sub(r"\n?```$", "", cleaned).strip()
    start, end = cleaned.find("{"), cleaned.rfind("}")
    if start < 0 or end <= start:
        raise ToolError("upstream_unavailable", "The vision model answered in a shape I can't read.")
    try:
        payload = json.loads(cleaned[start : end + 1])
    except ValueError as exc:
        raise ToolError("upstream_unavailable", "The vision model's answer wasn't valid JSON.") from exc
    if not isinstance(payload, dict):
        raise ToolError("upstream_unavailable", "The vision model's answer wasn't an object.")
    return payload


def _objects(payload: dict[str, Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in (payload.get("objects") or [])[:12]:
        if not isinstance(item, dict):
            continue
        box = item.get("box") or []
        if not (isinstance(box, list) and len(box) == 4):
            continue
        try:
            coords = [round(max(0.0, min(1.0, float(v))), 3) for v in box]
        except (TypeError, ValueError):
            continue
        if coords[2] <= 0 or coords[3] <= 0:
            continue
        entry = {
            "label": _clip(item.get("label") or "object", 60),
            "confidence": round(min(1.0, max(0.0, float(item.get("confidence") or 0.0))), 2),
            "box": coords,
        }
        out.append(entry)
    return out


async def _ask(ctx: ToolContext, image: str, prompt: str) -> tuple[dict[str, Any], int, int, float]:
    settings = ctx.upstream.settings
    body = {
        "model": settings.vision_model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": prompt},
                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{image}"}},
                ],
            }
        ],
        "max_tokens": 600,
        "temperature": 0.0,
        "usage": {"include": True},
    }
    response = await ctx.upstream.request(
        "POST",
        f"{settings.openrouter_base}/chat/completions",
        name="openrouter-vision",
        json_body=body,
        timeout=VISION_TIMEOUT_S,
    )
    if response.status_code >= 400:
        raise ToolError("upstream_unavailable", f"The vision model answered {response.status_code}.")
    data = response.json()
    choice = (data.get("choices") or [{}])[0]
    text = ((choice.get("message") or {}).get("content")) or ""
    usage = data.get("usage") or {}
    prompt_tokens = int(usage.get("prompt_tokens") or 0)
    completion_tokens = int(usage.get("completion_tokens") or 0)
    cost = float(usage.get("cost") or 0.0)
    return _parse_json(text), prompt_tokens, completion_tokens, cost


MOCK_ANALYSIS: dict[str, Any] = {
    "description": "Mock frame: a breadboard, an Arduino Uno and a resistor.",
    "objects": [
        {"label": "Arduino Uno", "confidence": 0.9, "box": [0.1, 0.4, 0.4, 0.3]},
        {"label": "resistor", "confidence": 0.8, "box": [0.6, 0.5, 0.1, 0.05]},
    ],
    "identification": {"name": "Arduino Uno R3", "category": "board", "confidence": 0.9},
    "details": {"text": [], "notes": "mock"},
    "model": "mock",
}


async def _understand(ctx: ToolContext, image: str, prompt: str) -> dict[str, Any]:
    """One multimodal turn over these exact pixels, shaped for a text-only brain.

    The brain is a text model, so the honest way to let it "look" is to spend the
    vision model on the frame and hand back what it saw. The image itself never
    enters the conversation: a 256 KB JPEG is ~350 k characters of base64, which
    would evict every other tool schema in the turn. Bounded text, plus a frame id
    the client can annotate, is the same information without the bloat.
    """
    if ctx.upstream.settings.mock_upstream:
        return dict(MOCK_ANALYSIS)
    started = time.monotonic()
    payload, prompt_tokens, completion_tokens, cost = await _ask(ctx, image, prompt)
    try:
        ctx.db.add_usage(
            ctx.device_id,
            "vision",
            input_tokens=prompt_tokens,
            output_tokens=completion_tokens,
            usd=cost,
        )
    except Exception:  # noqa: BLE001
        logger.debug("usage write failed for vision")
    identification = payload.get("identification") or {}
    details = payload.get("details") or {}
    return {
        "description": _clip(payload.get("description"), 400),
        "objects": _objects(payload),
        "identification": {
            "name": _clip(identification.get("name"), 80),
            "category": _clip(identification.get("category"), 20),
            "confidence": round(float(identification.get("confidence") or 0.0), 2),
        },
        "details": {
            "text": [_clip(item, 80) for item in (details.get("text") or [])[:8]],
            "notes": _clip(details.get("notes"), 200),
        },
        "model": ctx.upstream.settings.vision_model,
        "ms": int((time.monotonic() - started) * 1000),
        "usd": round(cost, 6),
    }


async def describe_frame(ctx: ToolContext, image: str,
                         prompt: str = SCREEN_PROMPT) -> dict[str, Any]:
    """The public path used by `ui.screenshot_app`: budget-checked, pixels in."""
    used = ctx.counters.get("vision", 0)
    if used >= VISION_MAX_PER_TURN:
        raise ToolError("tool_limit_reached", "I've looked at three frames this turn already.")
    ctx.counters["vision"] = used + 1
    return await _understand(ctx, image, prompt)


async def _run(ctx: ToolContext, source: str, prompt: str, max_width: int) -> ToolResult:
    if ctx.client_call is None:
        # No client, no frame: this is a real answer even in mock mode, because
        # the mock model still needs something to look at.
        raise client_unavailable("the camera")
    image = await _frame(ctx, source, max_width)
    data = await describe_frame(ctx, image, prompt)
    data["source"] = source
    return ToolResult(ok=True, data=data)


async def _research(ctx: ToolContext, name: str) -> dict[str, Any]:
    """One search, images plus links, for the floating windows.

    Both searches run at once and share one deadline. They used to run one after
    the other, and measured on this box against the local SearXNG that is 7.2 s
    of the turn for no benefit: the web result does not depend on the image one.
    A search that misses the deadline is dropped, not waited for — the vision
    answer is the product here, the windows are decoration, and a slow engine
    must not turn "I can see an Arduino" into a 30 s turn.
    """
    if not name:
        return {}
    from .web import web_search  # local import: web.py imports nothing from here

    async def images() -> list[dict[str, Any]]:
        found = await web_search({"query": name, "kind": "images", "n": 4}, ctx)
        return [r for r in (found.data.get("results") or []) if r.get("image")][:4]

    async def links() -> list[dict[str, Any]]:
        found = await web_search({"query": f"{name} specifications", "kind": "web", "n": 4}, ctx)
        return found.data.get("results") or []

    out: dict[str, Any] = {}
    tasks = {
        "images": asyncio.create_task(_quiet(images)),
        "links": asyncio.create_task(_quiet(links)),
    }
    done, pending = await asyncio.wait(tasks.values(), timeout=RESEARCH_BUDGET_S)
    for task in pending:
        task.cancel()
    for key, task in tasks.items():
        if task in done and not task.cancelled() and task.exception() is None:
            out[key] = task.result()
        else:
            out[key] = []
    if pending:
        logger.info("vision research: %d of 2 searches missed the %.1f s budget", len(pending), RESEARCH_BUDGET_S)
    return out


async def _quiet(work) -> list[dict[str, Any]]:
    """A search that fails is an empty list, never a failed vision answer."""
    try:
        return await work()
    except ToolError:
        return []
    except Exception as exc:  # noqa: BLE001 - the search engine is not the product
        logger.debug("vision research failed: %s", exc)
        return []


def _windows(identification: dict[str, Any], details: dict[str, Any], research: dict[str, Any]) -> list[dict[str, Any]]:
    name = identification.get("name") or ""
    if not name:
        return []
    sections = [
        {"label": "Identified", "text": f"{name} ({identification.get('category') or 'object'})"},
    ]
    for line in (details.get("text") or [])[:3]:
        sections.append({"label": "Read from the object", "text": line})
    for link in (research.get("links") or [])[:3]:
        sections.append(
            {"label": "Source", "text": link.get("title") or "", "url": link.get("url") or ""}
        )
    images = [item.get("image") for item in (research.get("images") or []) if item.get("image")]
    return [
        {
            "id": f"desk-{_slug(name)}",
            "title": name,
            "source": "VISION / desk",
            "sections": sections,
            "images": images[:4],
        }
    ]


async def vision_desk(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    research = bool(args.get("research"))
    result = await _run(ctx, "desk", DESK_PROMPT, int(args.get("max_width") or 1024))
    if research and result.ok:
        found = await _research(ctx, (result.data.get("identification") or {}).get("name") or "")
        result.data["research"] = found
        result.data["windows"] = _windows(result.data["identification"], result.data["details"], found)
        if result.data["windows"]:
            # A fullscreen view (map, news) replaces the workspace and closes
            # floating windows, so the order is not cosmetic: fullscreen first,
            # windows second, arrange last. Verified against V1.10.
            result.data["ui_hint"] = (
                "Open any fullscreen view (map, news) first, then ui.show_window these "
                "windows, then ui.arrange with layout grid."
            )
    return result


async def vision_screen(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    return await _run(ctx, "screen", SCREEN_PROMPT, int(args.get("max_width") or 1600))
