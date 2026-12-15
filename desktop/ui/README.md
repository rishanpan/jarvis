# Jarvis UI

The HUD that runs inside the Tauri shell. It's plain ES modules with no bundler and no build step: `index.html` loads `src/main.js`, and that's it.

| Path | What |
| --- | --- |
| `index.html` | base layout, styles and the original HUD views (map, news, documents...) |
| `src/main.js` | boot, config, the WebSocket client and the voice loop wiring |
| `src/api.js`, `src/realtime.js` | REST and WebSocket clients (inside the shell, Rust attaches the token) |
| `src/ui-tools.js`, `src/ui-state.js` | the UI tools the model calls, and the snapshot of what's actually on screen |
| `src/teleprompter.js`, `src/audio.js`, `src/tts.js` | captions and audio playback |
| `src/deskview.js`, `src/detect.js`, `src/vision.js` | desk camera, local object detection, screen vision |
| `src/server.js`, `src/doctor.js`, `src/vault.js` | Server tab, diagnostics, credentials screen |
| `voice/` | microphone capture and the wake-word engine |
| `vendor/` | third-party libraries and models (see the root NOTICE) |
| `tools/dev-server.py` | static server + `/v1` proxy for working on the UI in a normal browser |

Run it in a browser:

```bash
python3 tools/dev-server.py --ui . --api http://127.0.0.1:8760 --port 8100
```

Config comes from `window.__JARVIS_CONFIG__` (set by the shell), then `./config.json` (gitignored), then `localStorage`.
