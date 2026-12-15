"""v7 backend: search, reading, Drive, vision and the native-UI tool specs.

Everything here runs offline. The one live check is scripts/v7_live_smoke.py,
which is the only thing allowed to touch SearXNG, OpenRouter or Tavily.
"""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import httpx
import pytest

from jarvis_v6.errors import ToolError
from jarvis_v6.upstream import Upstream
from jarvis_v6.tools import ToolContext, build_registry, route_tools
from jarvis_v6.tools import drive as drive_mod
from jarvis_v6.tools import ui_tools, vision, web


def make_ctx(db, upstream, **kwargs) -> ToolContext:
    return ToolContext(
        db=db,
        upstream=upstream,
        device_id="dev_test",
        session_id="sess_test",
        turn_id="turn_test",
        **kwargs,
    )


class FakeResponse:
    def __init__(self, status_code: int = 200, payload: Any = None, text: str = "") -> None:
        self.status_code = status_code
        self._payload = payload
        self.text = text
        self.content = text.encode("utf-8")
        self.headers = {"content-type": "text/html; charset=utf-8"}
        self.encoding = "utf-8"

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


# ------------------------------------------------------------------- web.search
SEARX_PAYLOAD = {
    "results": [
        {"title": "Raspberry Pi 5", "url": "https://rpi.example/5", "content": "The Pi 5 is here.", "engine": "duckduckgo"},
        {"title": "Pi 5 specs", "url": "https://rpi.example/specs", "content": "4x Cortex-A76.", "engine": "bing"},
    ]
}


@pytest.fixture(autouse=True)
def _clean_caches():
    web.reset_cache()
    drive_mod.reset_client()
    vision.reset_cache()
    yield
    web.reset_cache()
    drive_mod.reset_client()
    vision.reset_cache()


async def test_search_uses_searxng_first(settings, db, upstream, monkeypatch) -> None:
    calls: list[str] = []

    async def fake_searxng(settings_, query, kind, n):
        calls.append("searxng")
        return [dict(item) for item in SEARX_PAYLOAD["results"]]

    async def fake_tavily(*args, **kwargs):
        calls.append("tavily")
        return []

    monkeypatch.setattr(web, "_searxng", fake_searxng)
    monkeypatch.setattr(web, "_tavily", fake_tavily)
    ctx = make_ctx(db, upstream)
    result = await web.web_search({"query": "raspberry pi 5"}, ctx)
    assert result.ok
    assert result.data["engine"] == "searxng"
    assert result.data["count"] == 2
    assert calls == ["searxng"]
    # the call is in the ledger, with no invented spend
    row = db.usage_since(0)
    assert row["calls"] == 1
    assert float(row["usd"]) == 0.0


async def test_search_falls_back_to_tavily_when_searxng_fails(settings, db, upstream, monkeypatch) -> None:
    async def broken(*args, **kwargs):
        raise ToolError("upstream_unavailable", "local search is down")

    async def fake_tavily(settings_, query, kind, n):
        return [{"title": "T", "url": "https://t.example", "snippet": "S", "source": "tavily"}]

    monkeypatch.setattr(web, "_searxng", broken)
    monkeypatch.setattr(web, "_tavily", fake_tavily)
    ctx = make_ctx(db, upstream)
    result = await web.web_search({"query": "anything"}, ctx)
    assert result.ok
    assert result.data["engine"] == "tavily"
    assert "local search unavailable" in result.data["note"]
    kinds = {row["name"] for row in db.usage_by(0, "kind")}
    assert {"search.searxng", "search.tavily"} <= kinds


async def test_search_falls_back_when_searxng_is_empty(settings, db, upstream, monkeypatch) -> None:
    async def empty(*args, **kwargs):
        return []

    async def fake_tavily(*args, **kwargs):
        return [{"title": "T", "url": "https://t.example", "snippet": "S", "source": "tavily"}]

    monkeypatch.setattr(web, "_searxng", empty)
    monkeypatch.setattr(web, "_tavily", fake_tavily)
    result = await web.web_search({"query": "rare thing"}, make_ctx(db, upstream))
    assert result.data["engine"] == "tavily"


async def test_search_is_cached_for_ten_minutes(settings, db, upstream, monkeypatch) -> None:
    calls = []

    async def fake_searxng(settings_, query, kind, n):
        calls.append(1)
        return [dict(item) for item in SEARX_PAYLOAD["results"]]

    monkeypatch.setattr(web, "_searxng", fake_searxng)
    ctx = make_ctx(db, upstream)
    first = await web.web_search({"query": "pi"}, ctx)
    second = await web.web_search({"query": "pi"}, ctx)
    assert first.data["cached"] is False
    assert second.data["cached"] is True
    assert len(calls) == 1


