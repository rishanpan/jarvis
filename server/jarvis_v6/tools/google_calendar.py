"""Google Calendar tools (F10/A17), shaped like `drive.py`.

Two clients, one interface: `MockCalendar` (deterministic, in-memory, used by
every test and by a demo instance that asked for it) and `GoogleCalendar` (REST
v3 with the same refresh-token exchange `GoogleDrive` uses). `client_for()`
picks one, and the switch is the presence of
`/opt/jarvis/secrets/google-calendar.json` — never a silent fallback to
invented events.

The rules this file exists to keep:

* a write returns the created/updated event, so "done" is a fact and not an ack;
* 401/403 is `permission_denied` and says re-consent is needed, because a
  revoked token is not an outage and retrying will not fix it;
* 429 carries `retry_after_s`; a dead network is `upstream_unavailable`;
* every event and every result carries `observed_at`;
* no event is ever made up. No credentials means `not_configured`.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo

import httpx

from ..config import Settings
from ..db import Database
from ..errors import ToolError
from .base import ToolContext, ToolResult

logger = logging.getLogger("jarvis.tools.google_calendar")

DEFAULT_CREDS = "/opt/jarvis/secrets/google-calendar.json"
DEFAULT_TIMEZONE = "Europe/Amsterdam"
MAX_EVENTS = 50
DEFAULT_DAYS = 7
DEFAULT_RETRY_AFTER = 60

CLIENT: Optional["CalendarClient"] = None


# ------------------------------------------------------------------- time help
def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or DEFAULT_TIMEZONE)
    except Exception:  # noqa: BLE001 - a bad zone name is not worth a crash
        return ZoneInfo(DEFAULT_TIMEZONE)


def parse_moment(text: str, zone_name: str = DEFAULT_TIMEZONE) -> datetime:
    """RFC3339 or a naive local stamp, in the event's own zone.

    `2026-12-07T09:00:00` has no offset, so it is only meaningful together with
    the timezone argument; attaching the zone here is what makes the round trip
    through Google preserve the wall clock Rishan said out loud.
    """
    raw = str(text or "").strip()
    if not raw:
        raise ToolError("invalid_arguments", "I need a start and an end for that event.")
    if len(raw) == 10 and raw[4] == "-" and raw[7] == "-":
        try:
            date = datetime.strptime(raw, "%Y-%m-%d")
        except ValueError as exc:
            raise ToolError("invalid_arguments", "That date isn't a real one.") from exc
        return date.replace(tzinfo=_zone(zone_name))
    candidate = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
    try:
        moment = datetime.fromisoformat(candidate)
    except ValueError as exc:
        raise ToolError("invalid_arguments", f"I couldn't read {raw[:40]} as a time.") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_zone(zone_name))
    return moment


def rfc3339(moment: datetime, zone_name: str = DEFAULT_TIMEZONE) -> str:
    """Always an offset, never a bare local stamp Google would re-interpret."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=_zone(zone_name))
    return moment.isoformat(timespec="seconds")


def _event_start(payload: dict[str, Any], zone_name: str) -> tuple[str, str]:
    """(RFC3339 with offset, timezone name) from Google's start/end object."""
    zone = str(payload.get("timeZone") or zone_name or DEFAULT_TIMEZONE)
    stamp = payload.get("dateTime")
    if stamp:
        try:
            moment = parse_moment(str(stamp), zone)
        except ToolError:
            return str(stamp), zone
        return rfc3339(moment, zone), zone
    day = payload.get("date")
    if day:
        try:
            moment = parse_moment(str(day), zone)
        except ToolError:
            return str(day), zone
        return rfc3339(moment, zone), zone
    return "", zone


# --------------------------------------------------------------------- models
@dataclass
class CalendarEvent:
    id: str
    summary: str
    start: str
    end: str
    timezone: str
    location: str = ""
    html_link: str = ""
    description: str = ""
    observed_at: float = 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "summary": self.summary,
            "start": self.start,
            "end": self.end,
            "timezone": self.timezone,
            "location": self.location,
            "htmlLink": self.html_link,
            "observed_at": int(self.observed_at or time.time()),
        }


