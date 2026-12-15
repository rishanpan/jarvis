"""Tool registry types, a small JSON-Schema validator, and the call envelope.

Section F's rules are enforced here rather than remembered per tool:

* validate before executing, never coerce (`"50"` is rejected, not fixed);
* strings cap at 200 chars, arrays at 50 items;
* no tool raises — every failure becomes `ToolResult(ok=False, error=...)`;
* a side-effecting tool cannot be registered without an idempotency path.
"""

from __future__ import annotations

import asyncio
import hashlib
import re
import json
import time
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Optional

from ..db import Database
from ..errors import ToolError
from ..upstream import Upstream

MAX_STRING = 200
MAX_ARRAY = 50


def tokenize(text: str, minimum: int = 2) -> set[str]:
    """Words for routing and discovery, from any alphabet.

    `[a-z0-9]+`, which the first V8.1 router used, dropped "München", "café" and
    every non-English sentence to an empty set, where every tool scored zero.
    """
    words = re.findall(r"[^\W_]+", (text or "").lower(), re.UNICODE)
    return {word for word in words if len(word) >= minimum}


class SchemaError(ValueError):
    """Raised by the validator; turned into a typed tool error by the registry."""


def validate(schema: dict[str, Any], value: Any, path: str = "args") -> list[str]:
    """Return a list of human-readable problems. Empty means valid."""
    problems: list[str] = []
    kind = schema.get("type")

    def type_ok(expected: str, item: Any) -> bool:
        if expected == "object":
            return isinstance(item, dict)
        if expected == "array":
            return isinstance(item, list)
        if expected == "string":
            return isinstance(item, str)
        if expected == "integer":
            return isinstance(item, int) and not isinstance(item, bool)
        if expected == "number":
            return isinstance(item, (int, float)) and not isinstance(item, bool)
        if expected == "boolean":
            return isinstance(item, bool)
        if expected == "null":
            return item is None
        return True

    if kind and not type_ok(kind, value):
        problems.append(f"{path} must be {kind}")
        return problems

    if "enum" in schema and value not in schema["enum"]:
        problems.append(f"{path} must be one of {schema['enum']}")
    if kind == "string" and isinstance(value, str):
        limit = min(int(schema.get("maxLength", MAX_STRING)), MAX_STRING)
        if len(value) > limit:
            problems.append(f"{path} is longer than {limit} characters")
    if kind in {"integer", "number"} and isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            problems.append(f"{path} must be at least {schema['minimum']}")
        if "maximum" in schema and value > schema["maximum"]:
            problems.append(f"{path} must be at most {schema['maximum']}")
    if kind == "array" and isinstance(value, list):
        limit = min(int(schema.get("maxItems", MAX_ARRAY)), MAX_ARRAY)
        if len(value) > limit:
            problems.append(f"{path} has more than {limit} items")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                problems.extend(validate(item_schema, item, f"{path}[{index}]"))
    if kind == "object" and isinstance(value, dict):
        props = schema.get("properties") or {}
        for name in schema.get("required") or []:
            if name not in value:
                problems.append(f"{path}.{name} is required")
        if schema.get("additionalProperties") is False:
            for name in value:
                if name not in props:
                    allowed = ", ".join(sorted(props)) or "none"
                    problems.append(f"{path}.{name} is not a known field (known: {allowed})")
        for name, sub in props.items():
            if name in value:
                problems.extend(validate(sub, value[name], f"{path}.{name}"))
    return problems


@dataclass
class ToolContext:
    """Everything a tool may touch. No globals, so tests build one by hand."""

    db: Database
    upstream: Upstream
    device_id: str
    session_id: str
    turn_id: str
    capabilities: set[str] = field(default_factory=set)
    client_call: Optional[Callable[[str, dict, int], Awaitable[dict]]] = None
    timers: Any = None  # TimerService, injected by the app so tools stay testable
    now: Callable[[], float] = time.time
    # Per-turn tool counters (searches, vision calls) so a paid tool cannot loop.
    counters: dict[str, int] = field(default_factory=dict)
    # v8.1 (F05): discovery reads the registry and records what it loaded, so
    # the orchestrator can add those schemas to the next model round instead of
    # handing the model a schema it is not allowed to call.
    registry: Any = None  # Registry, injected by the app
    discovered: list[str] = field(default_factory=list)
    # v8.2: providers report their own credential state, which lives in Settings.
    # Defaulted to None so a test context built by hand still constructs.
    settings: Any = None

    def has_capability(self, name: str) -> bool:
        return name in self.capabilities