async def test_search_is_capped_per_turn(settings, db, upstream, monkeypatch) -> None:
    async def fake_searxng(settings_, query, kind, n):
        return [dict(item) for item in SEARX_PAYLOAD["results"]]

    monkeypatch.setattr(web, "_searxng", fake_searxng)
    ctx = make_ctx(db, upstream)
    for index in range(settings.search_max_per_turn):
        result = await web.web_search({"query": f"query {index}"}, ctx)
        assert result.ok
    with pytest.raises(ToolError) as excinfo:
        await web.web_search({"query": "one too many"}, ctx)
    assert excinfo.value.code == "tool_limit_reached"


async def test_search_rejects_empty_query(settings, db, upstream) -> None:
    with pytest.raises(ToolError) as excinfo:
        await web.web_search({"query": "  "}, make_ctx(db, upstream))
    assert excinfo.value.code == "invalid_arguments"


async def test_tavily_daily_cap_is_enforced(settings, db, upstream, monkeypatch, tmp_path) -> None:
    keyfile = tmp_path / "tavily.env"
    keyfile.write_text("TAVILY_API_KEY=test-key-not-real\n")
    settings = settings.__class__(
        **{**settings.__dict__, "tavily_daily_cap": 1, "tavily_file": keyfile}
    )
    upstream.settings = settings
    web._TAVILY_DAY.clear()
    web._TAVILY_DAY[web._today()] = 1

    async def broken(*args, **kwargs):
        raise ToolError("upstream_unavailable", "down")

    monkeypatch.setattr(web, "_searxng", broken)
    with pytest.raises(ToolError) as excinfo:
        await web.web_search({"query": "x"}, make_ctx(db, upstream))
    assert excinfo.value.code == "tool_limit_reached"


async def test_tavily_without_a_key_is_not_configured(settings, db, upstream, monkeypatch) -> None:
    async def broken(*args, **kwargs):
        raise ToolError("upstream_unavailable", "down")

    monkeypatch.setattr(web, "_searxng", broken)
    assert settings.tavily_key is None
    with pytest.raises(ToolError) as excinfo:
        await web.web_search({"query": "x"}, make_ctx(db, upstream))
    assert excinfo.value.code == "not_configured"


# ------------------------------------------------------------------ SSRF guard
@pytest.mark.parametrize(
    "url",
    [
        "http://127.0.0.1/admin",
        "http://localhost:8760/v1/health",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://10.0.0.5/",
        "http://192.168.1.1/",
        "http://metadata.google.internal/",
        "ftp://example.com/file",
        "file:///etc/passwd",
    ],
)
async def test_ssrf_guard_blocks_private_targets(url) -> None:
    with pytest.raises(ToolError):
        await web.assert_public_url(url)


async def test_ssrf_guard_allows_a_public_literal() -> None:
    assert await web.assert_public_url("http://1.1.1.1/") == "http://1.1.1.1/"


async def test_ssrf_guard_checks_resolved_addresses(monkeypatch) -> None:
    class Loop:
        async def getaddrinfo(self, host, port, type=0):
            return [(2, 1, 6, "", ("10.1.2.3", 0))]

    monkeypatch.setattr(web.asyncio, "get_running_loop", lambda: Loop())
    with pytest.raises(ToolError) as excinfo:
        await web.assert_public_url("http://looks-public.example/")
    assert excinfo.value.code == "permission_denied"


# -------------------------------------------------------------------- web.read
def test_extract_readable_keeps_text_and_drops_scripts() -> None:
    html = """
    <html><head><title>Pi 5 &amp; you</title><style>.x{color:red}</style></head>
    <body><nav>menu</nav><h1>Raspberry Pi 5</h1><p>Four Cortex-A76 cores.</p>
    <script>alert('x')</script><ul><li>PCIe 2.0</li></ul>
    <a href="/specs">Specs</a></body></html>
    """
    out = web.extract_readable(html, "https://rpi.example/5")
    assert out["title"] == "Pi 5 & you"
    assert "Four Cortex-A76 cores." in out["text"]
    assert "alert" not in out["text"]
    assert "color:red" not in out["text"]
    assert "menu" not in out["text"]
    assert out["links"] == [{"text": "Specs", "url": "https://rpi.example/specs"}]


async def test_read_rejects_private_host(settings, db, upstream) -> None:
    with pytest.raises(ToolError) as excinfo:
        await web.web_read({"url": "http://127.0.0.1:8760/v1/health"}, make_ctx(db, upstream))
    assert excinfo.value.code == "permission_denied"


