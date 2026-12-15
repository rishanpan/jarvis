"""The Server tab's backend: `/v1/admin/*`, owner only, audited, redacted.

Four rules this file exists to keep:

* **Owner only.** A principal needs the `admin` scope *and* its device id must be
  in `cfg().admin_devices`. The scope alone is not enough, so a token minted
  for the wrong device cannot open the tab even if a scope check were skipped.
* **No secret leaves.** The OpenRouter key is used server-side and only projected
  fields come back; logs are redacted before they are read into a string; no
  endpoint echoes a token, a key or a header.
* **Every write is audited** before the caller is told it worked, so "who changed
  the system prompt at 3 a.m." has an answer.
* **Cheap.** Health shells out to `systemctl` and reads `/proc`, both bounded by
  timeouts, and the whole router is rate-limited per device.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import time
from typing import Any, Callable, Optional

import httpx
from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query

from .auth import Principal
from .errors import ToolError
from .upstream import RateLimiter

PERSONA_MAX_CHARS = 20_000
LOG_LINES_MAX = 500
LOG_UNITS = {
    "jarvis-v6": "jarvis-v6.service",
    "caddy": "caddy.service",
    "searxng": "searxng.service",
}
MEMORY_KEY = re.compile(r"^[a-zA-Z0-9_.:-]{1,60}$")

# Anything that has ever been a credential on this box. Ordered so the longest
# match wins; the replacement keeps the shape readable ("sk-[redacted]") so a log
# line still makes sense after redaction.
_REDACTIONS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"sk-or-[A-Za-z0-9_\-]{6,}"), "sk-or-[redacted]"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{12,}"), "sk-[redacted]"),
    (re.compile(r"tvly-[A-Za-z0-9_\-]{6,}"), "tvly-[redacted]"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{8,}"), r"\1[redacted]"),
    (re.compile(r"(?i)((?:access_)?token=)[^&\s\"']{6,}"), r"\1[redacted]"),
    (re.compile(r"(?i)(ticket=)[^&\s\"']{6,}"), r"\1[redacted]"),
    (re.compile(r"(?i)(api[_-]?key[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9._\-]{6,}"), r"\1[redacted]"),
    (re.compile(r"(?i)(authorization\s*[:=]\s*)\S+"), r"\1[redacted]"),
)


def redact(text: str) -> str:
    for pattern, replacement in _REDACTIONS:
        text = pattern.sub(replacement, text)
    return text


def _run(cmd: list[str], timeout: float = 2.0) -> tuple[int, str]:
    """A bounded subprocess. Never raises: a missing binary is a status, not a 500."""
    try:
        done = subprocess.run(  # noqa: S603 - fixed argv, no shell
            cmd, capture_output=True, text=True, timeout=timeout, check=False
        )
        return done.returncode, (done.stdout or done.stderr or "").strip()
    except (OSError, subprocess.TimeoutExpired) as exc:
        return 127, f"{type(exc).__name__}: {exc}"[:200]


def _read(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except OSError:
        return ""


def _meminfo() -> dict[str, int]:
    values: dict[str, int] = {}
    for line in _read("/proc/meminfo").splitlines():
        name, _, rest = line.partition(":")
        parts = rest.split()
        if parts:
            try:
                values[name] = int(parts[0]) * 1024  # kB -> bytes
            except ValueError:
                continue
    return values


def _cpu_times() -> tuple[int, int]:
    fields = _read("/proc/stat").splitlines()[0].split()[1:]
    numbers = [int(value) for value in fields if value.isdigit()]
    idle = numbers[3] + (numbers[4] if len(numbers) > 4 else 0)
    return sum(numbers), idle


def _disk(path: str) -> dict[str, Any]:
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return {"ok": False}
    return {
        "ok": True,
        "total_gb": round(usage.total / 1e9, 1),
        "used_gb": round(usage.used / 1e9, 1),
        "free_gb": round(usage.free / 1e9, 1),
        "used_pct": round(100 * usage.used / usage.total, 1) if usage.total else None,
    }


def _cert(host: str, port: int = 443, timeout: float = 5.0) -> dict[str, Any]:
    """Certificate facts for a hostname, without a crypto dependency."""
    context = ssl.create_default_context()
    try:
        with socket.create_connection((host, port), timeout=timeout) as raw:
            with context.wrap_socket(raw, server_hostname=host) as tls:
                cert = tls.getpeercert() or {}
        not_after = cert.get("notAfter", "")
        expires = ssl.cert_time_to_seconds(not_after) if not_after else 0
        issuer = ", ".join(part for group in cert.get("issuer", ()) for (_, part) in group)
        return {
            "ok": True,
            "host": host,
            "expires": not_after,
            "days_left": int((expires - time.time()) // 86400) if expires else None,
            "issuer": issuer[:120],
            "subject": ", ".join(part for group in cert.get("subject", ()) for (_, part) in group)[:120],
        }
    except (OSError, ssl.SSLError, ValueError) as exc:
        return {"ok": False, "host": host, "error": f"{type(exc).__name__}: {exc}"[:160]}


async def _service(name: str) -> dict[str, Any]:
    code, active = await asyncio.to_thread(_run, ["systemctl", "is-active", name], 2.0)
    _, restarts = await asyncio.to_thread(
        _run, ["systemctl", "show", name, "-p", "NRestarts", "--value"], 2.0
    )
    return {
        "unit": name,
        "active": active == "active",
        "state": active[:40],
        "n_restarts": int(restarts) if restarts.isdigit() else None,
    }


def _searxng(settings: Any) -> dict[str, Any]:
    url = settings.searxng_url.rstrip("/")
    started = time.monotonic()
    try:
        with httpx.Client(timeout=2.5) as client:
            response = client.get(url + "/")
        return {
            "ok": response.status_code < 500,
            "url": url,
            "http": response.status_code,
            "ms": int((time.monotonic() - started) * 1000),
        }
    except httpx.HTTPError as exc:
        return {"ok": False, "url": url, "error": type(exc).__name__, "ms": None}


def _tavily_configured(settings: Any) -> bool:
    return settings.tavily_key is not None


def _tavily_reachable() -> dict[str, Any]:
    """Any HTTP answer means the host is reachable; we never send the key here."""
    started = time.monotonic()
    try:
        with httpx.Client(timeout=3.0) as client:
            response = client.post("https://api.tavily.com/search", json={"query": ""})
        return {
            "ok": response.status_code in (400, 401, 403, 405, 422),
            "http": response.status_code,
            "ms": int((time.monotonic() - started) * 1000),
        }
    except httpx.HTTPError as exc:
        return {"ok": False, "error": type(exc).__name__, "ms": None}


def _safe_key_projection(payload: dict[str, Any]) -> dict[str, Any]:
    """What the Server tab may see about the OpenRouter key. Signed spend only."""
    data = payload.get("data") if isinstance(payload.get("data"), dict) else payload
    out: dict[str, Any] = {}
    for name in (
        "label",
        "limit",
        "limit_remaining",
        "limit_reset",
        "usage",
        "usage_daily",
        "usage_weekly",
        "usage_monthly",
        "is_free_tier",
        "rate_limit",
    ):
        value = data.get(name)
        if isinstance(value, (int, float, str)) or value is None:
            out[name] = value
    # Anything that could carry the key itself is dropped by construction: only
    # the names above are copied, never the whole payload.
    return out


def build_admin_router(
    state: Any,
    require: Callable[..., Any],
    device_session: Callable[[str], str],
) -> APIRouter:
    db = state.db

    def cfg() -> Any:
        """Read the live settings object, not the one captured at import: the
        key, the host list and the budget can be swapped without a rebuild."""
        return state.settings

    router = APIRouter(prefix="/v1/admin", tags=["admin"])
    read_limit = RateLimiter(rate=max(1, cfg().admin_rate_per_min) / 60.0, burst=cfg().admin_rate_per_min)
    write_limit = RateLimiter(rate=max(1, cfg().admin_write_per_min) / 60.0, burst=cfg().admin_write_per_min)

    def owner(authorization: Optional[str] = Header(default=None)) -> Principal:
        principal = require("admin")(authorization)
        if principal.device_id not in cfg().admin_devices:
            raise HTTPException(status_code=403, detail="this device is not the owner")
        if not read_limit.allow(principal.device_id):
            raise HTTPException(status_code=429, detail="slow down")
        return principal

    def owner_write(authorization: Optional[str] = Header(default=None)) -> Principal:
        principal = owner(authorization)
        if not write_limit.allow(principal.device_id):
            raise HTTPException(status_code=429, detail="slow down")
        return principal

    def audit(principal: Principal, action: str, target: str = "", detail: str = "") -> None:
        db.audit(principal.device_id, action, target, redact(detail))

    @router.get("/me")
    async def me(principal: Principal = Depends(owner)) -> dict[str, Any]:
        """What the Server tab asks first: am I the owner, and on what build."""
        return {
            "device_id": principal.device_id,
            "scopes": principal.scopes.split(),
            "owner": True,
            "build": "7.2.0",
        }

    # ------------------------------------------------------------------ usage
    @router.get("/usage")
    async def usage(principal: Principal = Depends(owner)) -> dict[str, Any]:
        from .db import budget_window_start, local_midnight

        now = time.time()
        window = budget_window_start(now)
        day = local_midnight(now)

        def totals(since: float) -> dict[str, Any]:
            row = db.usage_since(since)
            return {
                "since": int(since),
                "usd": round(float(row["usd"]), 6),
                "calls": int(row["calls"]),
                "input_tokens": int(row["input_tokens"]),
                "output_tokens": int(row["output_tokens"]),
                "characters": int(row["characters"]),
            }

        budget = float(cfg().monthly_budget_usd)
        month = totals(window)
        return {
            "now": int(now),
            "budget_usd": budget,
            "remaining_usd": max(0.0, round(budget - month["usd"], 6)),
            "today": totals(day),
            "month": month,
            "by_kind": [
                {"kind": row["name"], "calls": int(row["calls"]), "usd": round(float(row["usd"]), 6)}
                for row in db.usage_by(window, "kind")
            ],
            "by_day": db.usage_by_day(14),
            "top_tools": [
                {
                    "name": row["name"],
                    "calls": int(row["calls"]),
                    "ok": int(row["ok_calls"]),
                    "avg_ms": int(row["ms"] / row["calls"]) if row["calls"] else 0,
                }
                for row in db.top_tools(day - 7 * 86400, limit=8)
            ],
            "models": [{"name": cfg().model, "usd": month["usd"]}],
        }

    @router.get("/usage/openrouter")
    async def usage_openrouter(principal: Principal = Depends(owner)) -> dict[str, Any]:
        """Credit and usage of the server's own key, fetched server-side.

        The key goes out in a header to openrouter.ai and never comes back: the
        response is a projection of nine fields, and an upstream error is reported
        by status code, not by echoing the request.
        """
        if not cfg().has_key:
            return {"ok": False, "configured": False, "reason": "no key on the server"}
        try:
            async with httpx.AsyncClient(timeout=8.0) as client:
                response = await client.get(
                    f"{cfg().openrouter_base.rstrip('/')}/key",
                    headers={"Authorization": f"Bearer {cfg().api_key}"},
                )
        except httpx.HTTPError as exc:
            return {"ok": False, "configured": True, "error": type(exc).__name__}
        if response.status_code != 200:
            return {"ok": False, "configured": True, "http": response.status_code}
        try:
            payload = response.json()
        except ValueError:
            return {"ok": False, "configured": True, "error": "bad json"}
        return {"ok": True, "configured": True, **_safe_key_projection(payload)}

    # ----------------------------------------------------------------- health
    @router.get("/health")
    async def health(principal: Principal = Depends(owner)) -> dict[str, Any]:
        total_a, idle_a = _cpu_times()
        await asyncio.sleep(0.15)
        total_b, idle_b = _cpu_times()
        delta_total = max(1, total_b - total_a)
        cpu_pct = round(100 * (1 - (idle_b - idle_a) / delta_total), 1)
        mem = _meminfo()
        mem_total = mem.get("MemTotal", 0)
        mem_available = mem.get("MemAvailable", 0)
        uptime = 0.0
        try:
            uptime = float(_read("/proc/uptime").split()[0])
        except (IndexError, ValueError):
            pass

        services, certs = await asyncio.gather(
            asyncio.gather(*(_service(unit) for unit in cfg().service_units)),
            asyncio.gather(*(asyncio.to_thread(_cert, host) for host in cfg().public_hosts)),
        )
        searxng = await asyncio.to_thread(_searxng, cfg())
        tavily = await asyncio.to_thread(_tavily_reachable)
        return {
            "now": int(time.time()),
            "host": socket.gethostname(),
            "uptime_s": int(uptime),
            "load": [round(value, 2) for value in os.getloadavg()] if hasattr(os, "getloadavg") else [],
            "cpu": {"count": os.cpu_count(), "used_pct": cpu_pct},
            "memory": {
                "total_mb": round(mem_total / 1048576),
                "available_mb": round(mem_available / 1048576),
                "used_pct": round(100 * (mem_total - mem_available) / mem_total, 1) if mem_total else None,
            },
            "disk": {"data": _disk(str(cfg().data_dir)), "root": _disk("/")},
            "services": list(services),
            "certs": list(certs),
            "searxng": searxng,
            "tavily": {"configured": _tavily_configured(cfg()), **tavily},
            "build": "7.2.0",
        }

    # ------------------------------------------------------------------- logs
    @router.get("/logs")
    async def logs(
        unit: str = Query(default="jarvis-v6"),
        lines: int = Query(default=200, ge=1, le=LOG_LINES_MAX),
        principal: Principal = Depends(owner),
    ) -> dict[str, Any]:
        target = LOG_UNITS.get(unit)
        if target is None:
            raise HTTPException(
                status_code=400, detail={"code": "invalid_arguments", "message": f"unit must be one of {sorted(LOG_UNITS)}"}
            )
        code, output = await asyncio.to_thread(
            _run, ["journalctl", "-u", target, "-n", str(lines), "--no-pager", "-o", "short-iso"], 5.0
        )
        if code in (126, 127) or "insufficient permissions" in output.lower():
            raise HTTPException(
                status_code=503,
                detail={"code": "not_configured", "message": "this service user cannot read the journal"},
            )
        return {
            "unit": unit,
            "lines": lines,
            "text": redact(output)[-120_000:],
            "redacted": True,
        }

    # ----------------------------------------------------------------- persona
    @router.get("/persona")
    async def persona_get(principal: Principal = Depends(owner)) -> dict[str, Any]:
        current = db.persona_current()
        versions = [dict(row) for row in db.persona_versions(20)]
        return {
            "text": current or "",
            "custom": current is not None,
            "chars": len(current or ""),
            "max_chars": PERSONA_MAX_CHARS,
            "versions": versions,
        }

    @router.put("/persona")
    async def persona_put(
        payload: dict[str, Any] = Body(...),
        principal: Principal = Depends(owner_write),
    ) -> dict[str, Any]:
        text = str(payload.get("text") or "").strip()
        note = str(payload.get("note") or "")[:200]
        if not text:
            raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "the prompt cannot be empty"})
        if len(text) > PERSONA_MAX_CHARS:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_arguments", "message": f"the prompt is longer than {PERSONA_MAX_CHARS} characters"},
            )
        version_id = db.persona_save(text, principal.device_id, note)
        audit(principal, "persona.put", "persona", f"version {version_id}, {len(text)} chars")
        return {"ok": True, "version_id": version_id, "chars": len(text), "versions": len(db.persona_versions(20))}

    @router.get("/persona/versions")
    async def persona_versions(principal: Principal = Depends(owner)) -> dict[str, Any]:
        return {"versions": [dict(row) for row in db.persona_versions(20)]}

    @router.post("/persona/revert")
    async def persona_revert(
        payload: dict[str, Any] = Body(...),
        principal: Principal = Depends(owner_write),
    ) -> dict[str, Any]:
        raw = payload.get("version_id", payload.get("id"))
        try:
            version_id = int(raw)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "version_id must be a number"}) from None
        row = db.persona_version(version_id)
        if row is None:
            raise HTTPException(status_code=404, detail={"code": "not_supported", "message": "no such version"})
        new_id = db.persona_save(row["text"], principal.device_id, f"revert of {version_id}")
        audit(principal, "persona.revert", f"version {version_id}", f"new version {new_id}")
        return {"ok": True, "version_id": new_id, "reverted_from": version_id, "chars": len(row["text"])}

    # --------------------------------------------------------------- memories
    def memory_row(row: Any) -> dict[str, Any]:
        return {
            "id": int(row["id"]),
            "key": row["key"],
            "value": row["value"],
            "confidence": float(row["confidence"]),
            "pinned": bool(row["pinned"]),
            "created": int(row["created"] or 0),
            "updated": int(row["updated"] or row["created"] or 0),
        }

    @router.get("/memories")
    async def memories(
        query: str = Query(default="", max_length=80),
        limit: int = Query(default=100, ge=1, le=200),
        principal: Principal = Depends(owner),
    ) -> dict[str, Any]:
        rows = db.search_facts(query, limit)
        return {"query": query, "count": len(rows), "memories": [memory_row(row) for row in rows]}

    @router.post("/memories")
    async def memory_create(
        payload: dict[str, Any] = Body(...),
        principal: Principal = Depends(owner_write),
    ) -> dict[str, Any]:
        key = str(payload.get("key") or "").strip()
        value = str(payload.get("value") or "").strip()
        confidence = float(payload.get("confidence") or 0.9)
        pinned = bool(payload.get("pinned"))
        if not MEMORY_KEY.match(key):
            raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "key must be 1-60 characters of letters, digits, dot, dash, underscore or colon"})
        if not value or len(value) > 2000:
            raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "value must be 1-2000 characters"})
        if not 0.0 <= confidence <= 1.0:
            raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "confidence must be between 0 and 1"})
        if db.get_fact(key) is not None:
            raise HTTPException(status_code=409, detail={"code": "conflict", "message": f"{key} already exists; edit it instead"})
        fact_id = db.create_fact(key, value, confidence, pinned, source_turn=f"admin:{principal.device_id}")
        audit(principal, "memory.create", key, f"id {fact_id}, pinned {pinned}")
        return {"ok": True, "memory": memory_row(db.fact_by_id(fact_id))}

    @router.patch("/memories/{fact_id}")
    async def memory_update(
        fact_id: int,
        payload: dict[str, Any] = Body(...),
        principal: Principal = Depends(owner_write),
    ) -> dict[str, Any]:
        row = db.fact_by_id(fact_id)
        if row is None:
            raise HTTPException(status_code=404, detail={"code": "not_supported", "message": "no such memory"})
        fields: dict[str, Any] = {}
        if "value" in payload:
            value = str(payload["value"] or "").strip()
            if not value or len(value) > 2000:
                raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "value must be 1-2000 characters"})
            fields["value"] = value
        if "key" in payload:
            key = str(payload["key"] or "").strip()
            if not MEMORY_KEY.match(key):
                raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "key must be 1-60 characters of letters, digits, dot, dash, underscore or colon"})
            clash = db.get_fact(key)
            if clash is not None and int(clash["id"]) != fact_id:
                raise HTTPException(status_code=409, detail={"code": "conflict", "message": f"{key} already exists"})
            fields["key"] = key
        if "confidence" in payload:
            confidence = float(payload["confidence"])
            if not 0.0 <= confidence <= 1.0:
                raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "confidence must be between 0 and 1"})
            fields["confidence"] = confidence
        if "pinned" in payload:
            fields["pinned"] = bool(payload["pinned"])
        if not fields:
            raise HTTPException(status_code=400, detail={"code": "invalid_arguments", "message": "nothing to change"})
        db.update_fact(fact_id, **fields)
        audit(principal, "memory.update", str(fact_id), json.dumps({k: str(v)[:60] for k, v in fields.items()}))
        return {"ok": True, "memory": memory_row(db.fact_by_id(fact_id))}

    @router.delete("/memories/{fact_id}")
    async def memory_delete(
        fact_id: int,
        principal: Principal = Depends(owner_write),
    ) -> dict[str, Any]:
        row = db.fact_by_id(fact_id)
        if row is None:
            raise HTTPException(status_code=404, detail={"code": "not_supported", "message": "no such memory"})
        db.delete_fact_by_id(fact_id)
        audit(principal, "memory.delete", row["key"], f"id {fact_id}")
        return {"ok": True, "deleted": fact_id}

    @router.post("/memories/{fact_id}/pin")
    async def memory_pin(
        fact_id: int,
        payload: dict[str, Any] = Body(default={}),
        principal: Principal = Depends(owner_write),
    ) -> dict[str, Any]:
        row = db.fact_by_id(fact_id)
        if row is None:
            raise HTTPException(status_code=404, detail={"code": "not_supported", "message": "no such memory"})
        pinned = bool(payload.get("pinned", not bool(row["pinned"])))
        db.update_fact(fact_id, pinned=pinned)
        audit(principal, "memory.pin", row["key"], f"pinned {pinned}")
        return {"ok": True, "memory": memory_row(db.fact_by_id(fact_id))}

    # ------------------------------------------------- test harness only (8.2)
    @router.post("/test/reset")
    async def test_reset(
        payload: dict[str, Any] = Body(...),
        principal: Principal = Depends(owner_write),
    ) -> dict[str, Any]:
        """Per-run cleanup for the 100-row battery, so B2-018 can own its store.

        Scoped on purpose: only rows created at or after `since` are removed, so a
        run cleans up what the run itself wrote and cannot wipe tasks that were
        already there. The caller must name the scope and the exact confirmation
        phrase, and the deletion is audited with the titles it removed.
        """
        scope = str(payload.get("scope") or "")
        if scope != "tasks":
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_arguments", "message": "scope must be 'tasks'"},
            )
        if payload.get("confirm") != "reset-test-tasks":
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_arguments", "message": "confirm must be 'reset-test-tasks'"},
            )
        try:
            since = float(payload.get("since"))
        except (TypeError, ValueError):
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_arguments", "message": "since must be a unix timestamp"},
            )
        now = time.time()
        if since > now + 60:
            raise HTTPException(
                status_code=400,
                detail={"code": "invalid_arguments", "message": "since is in the future"},
            )
        if since < now - 7 * 86400:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "invalid_arguments",
                    "message": "since is older than 7 days; a test reset must be scoped to its run",
                },
            )
        removed = db.delete_tasks_since(since)
        titles = [str(row["title"]) for row in removed]
        audit(
            principal,
            "test.reset",
            scope,
            f"since {since:.0f}, removed {len(titles)}: " + ", ".join(titles[:10]),
        )
        return {"ok": True, "scope": scope, "since": since, "deleted": len(titles), "titles": titles}

    # ------------------------------------------------------------------ audit
    @router.get("/audit")
    async def audit_tail(
        limit: int = Query(default=50, ge=1, le=200),
        principal: Principal = Depends(owner),
    ) -> dict[str, Any]:
        return {
            "entries": [
                {
                    "id": int(row["id"]),
                    "ts": int(row["ts"]),
                    "device_id": row["device_id"],
                    "action": row["action"],
                    "target": row["target"],
                    "detail": row["detail"],
                }
                for row in db.audit_tail(limit)
            ]
        }

    return router
