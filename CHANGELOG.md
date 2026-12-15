# Changelog

Only the versions that matter are listed here. Earlier versions lived in a private repo and I've squashed their history.

Jarvis started in 2019 as a small Python script with tkinter, the WolframAlpha API and pyttsx3. This is the 8th version, and this latest rewrite is the one I've been working on this term.

## 8.2.0 - 2026-12-15

First public release, shipped as-is.

- Live aircraft from adsb.lol, with adsb.fi as a fallback. No API key needed, and the old OpenSky source is gone.
- Arithmetic is answered directly, without a tool call.
- A refusal to rearrange windows no longer moves anything, and "both" means exactly two.
- The UI reports focus from what's actually on screen instead of assuming it.
- Server autonomy tools: read-only health, whitelisted service status, verified SQLite backup.
- Desk object detection runs locally in the browser (MediaPipe).
- Spotify and Google Calendar providers (each needs your own credentials).
- For the public repo: the server address, updater key and admin device id are now configuration instead of constants, the app identifier changed to `nl.rishanpancham.jarvis`, and deployment-specific paths moved to `/opt/jarvis`.

Known issues: see "Known limitations" in the README.

## 8.1

- Contracts for tool results, progress events and UI state (`docs/contracts`).
- UI tools: the model can open, close, arrange and focus windows.

## 8.0

- On-device wake word ("hey jarvis") and push-to-talk.
- Word-timed captions that follow the audio.
- Rewrote the Windows client on Tauri 2.

## 6.x - 7.x

- Server rewrite: FastAPI, the client-agnostic `/v1` API, SQLite memory, device pairing with short-lived access tokens, usage ledger with a monthly budget.
