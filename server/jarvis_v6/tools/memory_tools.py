"""Memory as a tool, not a conversation side effect (Section F §2.4).

Ordinary conversation writes `turns`. Only an explicit remember writes a `facts`
row, and a conflicting key returns `conflict` with both values so the model asks
instead of silently overwriting. A silent overwrite is how an assistant starts
lying confidently.
"""

from __future__ import annotations

import re
import time
from typing import Any

from ..errors import ToolError
from .base import ToolContext, ToolResult

KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_.-]{0,60}$")


def normalise_key(key: str) -> str:
    cleaned = re.sub(r"\s+", "_", (key or "").strip().lower())
    cleaned = re.sub(r"[^a-z0-9_.-]", "", cleaned)
    return cleaned[:60]


async def memory_remember(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    raw_key = str(args.get("key") or "")
    key = normalise_key(raw_key)
    value = str(args.get("value") or "").strip()
    if not key or not KEY_RE.match(key):
        raise ToolError("invalid_arguments", "That memory key isn't usable; use letters, digits, dots or dashes.")
    if not value:
        raise ToolError("invalid_arguments", "There's no value to remember.")
    if len(value) > 200:
        value = value[:200]
    confidence = float(args.get("confidence") or 0.8)

    existing = ctx.db.get_fact(key)
    overwrite = bool(args.get("overwrite"))
    if existing and existing["value"] != value and not overwrite:
        return ToolResult(
            ok=False,
            error=ToolError(
                "conflict",
                f"I already have {key} as '{existing['value']}'. Is '{value}' the new one?",
            ),
            data={"key": key, "existing": existing["value"], "incoming": value},
        )

    ctx.db.upsert_fact(key, value, ctx.turn_id, confidence)
    # "Actually, it is called Orion" corrects the fact this turn wrote; the next
    # turn needs to know which key it was.
    try:
        ctx.db.set_meta(f"fact_key:{ctx.device_id}", key)
    except Exception:  # noqa: BLE001 - bookkeeping must not fail the write
        pass
    return ToolResult(
        ok=True,
        data={"key": key, "value": value, "replaced": bool(existing and existing["value"] != value)},
    )


async def memory_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    query = str(args.get("query") or "").strip()
    limit = int(args.get("limit") or 8)
    facts = ctx.db.facts_for_context(query, limit)
    matches = [
        {"key": row["key"], "value": row["value"], "confidence": row["confidence"]}
        for row in facts
    ]
    turns = ctx.db.search_turns(query, limit=3) if query else []
    return ToolResult(
        ok=True,
        data={
            "facts": matches,
            "turns": [{"role": row["role"], "text": row["text"][:200]} for row in turns],
            "query": query,
        },
    )


async def memory_forget(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    key = normalise_key(str(args.get("key") or ""))
    if not key:
        raise ToolError("invalid_arguments", "Which memory should I forget?")
    removed = ctx.db.delete_fact(key)
    if not removed:
        return ToolResult(ok=True, data={"key": key, "removed": False, "note": "I had nothing stored under that."})
    return ToolResult(ok=True, data={"key": key, "removed": True})


async def task_add(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    title = str(args.get("title") or "").strip()
    if not title:
        raise ToolError("invalid_arguments", "A task needs a title.")
    task_id = ctx.db.add_task(title[:200], args.get("due"), args.get("notes"))
    return ToolResult(ok=True, data={"id": task_id, "title": title[:200], "due": args.get("due")})


async def task_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    limit = int(args.get("limit") or 8)
    rows = ctx.db.open_tasks(limit)
    return ToolResult(
        ok=True,
        data={
            "tasks": [
                {"id": row["id"], "title": row["title"], "due": row["due"], "state": row["state"]}
                for row in rows
            ]
        },
    )