@dataclass
class ToolResult:
    ok: bool
    data: dict[str, Any] = field(default_factory=dict)
    error: Optional[ToolError] = None
    stale: bool = False
    age_s: Optional[float] = None
    cached: bool = False
    ms: int = 0

    def as_payload(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"ok": self.ok}
        if self.ok:
            payload["data"] = self.data
            if self.stale:
                payload["stale"] = True
                payload["age_s"] = self.age_s
        else:
            payload["error"] = (self.error or ToolError("internal", "Something went wrong.")).as_payload()
        return payload

    def for_model(self) -> dict[str, Any]:
        """What the model reads: the payload, plus the stale flag as a sentence."""
        payload = self.as_payload()
        if self.ok and self.stale and self.age_s is not None:
            payload["note"] = f"last good reading from {int(self.age_s)} seconds ago"
        return payload

    @classmethod
    def fail(cls, error: ToolError, ms: int = 0) -> "ToolResult":
        return cls(ok=False, error=error, ms=ms)


Handler = Callable[[dict[str, Any], ToolContext], Awaitable[ToolResult]]


@dataclass
class ToolSpec:
    name: str
    description: str
    handler: Handler
    class_: str = "server"  # "server" | "client"
    scopes: tuple[str, ...] = ()
    side_effecting: bool = False
    input_schema: dict[str, Any] = field(default_factory=lambda: {"type": "object", "properties": {}})
    output_schema: dict[str, Any] = field(default_factory=dict)
    cache_ttl_s: float = 0.0
    timeout_s: float = 6.0
    idempotent: bool = False
    capability: Optional[str] = None  # required client capability for delegated tools
    # W40: a tool that needs a device capability but RUNS here (vision.screen asks
    # the device for one frame, then reads it on the server). The client must be
    # offered it only when it has the capability, but it never executes it, so the
    # turn log used to hide the model's call and show only the frame request.
    runs_on_server: bool = False
    speech: str = ""  # one-line spoken fallback used by the orchestrator

    # ------------------------------------------------------ v8.1 manifest v2
    # Additive: every field below has a default that describes today's builtin
    # tools, so a handler that never mentions them is still a valid entry.
    # The schema is docs/contracts/tool-manifest.v2.schema.json.
    tool_version: str = "1.0.0"  # semver of this tool's own contract
    title: str = ""  # short human label; falls back to a readable name
    risk: str = ""  # "" means derive: side_effecting -> control, else read
    availability: str = "ready"
    availability_reason: Optional[str] = None
    source: str = "builtin"  # builtin | mcp:<server>
    groups: tuple[str, ...] = ()  # routing hints, replaces the keyword table
    destructive: bool = False  # needs an approval card before it runs

    @property
    def namespace(self) -> str:
        """`drive.list` -> `drive`; `mcp.serena.search` -> `mcp.serena`."""
        head, _, tail = self.name.partition(".")
        if head == "mcp" and tail:
            return "mcp." + tail.partition(".")[0]
        return head

    @property
    def wire_name(self) -> str:
        return self.name.replace(".", "_")

    @property
    def effective_risk(self) -> str:
        if self.risk:
            return self.risk
        if self.destructive:
            return "destructive"
        return "control" if self.side_effecting else "read"

    @property
    def label(self) -> str:
        if self.title:
            return self.title
        return self.name.replace("_", " ").replace(".", " ")

    def registry_entry(self) -> dict[str, Any]:
        """The public view for `GET /v1/tools` — one source for both SDKs.

        V8.1 adds the manifest-v2 fields. The v1 keys keep their names and
        meaning so no client has to change to keep working.
        """
        return {
            "name": self.name,
            "description": self.description,
            "class": self.class_,
            "scopes": list(self.scopes),
            "side_effecting": self.side_effecting,
            "input": self.input_schema,
            "output": self.output_schema,
            "timeout_s": self.timeout_s,
            "cache_ttl_s": self.cache_ttl_s,
            "capability": self.capability,
            "runs_on_server": self.runs_on_server,
            # ------------------------------------------------ manifest v2
            "wire_name": self.wire_name,
            "namespace": self.namespace,
            "tool_version": self.tool_version,
            "title": self.label,
            "risk": self.effective_risk,
            "idempotent": self.idempotent,
            "availability": self.availability,
            "availability_reason": self.availability_reason,
            "source": self.source,
            "groups": list(self.groups),
        }

    def openai_schema(self) -> dict[str, Any]:
        """The subset the model sees. Short descriptions keep the prompt cheap."""
        return {
            "type": "function",
            "function": {
                "name": self.name.replace(".", "_"),
                "description": self.description,
                "parameters": self.input_schema,
            },
        }


def idempotency_key(turn_id: str, tool: str, args: dict[str, Any]) -> str:
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"))
    digest = hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]
    return f"{turn_id}:{tool}:{digest}"


