# Architecture

Jarvis has two parts: a Python server that does the thinking, and a Windows desktop app that does the listening, talking and showing. They talk over HTTPS and one WebSocket.

## Server (`server/jarvis_v6`)

| Module | What it does |
|---|---|
| `api.py`, `hub.py`, `commands.py` | FastAPI app: REST endpoints under `/v1`, the WebSocket hub, and the command set a client can send |
| `auth.py` | Pairing (one-time code → long-lived device token), 15-minute access tokens, refresh, revocation, single-use WebSocket tickets |
| `orchestrator.py` | The turn loop (below) |
| `addressee.py` | Decides whether a sentence was meant for Jarvis at all (two people in a room) |
| `intents.py` | Deterministic shortcuts for requests I know the exact answer shape of (open the map, weather in two places, arithmetic). They skip a model round, which saves time and money |
| `context.py` | Builds the prompt within a fixed token budget: persona, clock, pinned facts, recent turns, tool shortlist |
| `llm.py`, `upstream.py` | Streaming chat completions over OpenRouter with httpx |
| `tools/` | The tool registry. Each tool has a JSON Schema, a timeout, and returns a `ToolResult` or a typed `ToolError` and never raises |
| `tts.py`, `local_tts.py`, `stt.py`, `local_stt.py`, `natural_speech.py`, `word_timing.py` | Speech in and out (see [voice-pipeline.md](voice-pipeline.md)) |
| `db.py` | SQLite: turns, facts, tasks, usage ledger, devices |
| `admin.py` | The owner-only Server tab: health, redacted logs, prompt and memory editing |
| `persona.py` | The system prompt |

### A turn, step by step

1. Text arrives over the WebSocket (typed, or transcribed from audio).
2. **Addressee gate**: is this for me? If it's ambiguous, ask one short question and stop.
3. **Intents**: if the request matches a known shape, plan the tool calls directly.
4. Otherwise **context + LLM**: build the prompt, stream the model's answer, and run any tool calls it makes (usually 1-2 rounds).
5. **Tools** either run on the server (weather, news, memory...) or get **delegated to the client** as a `tool.call` with a deadline (`ui.*`, `vision.*`, `system.stats`). No client attached is a valid answer, not a crash.
6. **Speech**: the reply is split into sentences and synthesised one by one, so audio starts before the whole answer is ready. Word timings go along with it for the captions.
7. Everything (turn, tool log, cost) is written to SQLite. A restart loses nothing important, and `GET /v1/state` tells the truth after one.

### Design rules I tried to stick to

- **No tool raises into the turn loop.** A failure is a `ToolError` with a code from a closed set and one sentence Jarvis can say out loud.
- **Never claim what didn't happen.** "The window is open" is only said if the client acknowledged it.
- **Every upstream is mocked in tests.** The test suite never touches the network.
- **Spend is enforced on the server**, not trusted to the client.

## Desktop app (`desktop/`)

- **`src-tauri/`**: the Tauri 2 shell in Rust. It keeps the device token in Windows Credential Manager and does the token exchange itself, so the JS only ever sees short-lived access tokens. It also does all HTTP (one client, retries, proxy support, host fallback), screen capture, tray, global hotkeys, autostart and the updater.
- **`crates/jarvis-bridge`**: a small local HTTP bridge on 127.0.0.1 for the live flight feed.
- **`crates/jarvis-operator`**: a sandboxed helper for file/process actions behind an approval policy and an audit log.
- **`ui/`**: the HUD. Plain ES modules with no bundler. `index.html` is the base layout and `src/` adds the real-time client, captions (`teleprompter.js`), UI tools (`ui-tools.js`), Deskview, the Server tab and so on.

## Contracts

`docs/contracts/*.schema.json` are JSON Schemas for tool manifests, tool results, progress events, capabilities and the UI state snapshot. The server tests validate against them, so the server and client can't drift apart without a test failing.
