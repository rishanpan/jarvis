"""All 23 commands from v5.2.6 JsApi, plus v8's interrupt, are handled or rejected."""

from __future__ import annotations

import pytest

from jarvis_v6.commands import DESKTOP_ONLY, NO_ARG, WITH_ARGS, CommandError, CommandRouter


def test_the_split_is_17_plus_7() -> None:
    # 16 v5.2.6 commands plus v8's `interrupt`, which takes no arguments.
    assert len(NO_ARG) == 17
    assert len(WITH_ARGS) == 7
    assert set(NO_ARG).isdisjoint(WITH_ARGS)
    assert len(set(NO_ARG) | set(WITH_ARGS)) == 24


@pytest.mark.asyncio
async def test_every_command_is_dispatched(registry) -> None:
    """No command may fall through to 'unknown_command'."""
    async def emit(kind, payload):
        return None

    async def run_turn(text, *, wake=None):
        return None

    async def run_tool(name, args):
        return {"ok": True}

    class Store:
        def get_meta(self, key, default=None):
            return default

        def set_meta(self, key, value):
            return None

        def execute(self, *args, **kwargs):
            class R:
                rowcount = 0

            return R()

    router = CommandRouter(registry, emit_turn=run_turn)
    samples = {name: {} for name in NO_ARG}
    samples.update(
        {
            "typeText": {"text": "hello"},
            "media": {"kind": "news"},
            "resistor": {"value": "4k7"},
            "pinout": {"board": "uno"},
            "timer": {"action": "status"},
            "openLink": {"url": "https://example.com"},
            "moveBy": {"delta": 10},
        }
    )
    for name, args in samples.items():
        await router.run(
            name,
            args,
            platform="desktop",
            emit=emit,
            run_turn=run_turn,
            run_tool=run_tool,
            store=Store(),
        )


@pytest.mark.asyncio
async def test_unknown_command_is_rejected_in_words(registry) -> None:
    async def emit(kind, payload):
        return None

    router = CommandRouter(registry, emit_turn=emit)
    with pytest.raises(CommandError) as caught:
        router.validate("teleport", {})
    assert caught.value.reason == "unknown_command"


@pytest.mark.asyncio
async def test_missing_argument_names_the_field(registry) -> None:
    router = CommandRouter(registry, emit_turn=None)  # type: ignore[arg-type]
    with pytest.raises(CommandError) as caught:
        router.validate("typeText", {})
    assert caught.value.reason == "missing_argument"
    assert "text" in caught.value.message


@pytest.mark.asyncio
async def test_extra_argument_is_rejected(registry) -> None:
    router = CommandRouter(registry, emit_turn=None)  # type: ignore[arg-type]
    with pytest.raises(CommandError):
        router.validate("idle", {"colour": "red"})


@pytest.mark.asyncio
async def test_desktop_only_commands_are_rejected_on_mobile(registry) -> None:
    async def emit(kind, payload):
        return None

    async def run_turn(text, *, wake=None):
        return None

    async def run_tool(name, args):
        return {}

    class Store:
        def get_meta(self, key, default=None):
            return default

        def set_meta(self, key, value):
            return None

    router = CommandRouter(registry, emit_turn=run_turn)
    for name in sorted(DESKTOP_ONLY):
        args = {"typeText": {"text": "x"}, "moveBy": {"delta": 1}, "openLink": {"url": "https://a.b"}}.get(name, {})
        with pytest.raises(CommandError) as caught:
            await router.run(
                name, args, platform="android", emit=emit, run_turn=run_turn, run_tool=run_tool, store=Store()
            )
        assert caught.value.reason == "desktop_only"


@pytest.mark.asyncio
async def test_open_link_only_allows_http(registry) -> None:
    async def emit(kind, payload):
        return None

    async def run_turn(text, *, wake=None):
        return None

    class Store:
        def get_meta(self, key, default=None):
            return default

        def set_meta(self, key, value):
            return None

    router = CommandRouter(registry, emit_turn=run_turn)
    with pytest.raises(CommandError):
        await router.run(
            "openLink",
            {"url": "file:///etc/passwd"},
            platform="desktop",
            emit=emit,
            run_turn=run_turn,
            run_tool=None,  # type: ignore[arg-type]
            store=Store(),
        )


# -- F06 over the socket: `directed` reaches the turn -------------------
@pytest.mark.asyncio
async def test_typed_text_carries_directed_into_the_turn(registry) -> None:
    """The F06 fix is half live unless the websocket path forwards it."""
    calls: list[dict] = []

    async def emit(kind, payload):
        return None

    async def run_turn(text, *, wake=None):
        calls.append({"text": text, "wake": wake})

    async def run_tool(name, args):
        return {}

    class Store:
        def get_meta(self, key, default=None):
            return default

        def set_meta(self, key, value):
            return None

        def execute(self, *args, **kwargs):
            class R:
                rowcount = 0

            return R()

    router = CommandRouter(registry, emit_turn=emit)
    for directed, expected in ((True, {"addressed": True}), (False, {"addressed": False})):
        calls.clear()
        result = await router.run(
            "typeText",
            {"text": "what's the weather", "directed": directed},
            platform="desktop",
            emit=emit,
            run_turn=run_turn,
            run_tool=run_tool,
            store=Store(),
        )
        assert result == {"scope": "turn"}
        assert calls == [{"text": "what's the weather", "wake": expected}]

    # Absent means "decide from the words", exactly as before this change.
    calls.clear()
    await router.run(
        "typeText",
        {"text": "what's the weather"},
        platform="desktop",
        emit=emit,
        run_turn=run_turn,
        run_tool=run_tool,
        store=Store(),
    )
    assert calls == [{"text": "what's the weather", "wake": None}]


@pytest.mark.asyncio
async def test_directed_must_be_a_bool_not_a_string(registry) -> None:
    """`"false"` is truthy; a client bug must not read as "he meant this"."""
    router = CommandRouter(registry, emit_turn=None)  # type: ignore[arg-type]
    for bad in ("false", "true", 1, None):
        with pytest.raises(CommandError) as caught:
            router.validate("typeText", {"text": "hi", "directed": bad})
        assert caught.value.reason == "invalid_argument"
        assert "directed" in caught.value.message