class Registry:
    """Names -> specs, with validation, timeouts and the no-raise guarantee."""

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}
        self._by_wire_name: dict[str, str] = {}
        self._cache: dict[str, tuple[float, ToolResult]] = {}
        self.calls_this_turn = 0
        self.manifest_version = 2


    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            raise ValueError(f"duplicate tool {spec.name}")
        if spec.class_ not in {"server", "client"}:
            raise ValueError(f"{spec.name}: class must be server or client")
        if spec.class_ == "client" and not spec.capability:
            raise ValueError(f"{spec.name}: a client tool needs a capability")
        if spec.side_effecting and not spec.idempotent:
            raise ValueError(
                f"{spec.name}: side-effecting tools must be idempotent (v5 lesson: a timer restarted itself)"
            )
        if spec.input_schema.get("type") != "object":
            raise ValueError(f"{spec.name}: input schema must be an object")
        self._tools[spec.name] = spec
        # The model cannot be given "resistor.read" — OpenAI-style function
        # names allow [a-zA-Z0-9_-] only — so the schema sends "resistor_read"
        # and the model calls it back under that name. Without this mapping
        # every tool call from the model answered not_supported, which the
        # model then narrated as "the tool is down".
        self._by_wire_name[spec.name.replace(".", "_")] = spec.name

    def get(self, name: str) -> Optional[ToolSpec]:
        return self._tools.get(name)

    def resolve(self, name: str) -> Optional[ToolSpec]:
        """Accept either the registry name or the wire name the model was given."""
        return self._tools.get(name) or self._tools.get(self._by_wire_name.get(name, ""))

    def names(self) -> list[str]:
        return sorted(self._tools)

    def revision(self) -> str:
        """`sha256:12` over canonical name + tool_version.

        A client compares this instead of diffing the whole manifest, and a
        registry change (an MCP server connecting, a tool flipping to
        unconfigured) is visible without a full poll.
        """
        material = "\n".join(f"{s.name}@{s.tool_version}" for s in self.specs())
        return "sha256:" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:12]

    def specs(self) -> list[ToolSpec]:
        return [self._tools[n] for n in self.names()]

    def entries(self) -> list[dict[str, Any]]:
        return [s.registry_entry() for s in self.specs()]

    def available(self, capabilities: set[str]) -> list[ToolSpec]:
        """What may be offered to the model at all.

        A tool that is `unavailable` (a disconnected MCP server, a provider that
        is down) is not handed to the model: it would be a guarantee the runtime
        cannot keep. `unconfigured` and `blocked_by_policy` stay visible, because
        the right answer to "can you do X?" is a sentence naming what is missing.
        """
        out = []
        for spec in self.specs():
            if spec.class_ == "client" and spec.capability not in capabilities:
                continue
            if spec.availability == "unavailable":
                continue
            out.append(spec)
        return out

    def clear_cache(self) -> None:
        self._cache.clear()

    async def call(self, name: str, args: dict[str, Any], ctx: ToolContext) -> ToolResult:
        started = time.monotonic()
        spec = self.resolve(name)
        if spec is None:
            valid = ", ".join(self.names())
            return ToolResult.fail(
                ToolError("not_supported", f"There's no tool called {name}. I can use: {valid}."),
                _ms(started),
            )
        if not isinstance(args, dict):
            return ToolResult.fail(ToolError("invalid_arguments", "Tool arguments must be an object."), _ms(started))
        problems = validate(spec.input_schema, args)
        if problems:
            return ToolResult.fail(
                ToolError("invalid_arguments", "I couldn't use those arguments: " + "; ".join(problems[:3])),
                _ms(started),
            )
        if spec.class_ == "client" and not ctx.has_capability(spec.capability or ""):
            return ToolResult.fail(
                ToolError("client_unavailable", f"Your device hasn't offered {spec.name} this session."),
                _ms(started),
            )

        cache_key = f"{spec.name}:{json.dumps(args, sort_keys=True)}"
        if spec.cache_ttl_s > 0:
            hit = self._cache.get(cache_key)
            if hit and time.time() - hit[0] < spec.cache_ttl_s:
                cached = hit[1]
                return ToolResult(
                    ok=cached.ok,
                    data=dict(cached.data),
                    error=cached.error,
                    stale=cached.stale,
                    age_s=round(time.time() - hit[0], 1),
                    cached=True,
                    ms=_ms(started),
                )

        try:
            result = await asyncio.wait_for(spec.handler(args, ctx), timeout=spec.timeout_s)
        except asyncio.TimeoutError:
            result = ToolResult.fail(
                ToolError("timeout", f"{name} took longer than {spec.timeout_s:g} seconds."), _ms(started)
            )
        except ToolError as error:
            result = ToolResult.fail(error, _ms(started))
        except Exception as exc:  # noqa: BLE001 - the v5 lesson, enforced here
            result = ToolResult.fail(
                ToolError("internal", f"{name} failed unexpectedly ({type(exc).__name__})."), _ms(started)
            )
        result.ms = _ms(started)
        if spec.cache_ttl_s > 0 and result.ok:
            self._cache[cache_key] = (time.time(), result)
        return result


def _ms(started: float) -> int:
    return int((time.monotonic() - started) * 1000)