async def test_read_rejects_non_text_content(settings, db, upstream, monkeypatch) -> None:
    async def fake_assert(url):
        return url

    class Client:
        def __init__(self, *a, **k):
            pass

        async def get(self, *a, **k):
            response = FakeResponse(200, text="binary")
            response.headers = {"content-type": "application/pdf"}
            return response

        async def aclose(self):
            return None

    monkeypatch.setattr(web, "assert_public_url", fake_assert)
    monkeypatch.setattr(web.httpx, "AsyncClient", Client)
    with pytest.raises(ToolError) as excinfo:
        await web.web_read({"url": "https://example.com/x.pdf"}, make_ctx(db, upstream))
    assert excinfo.value.code == "not_supported"


# ----------------------------------------------------------------------- Drive
async def test_drive_project_write_read_list(settings, db, upstream) -> None:
    drive_mod.set_client(drive_mod.MockDrive(db))
    ctx = make_ctx(db, upstream)
    made = await drive_mod.drive_create_project({"name": "Blinky"}, ctx)
    assert made.ok and made.data["path"] == "Jarvis/Blinky"
    assert made.data["backend"] == "mock"

    written = await drive_mod.drive_write_file(
        {"path": "Blinky/src/main.py", "content": "print('hi')\n", "mime": "text/x-python"}, ctx
    )
    assert written.ok and written.data["bytes"] == 12

    listing = await drive_mod.drive_list({"path": "Blinky/src"}, ctx)
    assert [entry["name"] for entry in listing.data["entries"]] == ["main.py"]

    read = await drive_mod.drive_read({"path": "Blinky/src/main.py"}, ctx)
    assert read.data["content"] == "print('hi')\n"

    updated = await drive_mod.drive_update_file(
        {"path": "Blinky/src/main.py", "content": "print('bye')\n"}, ctx
    )
    assert updated.ok
    assert (await drive_mod.drive_read({"path": "Blinky/src/main.py"}, ctx)).data["content"] == "print('bye')\n"


async def test_drive_refuses_to_leave_the_jarvis_folder(settings, db, upstream) -> None:
    drive_mod.set_client(drive_mod.MockDrive(db))
    ctx = make_ctx(db, upstream)
    for path in ("../secrets", "Blinky/../../etc/passwd", "Blinky\\..\\x", "a//b"):
        with pytest.raises(ToolError) as excinfo:
            await drive_mod.drive_write_file({"path": path, "content": "x"}, ctx)
        assert excinfo.value.code == "invalid_arguments"


async def test_drive_cannot_treat_a_file_as_a_folder(settings, db, upstream) -> None:
    drive_mod.set_client(drive_mod.MockDrive(db))
    ctx = make_ctx(db, upstream)
    await drive_mod.drive_write_file({"path": "notes.md", "content": "hi"}, ctx)
    with pytest.raises(ToolError) as excinfo:
        await drive_mod.drive_write_file({"path": "notes.md/deeper.txt", "content": "x"}, ctx)
    assert excinfo.value.code == "invalid_arguments"


async def test_drive_without_credentials_is_disconnected_not_mocked(settings, db, upstream) -> None:
    """B-16: no invented files in a build the owner can see."""
    ctx = make_ctx(db, upstream)
    result = await build_registry().call("drive.create_project", {"name": "Ghost"}, ctx)
    assert not result.ok
    assert result.error.code == "not_configured"
    assert drive_mod.client_for(settings, db).name == "disconnected"


async def test_drive_uses_the_real_client_when_credentials_appear(settings, db, tmp_path) -> None:
    creds = tmp_path / "google-drive.json"
    creds.write_text(json.dumps({"client_id": "id", "client_secret": "secret", "refresh_token": "refresh"}))
    settings = settings.__class__(**{**settings.__dict__, "drive_creds_file": creds})
    client = drive_mod.client_for(settings, db)
    assert client.name == "google"
    drive_mod.reset_client()


# ---------------------------------------------------------------------- vision
async def test_vision_parses_a_fenced_json_answer() -> None:
    payload = vision._parse_json(
        '```json\n{"description":"a board","objects":[{"label":"uno","confidence":0.9,"box":[0.1,0.2,0.3,0.4]}]}\n```'
    )
    assert payload["description"] == "a board"