class CalendarClient:
    """What both clients implement. Async because the real one is HTTP."""

    name = "calendar"

    async def list_events(self, time_min: str, time_max: str, limit: int) -> list[CalendarEvent]:
        raise NotImplementedError  # pragma: no cover - interface

    async def create_event(self, payload: dict[str, Any]) -> CalendarEvent:
        raise NotImplementedError  # pragma: no cover - interface

    async def update_event(self, event_id: str, payload: dict[str, Any]) -> CalendarEvent:
        raise NotImplementedError  # pragma: no cover - interface

    async def delete_event(self, event_id: str) -> str:
        raise NotImplementedError  # pragma: no cover - interface


# ----------------------------------------------------------------------- mock
class MockCalendar(CalendarClient):
    """Deterministic in-memory calendar: one seeded event, monotonic ids.

    It is reached only when a test injects it (`set_client`) or
    `JARVIS_CALENDAR_MOCK` is on, so no deployed instance can present invented
    events as Rishan's.
    """

    name = "mock"

    def __init__(self, db: Optional[Database] = None, seed: bool = True) -> None:
        self.db = db
        self.events: dict[str, CalendarEvent] = {}
        self._seq = 0
        if seed:
            zone = DEFAULT_TIMEZONE
            start = datetime(2026, 12, 8, 9, 0, tzinfo=_zone(zone))
            self._store(
                summary="Linear Circuits B lecture",
                start=start.isoformat(timespec="seconds"),
                end=(start + timedelta(hours=2)).isoformat(timespec="seconds"),
                timezone=zone,
                location="Delft, Hall C",
                description="Op-amps and feedback",
            )

    def _id(self) -> str:
        self._seq += 1
        return f"mkev-{self._seq:04d}"

    def _store(self, summary: str, start: str, end: str, timezone: str,
               location: str = "", description: str = "") -> CalendarEvent:
        event = CalendarEvent(
            id=self._id(),
            summary=summary,
            start=start,
            end=end,
            timezone=timezone,
            location=location,
            html_link=f"https://calendar.google.com/calendar/event?eid={self._seq:04d}",
            description=description,
            observed_at=time.time(),
        )
        self.events[event.id] = event
        return event

    async def list_events(self, time_min: str, time_max: str, limit: int) -> list[CalendarEvent]:
        low = parse_moment(time_min)
        high = parse_moment(time_max)
        chosen = [
            event for event in self.events.values()
            if low <= parse_moment(event.start) <= high
        ]
        chosen.sort(key=lambda event: event.start)
        for event in chosen:
            event.observed_at = time.time()
        return chosen[:limit]

    async def create_event(self, payload: dict[str, Any]) -> CalendarEvent:
        start = payload.get("start") or {}
        end = payload.get("end") or {}
        zone = str(payload.get("timezone") or payload.get("timeZone") or DEFAULT_TIMEZONE)
        start_at = parse_moment(start.get("dateTime") or start.get("date") or "", zone)
        end_at = parse_moment(end.get("dateTime") or end.get("date") or "", zone)
        if end_at <= start_at:
            raise ToolError("invalid_arguments", "That event ends before it starts.")
        return self._store(
            summary=str(payload.get("summary") or ""),
            start=rfc3339(start_at, zone),
            end=rfc3339(end_at, zone),
            timezone=zone,
            location=str(payload.get("location") or ""),
            description=str(payload.get("description") or ""),
        )

    async def update_event(self, event_id: str, payload: dict[str, Any]) -> CalendarEvent:
        event = self.events.get(event_id)
        if event is None:
            raise ToolError("invalid_arguments", "There's no event with that id on the calendar.")
        zone = str(payload.get("timezone") or payload.get("timeZone") or event.timezone)
        if "start" in payload:
            spot = payload["start"] or {}
            event.start = rfc3339(parse_moment(spot.get("dateTime") or spot.get("date") or "", zone), zone)
        if "end" in payload:
            spot = payload["end"] or {}
            event.end = rfc3339(parse_moment(spot.get("dateTime") or spot.get("date") or "", zone), zone)
        if parse_moment(event.end) <= parse_moment(event.start):
            raise ToolError("invalid_arguments", "That event ends before it starts.")
        if payload.get("summary"):
            event.summary = str(payload["summary"])
        if "location" in payload:
            event.location = str(payload.get("location") or "")
        if "description" in payload:
            event.description = str(payload.get("description") or "")
        event.timezone = zone
        event.observed_at = time.time()
        return event

    async def delete_event(self, event_id: str) -> str:
        if event_id not in self.events:
            raise ToolError("invalid_arguments", "There's no event with that id on the calendar.")
        del self.events[event_id]
        return event_id


