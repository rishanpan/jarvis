"""Tool discovery inside a turn (F05).

The V8.0.1 router put a fixed 8-tool shortlist in the prompt and kept it for the
whole turn: a tool nobody remembered to add to the keyword table (`ui.track_flight`
was exactly that) could never be called, a follow-up sentence could not reach a
tool the first sentence had not routed, and `tools.search` did not exist at all.

These three tools are always in the prompt and never evicted. `describe` appends
the described specs to the current turn's tool set — the orchestrator reads
`ctx.discovered` after every round — so discovery ends in an actual call rather
than a schema the model is not allowed to use.

They read the registry, which is why `ToolContext` carries it. They never touch
the network, never cost money, and do not count against the paid-tool counters.
"""

from __future__ import annotations

from typing import Any

from .base import ToolContext, ToolResult, tokenize

MAX_RESULTS = 20
SUMMARY_KEYS = ("name", "title", "namespace", "description", "risk", "availability")


def _registry(ctx: ToolContext):
    if ctx.registry is None:  # pragma: no cover - the app always injects it
        raise RuntimeError("the registry was not injected into this context")
    return ctx.registry


def _summary(spec: Any) -> dict[str, Any]:
    entry = spec.registry_entry()
    out = {key: entry[key] for key in SUMMARY_KEYS}
    reason = entry.get("availability_reason")
    if reason:
        out["availability_reason"] = reason
    return out


async def tools_search(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Rank tools by what the user asked, not by the order of a table."""
    registry = _registry(ctx)
    query = str(args.get("query") or "").strip()
    namespace = str(args.get("namespace") or "").strip()
    limit = int(args.get("limit") or 8)
    capabilities = set(ctx.capabilities)

    available = registry.available(capabilities)
    if namespace:
        available = [spec for spec in available if spec.namespace.startswith(namespace)]

    words = tokenize(query.replace("_", " "))
    scored: list[tuple[int, str, Any]] = []
    for spec in available:
        haystack = f"{spec.name.replace('.', ' ')} {spec.label} {spec.description}".lower()
        score = sum(3 if word in spec.name.lower() else 1 for word in words if word in haystack)
        if spec.groups and words & set(spec.groups):
            score += 3
        scored.append((score, spec.name, spec))
    scored.sort(key=lambda item: (-item[0], item[1]))

    # A zero-score result is still a result: the model asked "play music" and
    # there is no Spotify tool, so the honest answer is "nothing matches", not
    # the whole registry.
    matches = [spec for score, _, spec in scored if score > 0][:limit]
    return ToolResult(
        ok=True,
        data={
            "tools": [_summary(spec) for spec in matches],
            "total": len(matches),
            "revision": registry.revision(),
            "note": None
            if matches
            else "nothing in the registry matches that yet; the capability may not be configured",
        },
    )


async def tools_describe(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Full manifest entries, and the current turn may now call them."""
    registry = _registry(ctx)
    # A described tool is appended to the prompt by the orchestrator, so the gate
    # that decides what the model may be offered has to hold here too: a client
    # tool whose capability this device never declared, or an unavailable MCP
    # tool, would otherwise enter the prompt through the back door.
    offerable = {spec.name for spec in registry.available(set(ctx.capabilities))}
    names = args.get("names") or []
    entries: list[dict[str, Any]] = []
    missing: list[str] = []
    for name in names[:MAX_RESULTS]:
        spec = registry.resolve(str(name))
        if spec is None or spec.name not in offerable:
            missing.append(str(name))
            continue
        entries.append(spec.registry_entry())
        # The orchestrator appends these to tools_payload before the next model
        # round. Without that, the model reads a schema it cannot call.
        if spec.name not in ctx.discovered:
            ctx.discovered.append(spec.name)
    return ToolResult(
        ok=True,
        data={
            "tools": entries,
            "missing": missing,
            "total": len(entries),
            "revision": registry.revision(),
        },
    )


async def tools_availability(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    """Why something is not usable, in one sentence the model can say out loud."""
    registry = _registry(ctx)
    names = args.get("names") or []
    if not names:
        specs = registry.specs()
    else:
        specs = [spec for spec in (registry.resolve(str(n)) for n in names[:MAX_RESULTS]) if spec]
    return ToolResult(
        ok=True,
        data={
            "tools": [
                {
                    "name": spec.name,
                    "availability": spec.availability,
                    "availability_reason": spec.availability_reason,
                    "capability": spec.capability,
                    "ready_here": spec.capability is None
                    or spec.capability in set(ctx.capabilities),
                }
                for spec in specs
            ],
            "revision": registry.revision(),
        },
    )