def test_vision_objects_clamp_and_drop_bad_boxes() -> None:
    objects = vision._objects(
        {
            "objects": [
                {"label": "ok", "confidence": 0.8, "box": [0.5, 0.5, 0.2, 0.2]},
                {"label": "out of range", "confidence": 1.4, "box": [-0.2, 1.9, 0.3, 0.3]},
                {"label": "bad", "box": [0.1, 0.2]},
                {"label": "empty", "box": [0.1, 0.2, 0, 0.3]},
            ]
        }
    )
    assert [item["label"] for item in objects] == ["ok", "out of range"]
    assert objects[1]["box"] == [0.0, 1.0, 0.3, 0.3]
    assert objects[1]["confidence"] == 1.0


async def test_vision_desk_needs_a_client(settings, db, upstream) -> None:
    with pytest.raises(ToolError) as excinfo:
        await vision.vision_desk({}, make_ctx(db, upstream))
    assert excinfo.value.code == "client_unavailable"


async def test_vision_desk_in_mock_mode(settings, db, upstream) -> None:
    async def fake_call(name, args, deadline_ms=0):
        assert name == "vision.frame"
        return {"ok": True, "data": {"image": "ZmFrZQ=="}}

    result = await vision.vision_desk({}, make_ctx(db, upstream, client_call=fake_call))
    assert result.ok
    assert result.data["identification"]["name"] == "Arduino Uno R3"


async def test_desk_windows_carry_the_ordering_hint(settings, db, upstream, monkeypatch) -> None:
    async def fake_call(name, args, deadline_ms=0):
        return {"ok": True, "data": {"image": "ZmFrZQ=="}}

    async def fake_search(args, ctx):
        from jarvis_v6.tools import ToolResult

        return ToolResult(ok=True, data={"results": [], "count": 0, "engine": "searxng"})

    monkeypatch.setattr(web, "web_search", fake_search)
    ctx = make_ctx(db, upstream, client_call=fake_call)
    result = await vision.vision_desk({"research": True}, ctx)
    assert result.ok
    windows = result.data["windows"]
    assert windows and windows[0]["id"].startswith("desk-")
    assert "fullscreen view" in result.data["ui_hint"]


async def test_screen_vision_asks_for_a_screen_frame(settings, db, upstream, monkeypatch) -> None:
    """B-14: the screen path is the same loop with source="screen", and it must
    not quietly reuse the desk camera."""
    seen: list[dict] = []

    async def fake_call(name, args, deadline_ms=0):
        seen.append(dict(args))
        return {"ok": True, "data": {"image": "ZmFrZQ=="}}

    async def fake_ask(ctx, image, prompt):
        return (
            {"description": "a test window", "objects": [],
             "identification": {"name": "", "category": "screen", "confidence": 0.2},
             "details": {"text": [], "notes": ""}},
            10, 5, 0.0,
        )

    # mock_upstream short-circuits the model call; a stub keeps the frame path
    # real while still spending nothing.
    upstream.settings = settings.__class__(**{**settings.__dict__, "mock_upstream": False})
    monkeypatch.setattr(vision, "_ask", fake_ask)
    ctx = make_ctx(db, upstream, client_call=fake_call, capabilities={"vision"})
    result = await vision.vision_screen({"max_width": 1600}, ctx)
    assert result.ok
    assert result.data["source"] == "screen"
    assert seen == [{"source": "screen", "max_width": 1600}]


async def test_vision_rejects_a_bad_frame(settings, db, upstream) -> None:
    async def fake_call(name, args, deadline_ms=0):
        return {"ok": True, "data": {"image": ""}}

    with pytest.raises(ToolError):
        await vision._frame(make_ctx(db, upstream, client_call=fake_call), "desk", 1024)


# ------------------------------------------------------------------ ui.* tools
@pytest.mark.parametrize(
    "tool,args",
    [
        ("ui_open_view", {"view": "map", "lat": 52.0, "lon": 4.3}),
        ("ui_close_view", {"view": "news"}),
        ("ui_arrange", {"layout": "grid"}),
        ("ui_show_window", {"id": "x", "title": "T", "sections": [{"label": "a", "text": "b"}]}),
        ("ui_map_navigate", {"lat": 52.0, "lon": 4.3, "zoom": 12}),
        ("ui_map_layer", {"layer": "aircraft", "on": True}),
        ("ui_track_flight", {"callsign": "KL1", "mode": "chase"}),
        ("ui_set_theme", {"theme": "rose"}),
        ("ui_notify", {"text": "done", "level": "success"}),
        ("ui_screenshot_app", {}),
    ],
)
async def test_every_ui_tool_delegates_over_the_socket(tool, args, settings, db, upstream) -> None:
    seen: list[tuple[str, dict]] = []

    async def fake_call(name, args_, deadline_ms=0):
        seen.append((name, args_))
        return {"ok": True, "data": {"ok": True}}

    ctx = make_ctx(db, upstream, client_call=fake_call, capabilities={"ui"})
    registry = build_registry()
    result = await registry.call(tool, args, ctx)
    assert result.ok, result.error
    assert seen and seen[0][0] == tool.replace("_", ".", 1)
    assert seen[0][1] == args