# -------------------------------------------------------------------- google
class GoogleCalendar(CalendarClient):
    """REST v3 client with a cached access token and honest failure mapping."""

    name = "google"
    TOKEN_URL = "https://oauth2.googleapis.com/token"
    API = "https://www.googleapis.com/calendar/v3"

    def __init__(self, creds: dict[str, str], client: Optional[httpx.AsyncClient] = None) -> None:
        self.creds = creds
        self.client = client
        self.calendar_id = str(creds.get("calendar_id") or "primary")
        self._token: Optional[str] = None
        self._token_expiry = 0.0

    async def _http(self) -> httpx.AsyncClient:
        if self.client is None:
            self.client = httpx.AsyncClient(timeout=15.0)
        return self.client

    async def _access_token(self) -> str:
        if self._token and time.time() < self._token_expiry - 60:
            return self._token
        http = await self._http()
        try:
            response = await http.post(
                self.TOKEN_URL,
                data={
                    "client_id": self.creds.get("client_id", ""),
                    "client_secret": self.creds.get("client_secret", ""),
                    "refresh_token": self.creds.get("refresh_token", ""),
                    "grant_type": "refresh_token",
                },
            )
        except httpx.HTTPError as exc:
            raise ToolError(
                "upstream_unavailable", "Google's sign-in server isn't answering right now.", safe_to_retry=True
            ) from exc
        if response.status_code in (400, 401):
            raise ToolError(
                "permission_denied",
                "Google Calendar refused the saved sign-in, so re-consent is needed: reconnect Calendar in the app.",
            )
        if response.status_code >= 400:
            raise ToolError(
                "upstream_unavailable", "Google's sign-in server refused the refresh just now.", safe_to_retry=True
            )
        payload = response.json()
        token = payload.get("access_token")
        if not token:
            raise ToolError("permission_denied", "Google Calendar returned no access token; re-consent is needed.")
        self._token = token
        self._token_expiry = time.time() + float(payload.get("expires_in") or 3600)
        return token

    async def _request(self, method: str, url: str, label: str = "Google Calendar", **kwargs: Any) -> httpx.Response:
        token = await self._access_token()
        http = await self._http()
        headers = {"Authorization": f"Bearer {token}", **kwargs.pop("headers", {})}
        try:
            response = await http.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise ToolError(
                "upstream_unavailable", f"{label} isn't answering right now.", safe_to_retry=True
            ) from exc
        if response.status_code in (401, 403):
            detail = _detail(response)
            raise ToolError(
                "permission_denied",
                f"{label} refused the saved sign-in"
                + (f" ({detail})" if detail else "")
                + ", so re-consent is needed: reconnect it in the app.",
            )
        if response.status_code == 429:
            retry_after = _retry_after(response)
            raise ToolError(
                "upstream_rate_limited",
                f"{label} is rate limiting right now, so I'll wait {retry_after} seconds.",
                retry_after_s=retry_after,
                safe_to_retry=True,
            )
        if response.status_code == 404:
            raise ToolError("invalid_arguments", "That event isn't on the calendar any more.")
        if response.status_code >= 400:
            detail = _detail(response)
            raise ToolError(
                "upstream_unavailable",
                f"{label} answered {response.status_code}{': ' + detail if detail else ''}.",
                safe_to_retry=response.status_code >= 500,
            )
        return response

    async def list_events(self, time_min: str, time_max: str, limit: int) -> list[CalendarEvent]:
        response = await self._request(
            "GET",
            f"{self.API}/calendars/{self.calendar_id}/events",
            params={
                "timeMin": time_min,
                "timeMax": time_max,
                "singleEvents": "true",
                "orderBy": "startTime",
                "maxResults": min(int(limit), MAX_EVENTS),
                "timeZone": DEFAULT_TIMEZONE,
            },
        )
        payload = response.json() if response.content else {}
        return [_event_from_json(item) for item in payload.get("items") or []]

    async def create_event(self, payload: dict[str, Any]) -> CalendarEvent:
        response = await self._request(
            "POST", f"{self.API}/calendars/{self.calendar_id}/events", json=payload
        )
        return _event_from_json(response.json())

    async def update_event(self, event_id: str, payload: dict[str, Any]) -> CalendarEvent:
        response = await self._request(
            "PATCH", f"{self.API}/calendars/{self.calendar_id}/events/{event_id}", json=payload
        )
        return _event_from_json(response.json())

    async def delete_event(self, event_id: str) -> str:
        await self._request(
            "DELETE", f"{self.API}/calendars/{self.calendar_id}/events/{event_id}"
        )
        return event_id


