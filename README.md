# Jarvis

A voice-first desktop assistant I've been building for myself, inspired by the Jarvis from the Iron Man films and by Huw Prosser's Jarvis. You talk to it (or type), it answers out loud, and it can drive its own HUD: open a map, follow live aircraft, show the news, look at your desk through a webcam, and so on.

This is the 8th version of Jarvis. I've been building him from scratch since 2019. It started out as a simple Python script with a tkinter window, the WolframAlpha API and pyttsx3 for text-to-speech, and over the years it has grown into what it is now: a FastAPI server, an LLM through OpenRouter, faster-whisper for speech-to-text, Piper for the voice, and a Tauri HUD.

It's a hobby project, not a product. I'm a first-year Electrical Engineering student at TU Delft, and this latest rewrite took most of my evenings this term. It's on GitHub so other people can read the code and borrow bits of it. It's **not** a polished thing you install and forget about.

**Status: v8.2.0, shipped as-is.** It works day to day for me, but there are known open issues (see [Known limitations](#known-limitations)).

## A bit of history

- **2019**: I started building Jarvis from scratch.
- **The first version**: a simple Python script with tkinter, the WolframAlpha API and pyttsx3.
- **Version 8**: now a FastAPI server with an LLM through OpenRouter, faster-whisper, Piper and a Tauri HUD. 8.2.0 is the first public release.

![Main HUD](docs/screenshots/02-hud.png)

## What it does

- **Voice loop**: wake word ("hey jarvis") or push-to-talk, speech-to-text, an LLM turn with tool calls, then text-to-speech streamed back sentence by sentence, with captions that follow the audio.
- **Tools** the model can call: weather, news (RSS), web search (SearXNG / Tavily), live aircraft near you (adsb.lol, with adsb.fi as a fallback), a focus timer, resistor colour codes, board pinouts, a small fact memory, tasks, Google Calendar, Google Drive (a single `Jarvis` folder), Spotify, and read-only server health.
- **It drives its own UI**: the model can open, close and arrange windows, fly the map, switch map layers, track a flight, change the theme and so on, via a small set of UI tools. A reply only says a window is open if the client confirmed it.
- **Desk and screen vision**: send a webcam frame or a screenshot to a vision model, plus a fast in-browser object detector (MediaPipe) that needs no cloud call.
- **A Server tab** for the owner: spend, health, logs (redacted), the system prompt and the memory table.
- **Spend guard**: every LLM / TTS call goes into a usage ledger, and the server refuses turns once the monthly budget is used up.

## Screenshots

All of these come from the real UI running in headless Chrome against a local server with a mocked LLM (`JARVIS_MOCK_UPSTREAM=1`), so there's no real conversation in them.

| | |
|---|---|
| ![First run](docs/screenshots/01-welcome.png) First-run tour | ![Command bar](docs/screenshots/03-command-bar.png) Command bar (Ctrl+K) |
| ![Map](docs/screenshots/04-map.png) Map view | ![Map layers](docs/screenshots/05-map-layers.png) Map layers |
| ![News](docs/screenshots/06-news.png) News briefing | |

## Architecture

There's no agent framework. The server is plain Python on FastAPI, and the turn loop is written by hand (`orchestrator.py`). That way I can see and test every step.

```mermaid
flowchart LR
    subgraph Desktop["Windows desktop app (Tauri 2)"]
        UI["HUD (static JS, no bundler)"]
        Wake["Wake word (openWakeWord, ONNX in WASM)"]
        Shell["Rust shell: auth, HTTP, screen capture,\nflight bridge, tray, hotkeys"]
        UI <--> Shell
        Wake --> UI
    end

    subgraph Server["Server (Python, FastAPI + uvicorn)"]
        API["/v1 REST + WebSocket"]
        Orch["Turn loop: addressee gate → intents →\ncontext → LLM → tools → speech"]
        Tools["Tool registry (JSON Schema)"]
        DB[("SQLite: turns, facts,\ntasks, usage, devices")]
        STT["STT: faster-whisper"]
        TTS["TTS: Piper (local) or cloud"]
        API --> Orch --> Tools
        Orch --> DB
        Orch --> STT
        Orch --> TTS
    end

    Shell -- "HTTPS / WSS, device token" --> API
    Orch -- "httpx, streaming" --> OR["OpenRouter (LLM + vision)"]
    Tools --> Ext["Weather, RSS, SearXNG/Tavily,\nadsb.lol, Google, Spotify"]
    Tools -- "client-delegated tools\n(ui.*, vision.*, system.stats)" --> Shell
```

More detail is in [docs/architecture.md](docs/architecture.md) and [docs/voice-pipeline.md](docs/voice-pipeline.md).

## Repository layout

```
server/            Python backend (package: jarvis_v6, a leftover name from the v6 rewrite)
  jarvis_v6/       API, turn loop, tools, auth, DB, speech
  tests/           pytest suite, fully offline (every upstream is mocked)
  scripts/         small helper scripts (backup, a fake desktop client, e2e)
  deploy/          example systemd unit
desktop/           Windows client
  src-tauri/       Tauri 2 shell (Rust), NSIS installer config
  crates/          jarvis-bridge (local flight bridge), jarvis-operator (sandboxed file/process helper)
  ui/              the HUD: plain ES modules, vendored libs, fonts
  scripts/         build-windows.sh (cross-compiles from Linux with cargo-xwin)
docs/              architecture, setup, configuration, voice pipeline, JSON contracts
```

## Quick start

### Server (Linux)

```bash
cd server
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
# optional, for local speech-to-text and Piper TTS:
.venv/bin/pip install -r requirements-voice.txt

# run the tests (offline, no API key needed)
.venv/bin/python -m pytest -q

# run it locally with a mocked LLM
mkdir -p data secrets && touch secrets/openrouter.env
JARVIS_DATA_DIR=./data JARVIS_SECRETS_FILE=./secrets/openrouter.env \
JARVIS_MOCK_UPSTREAM=1 .venv/bin/python -m jarvis_v6.main
```

For a real deployment, copy [`server/.env.example`](server/.env.example), put your OpenRouter key in the secrets file, and use the example unit in `server/deploy/`. The server listens on 127.0.0.1 only, so you need a reverse proxy with TLS (I use Caddy) in front of it. See [docs/setup.md](docs/setup.md).

Pair a client:

```bash
.venv/bin/python -m jarvis_v6.cli pair --name "my desktop"   # prints a one-time code
```

### Windows client

There's no prebuilt public installer. Builds bake in the server address and can carry a device token, so I don't publish mine. Build your own:

```bash
cd desktop
npm install
JARVIS_API_HOST=https://your-server.example.com ./scripts/build-windows.sh
```

The script cross-compiles for `x86_64-pc-windows-msvc` from Linux and writes an NSIS installer. For UI work you don't need Rust at all: serve `desktop/ui` with `desktop/ui/tools/dev-server.py` and open it in a browser. Details are in [docs/setup.md](docs/setup.md).

## Configuration

Everything goes through environment variables, and secrets live in separate files that are never committed. The full list is in [docs/configuration.md](docs/configuration.md). The ones you'll actually touch:

| Variable | Default | |
|---|---|---|
| `JARVIS_MODEL` | `deepseek/deepseek-v4.1-flash-1017` | any OpenRouter chat model with tool calling |
| `JARVIS_VISION_MODEL` | `google/gemini-2.5-flash` | used for desk/screen vision |
| `JARVIS_SECRETS_FILE` | `/opt/jarvis/secrets/openrouter.env` | contains `OPENROUTER_API_KEY=...` |
| `JARVIS_MONTHLY_BUDGET_USD` | `5.0` | hard monthly cap, enforced server-side |
| `JARVIS_TTS_BACKEND` | `cloud` | `local` uses Piper |

## Known limitations

This is v8.2.0 shipped as it stood. In my own end-to-end test run (101 spoken/typed scenarios against the live server) it passed 84. The open issues are real:

- **Screen and desk vision tool calls** don't always fire. The model sometimes answers instead of calling `vision.screen` / `vision.desk`.
- **"Forget that…"** memory requests don't always delete the right fact.
- **Latency**: some multi-tool turns go past the budget I set myself (a few seconds to first audio).
- **Flight data**: the adsb.lol feed works, but the end-to-end flight test was still blocked when I froze this version.
- A desktop z-order fix (focused window raised above the others) didn't make it into this build.
- The installer is unsigned, so Windows SmartScreen will warn about it.
- Windows only on the client side. The server is Linux only (systemd, no Docker).

## Tests

```bash
cd server && .venv/bin/python -m pytest -q
```

About 660 tests, all offline. The Rust crates have their own unit tests (`cargo test` in `desktop/src-tauri` and `desktop/crates/*`).

## License

Apache License 2.0, see [LICENSE](LICENSE). Some vendored third-party files keep their own licenses, listed in [NOTICE](NOTICE). In particular the pretrained wake-word models are **not** Apache-2.0.