async def test_screenshot_analyses_the_actual_pixels_not_a_byte_count(settings, db, upstream,
                                                                      monkeypatch) -> None:
    """F12: the image goes to the vision model, and what it saw comes back bounded.

    V8.0.1 answered "what's on my screen?" with `image_available: true`, i.e. a model
    that had never seen the screen. The raw base64 still must not enter the brain's
    context (it would evict every tool schema), so the assertion is two-sided.
    """
    image = "A" * 40000
    seen: dict[str, str] = {}

    async def fake_call(name, args, deadline_ms=0):
        return {"ok": True, "data": {"width": 1280, "height": 720, "image": image}}

    async def fake_ask(ctx, passed_image, prompt):
        seen["image"] = passed_image
        seen["prompt"] = prompt
        return (
            {"description": "An editor with a failing test in the terminal.",
             "objects": [{"label": "terminal", "confidence": 0.9, "box": [0.0, 0.5, 0.5, 0.5]}],
             "identification": {"name": "", "category": "screen", "confidence": 0.0},
             "details": {"text": ["1 failed"], "notes": "one red line"}},
            100, 20, 0.002,
        )

    monkeypatch.setattr(vision, "_ask", fake_ask)
    live = replace(settings, mock_upstream=False)
    ctx = make_ctx(db, Upstream(settings=live), client_call=fake_call, capabilities={"ui"})
    result = await build_registry().call("ui.screenshot_app", {}, ctx)

    assert result.ok, result.error
    assert seen["image"] == image, "the exact frame did not reach the vision model"
    assert seen["prompt"] == vision.SCREEN_PROMPT
    assert result.data["description"].startswith("An editor")
    assert result.data["objects"][0]["label"] == "terminal"
    # Hand the model boxes in the shape the annotate tool takes.
    assert result.data["regions"] == [{
        "id": "r1", "label": "terminal", "x": 0.0, "y": 0.5, "w": 0.5, "h": 0.5,
        "confidence": 0.9,
    }]
    assert result.data["frame_id"].startswith("f_")
    assert "image" not in result.data
    assert result.data["image_available"] is True
    assert result.data["bytes"] == 30000
    # Bounded for a text brain, and the frame is still annotatable.
    assert len(json.dumps(result.for_model())) < 2000
    assert vision.frame_info(result.data["frame_id"]) is not None


async def test_screenshot_in_mock_mode_still_returns_an_analysis(settings, db, upstream) -> None:
    async def fake_call(name, args, deadline_ms=0):
        return {"ok": True, "data": {"width": 800, "height": 600, "image": "Q" * 800}}

    ctx = make_ctx(db, upstream, client_call=fake_call, capabilities={"ui"})
    result = await build_registry().call("ui.screenshot_app", {}, ctx)
    assert result.ok
    assert result.data["description"] == vision.MOCK_ANALYSIS["description"]
    assert vision.frame_info(result.data["frame_id"]) is not None


async def test_screenshot_budget_exhausted_still_says_a_frame_exists(settings, db, upstream) -> None:
    async def fake_call(name, args, deadline_ms=0):
        return {"ok": True, "data": {"width": 800, "height": 600, "image": "Q" * 800}}

    ctx = make_ctx(db, upstream, client_call=fake_call, capabilities={"ui"})
    ctx.counters["vision"] = vision.VISION_MAX_PER_TURN
    result = await build_registry().call("ui.screenshot_app", {}, ctx)
    assert result.ok
    assert result.data["image_available"] is True
    assert result.data["analysis_error"]["code"] == "tool_limit_reached"
    assert "description" not in result.data


async def test_bad_image_data_is_reported_not_analysed(settings, db, upstream) -> None:
    async def fake_call(name, args, deadline_ms=0):
        return {"ok": True, "data": {"image": "!!not base64!!"}}

    ctx = make_ctx(db, upstream, client_call=fake_call, capabilities={"ui"})
    result = await build_registry().call("ui.screenshot_app", {}, ctx)
    assert result.ok
    assert result.data["image_available"] is True
    assert result.data["analysis_error"]["code"] == "invalid_arguments"


# ------------------------------------------------- ui.vision.annotate (A24)
def fake_client(calls: list | None = None, *, rendered: bool = True):
    """Answers a screenshot with a frame and an annotation with an ack."""
    async def call(name, args, deadline_ms=0):
        if calls is not None:
            calls.append((name, args))
        if name == "ui.screenshot_app":
            return {"ok": True, "data": {"width": 800, "height": 600, "image": "Q" * 800}}
        return {"ok": True, "data": {"rendered": rendered, "state_revision": 7}}
    return call