def _detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
    except Exception:  # noqa: BLE001 - a non-JSON body is not worth a branch
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    if isinstance(error, dict):
        return str(error.get("message") or "")[:120]
    if isinstance(error, str):
        return error[:120]
    return ""


def _retry_after(response: httpx.Response) -> int:
    raw = response.headers.get("Retry-After") or response.headers.get("retry-after") or ""
    try:
        return max(1, int(float(raw)))
    except (TypeError, ValueError):
        return DEFAULT_RETRY_AFTER


def _event_from_json(payload: dict[str, Any]) -> CalendarEvent:
    start, zone = _event_start(payload.get("start") or {}, DEFAULT_TIMEZONE)
    end, _ = _event_start(payload.get("end") or {}, zone)
    return CalendarEvent(
        id=str(payload.get("id") or ""),
        summary=str(payload.get("summary") or ""),
        start=start,
        end=end,
        timezone=zone,
        location=str(payload.get("location") or ""),
        html_link=str(payload.get("htmlLink") or ""),
        description=str(payload.get("description") or ""),
        observed_at=time.time(),
    )


# ------------------------------------------------------------------ selection
class DisconnectedCalendar(CalendarClient):
    """No credentials: every call says so, in words."""

    name = "disconnected"

    def _refuse(self) -> ToolError:
        return ToolError(
            "not_configured",
            "Google Calendar isn't connected yet. Rishan connects it from the app once, and then I can read and add events.",
        )

    async def list_events(self, time_min: str, time_max: str, limit: int) -> list[CalendarEvent]:
        raise self._refuse()

    async def create_event(self, payload: dict[str, Any]) -> CalendarEvent:
        raise self._refuse()

    async def update_event(self, event_id: str, payload: dict[str, Any]) -> CalendarEvent:
        raise self._refuse()

    async def delete_event(self, event_id: str) -> str:
        raise self._refuse()


def _creds_path(settings: Settings):
    return getattr(settings, "calendar_creds_file", None) or DEFAULT_CREDS


def client_for(settings: Settings, db: Optional[Database] = None) -> CalendarClient:
    """Real Calendar when the credentials file exists, otherwise disconnected."""
    global CLIENT
    if CLIENT is not None:
        return CLIENT
    path = _creds_path(settings)
    creds: dict[str, str] = {}
    try:
        from pathlib import Path

        creds = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        creds = {}
    if creds.get("refresh_token") and creds.get("client_id"):
        CLIENT = GoogleCalendar(creds)
        logger.info("calendar: using the real Google client")
    elif getattr(settings, "calendar_allow_mock", False):
        CLIENT = MockCalendar(db)
        logger.warning("calendar: JARVIS_CALENDAR_MOCK is on, events are not real")
    else:
        CLIENT = DisconnectedCalendar()
        logger.info("calendar: no credentials at %s, tool is disconnected", path)
    return CLIENT


def set_client(client: CalendarClient) -> None:
    global CLIENT
    CLIENT = client


def reset_client() -> None:
    global CLIENT
    CLIENT = None


def _ctx_client(ctx: ToolContext) -> CalendarClient:
    return client_for(ctx.upstream.settings, ctx.db)


def _window(args: dict[str, Any]) -> tuple[str, str, int]:
    days = int(args.get("days") or DEFAULT_DAYS)
    days = max(1, min(days, 31))
    start_raw = args.get("start")
    zone = str(args.get("timezone") or DEFAULT_TIMEZONE)
    start = parse_moment(str(start_raw), zone) if start_raw else datetime.now(_zone(zone))
    end = start + timedelta(days=days)
    return rfc3339(start, zone), rfc3339(end, zone), days


def _event_payload(args: dict[str, Any], *, partial: bool = False) -> dict[str, Any]:
    zone = str(args.get("timezone") or DEFAULT_TIMEZONE)
    payload: dict[str, Any] = {}
    if args.get("summary"):
        payload["summary"] = str(args["summary"])[:200]
    for field in ("start", "end"):
        raw = args.get(field)
        if not raw:
            if not partial:
                raise ToolError("invalid_arguments", f"I need an {field} for that event.")
            continue
        moment = parse_moment(str(raw), zone)
        payload[field] = {"dateTime": rfc3339(moment, zone), "timeZone": zone}
    if "start" in payload or "end" in payload:
        payload["timeZone"] = zone
    if "location" in args:
        payload["location"] = str(args.get("location") or "")[:200]
    if "description" in args:
        payload["description"] = str(args.get("description") or "")[:200]
    if "start" in payload and "end" in payload:
        if parse_moment(payload["end"]["dateTime"]) <= parse_moment(payload["start"]["dateTime"]):
            raise ToolError("invalid_arguments", "That event ends before it starts.")
    if partial and not payload:
        raise ToolError("invalid_arguments", "There's nothing to change on that event.")
    return payload


# ---------------------------------------------------------------------- tools
async def calendar_events_list(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    time_min, time_max, days = _window(args)
    limit = int(args.get("limit") or 20)
    limit = max(1, min(limit, MAX_EVENTS))
    events = await client.list_events(time_min, time_max, limit)
    return ToolResult(
        ok=True,
        data={
            "events": [event.as_dict() for event in events],
            "count": len(events),
            "time_min": time_min,
            "time_max": time_max,
            "days": days,
            "timezone": str(args.get("timezone") or DEFAULT_TIMEZONE),
            "observed_at": int(time.time()),
            "backend": client.name,
        },
    )


async def calendar_events_create(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    if not args.get("summary"):
        raise ToolError("invalid_arguments", "I need a title for that event.")
    payload = _event_payload(args)
    event = await client.create_event(payload)
    return ToolResult(ok=True, data={"event": event.as_dict(), "backend": client.name})


async def calendar_events_update(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    event_id = str(args.get("id") or "").strip()
    if not event_id:
        raise ToolError("invalid_arguments", "I need the id of the event to change.")
    payload = _event_payload(args, partial=True)
    event = await client.update_event(event_id, payload)
    return ToolResult(ok=True, data={"event": event.as_dict(), "backend": client.name})


async def calendar_events_delete(args: dict[str, Any], ctx: ToolContext) -> ToolResult:
    client = _ctx_client(ctx)
    event_id = str(args.get("id") or "").strip()
    if not event_id:
        raise ToolError("invalid_arguments", "I need the id of the event to delete.")
    deleted = await client.delete_event(event_id)
    return ToolResult(
        ok=True,
        data={"deleted": deleted, "deleted_at": int(time.time()), "backend": client.name},
    )