async def _frame_id(ctx) -> str:
    shot = await build_registry().call("ui.screenshot_app", {}, ctx)
    assert shot.ok, shot.error
    return shot.data["frame_id"]


REGION = {"id": "r1", "label": "the red test", "x": 0.1, "y": 0.2, "w": 0.3, "h": 0.1,
          "confidence": 0.88}


async def test_annotate_targets_a_frame_the_server_saw(settings, db, upstream) -> None:
    calls: list[tuple[str, dict]] = []

    ctx = make_ctx(db, upstream, client_call=fake_client(calls), capabilities={"ui"})
    frame_id = await _frame_id(ctx)
    result = await build_registry().call(
        "ui.vision.annotate",
        {"frame_id": frame_id, "regions": [REGION], "ttl_ms": 5000}, ctx,
    )
    assert result.ok, result.error
    name, args = calls[-1]
    assert name == "ui.vision.annotate"
    assert args["frame_id"] == frame_id
    assert args["ttl_ms"] == 5000
    assert args["regions"][0]["x"] == 0.1 and args["regions"][0]["label"] == "the red test"
    assert result.data["rendered"] is True
    assert result.data["regions"] == 1
    assert result.data["state_revision"] == 7


async def test_annotate_refuses_a_frame_it_never_saw(settings, db, upstream) -> None:
    async def fake_call(name, args, deadline_ms=0):  # pragma: no cover - must not run
        raise AssertionError("the client must not be asked to draw on an unknown frame")

    ctx = make_ctx(db, upstream, client_call=fake_call, capabilities={"ui"})
    result = await build_registry().call(
        "ui.vision.annotate", {"frame_id": "f_deadbeef0000", "regions": [REGION]}, ctx,
    )
    assert not result.ok
    assert result.error.code == "invalid_arguments"
    assert "expired" in result.error.message


async def test_annotate_refuses_an_expired_frame(settings, db, upstream, monkeypatch) -> None:
    ctx = make_ctx(db, upstream, client_call=fake_client(), capabilities={"ui"})
    frame_id = await _frame_id(ctx)
    expiry, meta = vision._FRAMES[frame_id]
    vision._FRAMES[frame_id] = (expiry - vision.FRAME_TTL_S - 1, meta)
    result = await build_registry().call(
        "ui.vision.annotate", {"frame_id": frame_id, "regions": [REGION]}, ctx,
    )
    assert not result.ok and result.error.code == "invalid_arguments"


@pytest.mark.parametrize(
    "regions,ttl,word",
    [
        ([], 5000, "at least one"),
        # Beyond a schema bound: the registry refuses before the handler runs.
        ([{**REGION, "x": 1.2}], 5000, "at most 1"),
        ([{**REGION, "w": 0.0}], 5000, "no area"),
        ([{**REGION, "x": 0.8, "w": 0.5}], 5000, "outside the frame"),
        ([REGION] * (ui_tools.MAX_REGIONS + 1), 5000, "more than"),
        ([REGION], 50, "at least 200"),
        ([REGION], 60_000, "at most 30000"),
        ([{"x": 0.1, "y": 0.1}], 5000, "required"),
    ],
)
async def test_annotate_rejects_bad_regions_before_the_client(
        settings, db, upstream, regions, ttl, word) -> None:
    ctx = make_ctx(db, upstream, client_call=fake_client(), capabilities={"ui"})
    frame_id = await _frame_id(ctx)
    result = await build_registry().call(
        "ui.vision.annotate", {"frame_id": frame_id, "regions": regions, "ttl_ms": ttl}, ctx,
    )
    assert not result.ok
    assert result.error.code == "invalid_arguments"
    assert word in result.error.message


async def test_annotate_requires_the_overlay_to_confirm(settings, db, upstream) -> None:
    ctx = make_ctx(db, upstream, client_call=fake_client(rendered=False), capabilities={"ui"})
    frame_id = await _frame_id(ctx)
    result = await build_registry().call(
        "ui.vision.annotate", {"frame_id": frame_id, "regions": [REGION]}, ctx,
    )
    assert not result.ok
    assert result.error.code == "internal"
    assert "didn't confirm" in result.error.message


async def test_ui_tool_requires_the_capability(settings, db, upstream) -> None:
    async def fake_call(name, args, deadline_ms=0):  # pragma: no cover - must not run
        raise AssertionError("the client must not be called without the capability")

    ctx = make_ctx(db, upstream, client_call=fake_call, capabilities=set())
    result = await build_registry().call("ui.set_theme", {"theme": "rose"}, ctx)
    assert not result.ok
    assert result.error.code == "client_unavailable"


async def test_track_flight_needs_a_target(settings, db, upstream) -> None:
    async def fake_call(name, args, deadline_ms=0):
        return {"ok": True, "data": {}}

    ctx = make_ctx(db, upstream, client_call=fake_call, capabilities={"ui"})
    result = await build_registry().call("ui.track_flight", {"mode": "chase"}, ctx)
    assert not result.ok
    assert result.error.code == "invalid_arguments"


def test_ui_tools_are_routed_when_the_sentence_is_about_the_app() -> None:
    registry = build_registry()
    names = [spec.name for spec in route_tools("open the map and show me the news", registry, {"ui"})]
    assert "ui.open_view" in names or "ui.show_window" in names
    names = [spec.name for spec in route_tools("switch to the rose theme", registry, {"ui"})]
    assert "ui.set_theme" in names


# -------------------------------------------------------------------- weather
async def test_weather_any_geocodes_then_forecasts(settings, db, upstream, monkeypatch) -> None:
    live = settings.__class__(**{**settings.__dict__, "mock_upstream": False})

    class FakeUpstream:
        def __init__(self):
            self.calls: list[str] = []
            self.configured = True
            self.settings = live

        async def request(self, method, url, **kwargs):
            self.calls.append(url)
            if "geocoding" in url:
                return FakeResponse(200, {"results": [{"name": "Tokyo", "country": "Japan", "latitude": 35.68, "longitude": 139.69, "timezone": "Asia/Tokyo"}]})
            return FakeResponse(
                200,
                {
                    "current": {"time": "2026-12-07T09:00", "temperature_2m": 9.5, "apparent_temperature": 7.0, "relative_humidity_2m": 60, "wind_speed_10m": 11.0, "weather_code": 3},
                    "daily": {"time": ["2026-12-07"], "temperature_2m_max": [12.0], "temperature_2m_min": [4.0], "precipitation_probability_max": [20]},
                },
            )

    from jarvis_v6.tools import feeds

    feeds.reset_cache()
    fake = FakeUpstream()
    ctx = make_ctx(db, fake)
    result = await feeds.weather_any({"place": "Tokyo"}, ctx)
    assert result.ok
    assert result.data["place"].startswith("Tokyo")
    assert result.data["condition"] == "Overcast"
    assert len(fake.calls) == 2


async def test_weather_any_unknown_place_is_an_argument_error(settings, db, upstream) -> None:
    live = settings.__class__(**{**settings.__dict__, "mock_upstream": False})

    class FakeUpstream:
        configured = True
        settings = live

        async def request(self, method, url, **kwargs):
            return FakeResponse(200, {"results": []})

    ctx = make_ctx(db, FakeUpstream())
    from jarvis_v6.tools import feeds

    with pytest.raises(ToolError) as excinfo:
        await feeds.weather_any({"place": "Atlantis"}, ctx)
    assert excinfo.value.code == "invalid_arguments"


async def test_news_search_falls_back_to_feeds(settings, db, upstream, monkeypatch) -> None:
    from jarvis_v6.tools import feeds

    async def broken(*args, **kwargs):
        raise ToolError("upstream_unavailable", "down")

    async def fake_headlines(args, ctx):
        from jarvis_v6.tools import ToolResult

        return ToolResult(ok=True, data={"headlines": [{"title": "T", "link": "https://n.example"}]})

    monkeypatch.setattr(web, "web_search", broken)
    monkeypatch.setattr(feeds, "news_headlines", fake_headlines)
    result = await feeds.news_search({"topic": "delft"}, make_ctx(db, upstream))
    assert result.ok
    assert result.data["headlines"][0]["title"] == "T"


# ------------------------------------------------- vision: the time it may take
#
# I8 AT1 asks "open Deskview and tell me what you see" and waits 45 s for the
# reply, over the same socket, as the app's reaction. Three things have to be
# true for that budget to mean anything, and none of them were: the sub-steps
# summed past the registry ceiling, the two research searches ran in series, and
# nothing stated the arithmetic anywhere a future edit would see it.


def test_vision_budget_fits_inside_the_registry_ceiling() -> None:
    registry = build_registry()
    desk = registry.get("vision.desk")
    frame_s = vision.FRAME_DEADLINE_MS / 1000.0
    # The frame and the model are what one call actually spends; the ceiling has
    # to be above their sum or it cuts a call that is still inside its budget,
    # and the model answers a cut call by trying again (VISION_MAX_PER_TURN is 3).
    assert frame_s + vision.VISION_TIMEOUT_S <= desk.timeout_s
    assert desk.timeout_s == vision.VISION_TOOL_TIMEOUT_S
    # And one call plus research still leaves room for the second model round
    # trip that speaks the result, inside the client's 45 s reply wait.
    worst_tool_s = desk.timeout_s + vision.RESEARCH_BUDGET_S
    assert worst_tool_s + 5.0 <= 45.0, "a vision turn can outlive the reply wait"


async def test_vision_research_asks_both_engines_at_once(settings, db, upstream, monkeypatch) -> None:
    """Two searches, one deadline: series cost 7.2 s of a measured turn for nothing."""
    import asyncio
    import time

    async def slow_search(args, ctx):
        await asyncio.sleep(0.4)
        from jarvis_v6.tools import ToolResult

        if args.get("kind") == "images":
            return ToolResult(ok=True, data={"results": [{"image": "https://i.example/a.jpg"}]})
        return ToolResult(ok=True, data={"results": [{"title": "spec", "url": "https://s.example"}]})

    monkeypatch.setattr(web, "web_search", slow_search)
    started = time.monotonic()
    found = await vision._research(make_ctx(db, upstream), "Arduino Uno")
    elapsed = time.monotonic() - started
    assert elapsed < 0.7, f"the two searches ran in series ({elapsed:.2f} s for 2 x 0.4 s)"
    assert found["images"] and found["links"]


async def test_vision_research_drops_a_search_that_misses_its_budget(settings, db, upstream, monkeypatch) -> None:
    """A slow engine costs the windows, never the answer about what I can see."""
    import asyncio

    async def mixed(args, ctx):
        from jarvis_v6.tools import ToolResult

        if args.get("kind") == "images":
            return ToolResult(ok=True, data={"results": [{"image": "https://i.example/a.jpg"}]})
        await asyncio.sleep(10)
        return ToolResult(ok=True, data={"results": []})

    monkeypatch.setattr(web, "web_search", mixed)
    monkeypatch.setattr(vision, "RESEARCH_BUDGET_S", 0.3)
    found = await vision._research(make_ctx(db, upstream), "Arduino Uno")
    assert found["images"], "the fast search's result was thrown away with the slow one"
    assert found["links"] == []


# ------------------------------------------------- follow-up state from the acks
async def test_open_and_close_record_the_windows_the_client_acknowledged(settings, db, upstream) -> None:
    """A follow-up may only act on a window the client said it opened.

    B1-022 opened the news and the weather view, then asked to "close one of
    those two"; B1-018 asked to close a window that had already been shut. Both
    need the same thing: a list of open windows that comes from acks, not from
    what was asked for.
    """
    ok = True

    async def fake_call(name, args, deadline_ms=0):
        return {"ok": ok, "data": {"ok": True}}

    ctx = make_ctx(db, upstream, client_call=fake_call, capabilities={"ui"})
    registry = build_registry()
    assert (await registry.call("ui.open_view", {"view": "news"}, ctx)).ok
    assert (await registry.call("ui.open_view", {"view": "weather"}, ctx)).ok
    import json as _json
    assert _json.loads(db.get_meta("views:dev_test", "[]")) == ["news", "weather"]
    assert db.get_meta("view:dev_test") == "weather"

    # A refused ack is not an open window.
    ok = False
    await registry.call("ui.open_view", {"view": "settings"}, ctx)
    ok = True
    assert _json.loads(db.get_meta("views:dev_test", "[]")) == ["news", "weather"]

    assert (await registry.call("ui.close_view", {"view": "news"}, ctx)).ok
    assert _json.loads(db.get_meta("views:dev_test", "[]")) == ["weather"]

    # Map centre and layer are what "zoom in" and "that layer off" attach to.
    assert (await registry.call("ui.map_navigate", {"lat": 52.31, "lon": 4.77, "zoom": 10}, ctx)).ok
    assert (await registry.call("ui.map_layer", {"layer": "aircraft", "on": True}, ctx)).ok
    state = _json.loads(db.get_meta("state:dev_test", "{}"))
    assert state["map"] == {"lat": 52.31, "lon": 4.77, "zoom": 10}
    assert state["layer"] == "aircraft"

    # Two theme switches: "go back to the previous theme" needs both ends.
    assert (await registry.call("ui.set_theme", {"theme": "rose"}, ctx)).ok
    assert (await registry.call("ui.set_theme", {"theme": "jarvis"}, ctx)).ok
    state = _json.loads(db.get_meta("state:dev_test", "{}"))
    assert state["theme"] == "jarvis" and state["theme_previous"] == "rose"
