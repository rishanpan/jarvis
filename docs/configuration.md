# Configuration

The server reads everything from environment variables (`load_settings()` in `server/jarvis_v6/config.py`). Secrets are **not** environment variables. They live in small files that the variables point to, so they never end up in a unit file, a log or `ps` output.

## Core

| Variable | Default | Notes |
| --- | --- | --- |
| `JARVIS_HOST` / `JARVIS_PORT` | `127.0.0.1` / `8760` | loopback only, put a reverse proxy in front |
| `JARVIS_DATA_DIR` | `/opt/jarvis/data` | SQLite database and caches |
| `JARVIS_LOG_LEVEL` | `INFO` |  |
| `JARVIS_PUBLIC_HOSTS` | *(empty)* | comma-separated host names, used by the TLS certificate check on the health page |
| `JARVIS_ADMIN_DEVICES` | *(empty)* | device ids that may open the Server tab |

## Model

| Variable | Default | Notes |
| --- | --- | --- |
| `JARVIS_MODEL` | `deepseek/deepseek-v4.1-flash-1017` | any OpenRouter model with tool calling |
| `JARVIS_VISION_MODEL` | `google/gemini-2.5-flash` | desk camera / screen questions |
| `JARVIS_OPENROUTER_BASE` | `https://openrouter.ai/api/v1` |  |
| `JARVIS_SECRETS_FILE` | `/opt/jarvis/secrets/openrouter.env` | `OPENROUTER_API_KEY=...` |
| `JARVIS_MONTHLY_BUDGET_USD` | `5.0` | turns are refused once the ledger reaches this |
| `JARVIS_MOCK_UPSTREAM` | `false` | canned replies, no network; for tests and UI work |

## Speech

| Variable | Default | Notes |
| --- | --- | --- |
| `JARVIS_TTS_BACKEND` | `cloud` | `cloud` (OpenRouter, `hexgrad/kokoro-82m`) or `local` |
| `JARVIS_TTS_VOICE` | `am_onyx` |  |
| `JARVIS_TTS_SPEED` | `1.05` |  |
| `JARVIS_TTS_PACE_VARIATION` | `0.03` | small per-sentence speed variation so it sounds less flat |
| `JARVIS_TTS_FALLBACK_LOCAL` | `true` | fall back to the local engine if the cloud call fails |
| `JARVIS_LOCAL_TTS_URL` | `http://127.0.0.1:8790` | the local voice sidecar |
| `JARVIS_STT_BACKEND` | `auto` | local faster-whisper if the model is present, otherwise cloud |
| `JARVIS_STT_MODEL` | `openai/whisper-large-v3-turbo` | cloud STT model |
| `JARVIS_WHISPER_DIR` / `JARVIS_WHISPER_MODEL` | `/opt/jarvis/models/whisper` / `base.en` | local STT |
| `JARVIS_WHISPER_THREADS` | `2` |  |

## Integrations

Each one reports "not connected" (with the reason) until its credentials exist.

| Variable | Default |
| --- | --- |
| `JARVIS_SEARXNG_URL` | `http://127.0.0.1:8888` |
| `JARVIS_TAVILY_FILE` | `/opt/jarvis/secrets/tavily.env` (`TAVILY_API_KEY=...`) |
| `JARVIS_TAVILY_DAILY_CAP` / `JARVIS_SEARCH_MAX_PER_TURN` | `200` / `3` |
| `JARVIS_CALENDAR_CREDS_FILE` | `/opt/jarvis/secrets/google-calendar.json` |
| `JARVIS_DRIVE_CREDS_FILE` / `JARVIS_DRIVE_ROOT` | `/opt/jarvis/secrets/google-drive.json` / `Jarvis` |
| `JARVIS_SPOTIFY_CREDS_FILE` | `/opt/jarvis/secrets/spotify.json` |
| `JARVIS_NEWS_FEEDS` | built-in feed list if empty |
| `JARVIS_FLIGHTS_DISABLED` | `false` (aircraft come from adsb.lol / adsb.fi, keyless) |

## Auth

| Variable | Default |
| --- | --- |
| `JARVIS_ACCESS_TTL_S` | `900` |
| `JARVIS_TOKEN_TTL_DAYS` | `90` |
| `JARVIS_PAIRING_TTL_S` | `300` |
| `JARVIS_WS_TICKET_TTL_S` | `30` |
| `JARVIS_ADMIN_RATE_PER_MIN` / `JARVIS_ADMIN_WRITE_PER_MIN` | `60` / `20` |

## Desktop build-time settings

| Variable | Where |  |
| --- | --- | --- |
| `JARVIS_API_HOST` | compile time (`net.rs`) | your server, e.g. `https://jarvis.example.com` |
| `JARVIS_API_HOST_FALLBACK` | compile time | optional second address |
| `JARVIS_API_BASE` | run time | overrides both, handy for a staging server |
| `JARVIS_DEVICE_JSON` | `build-windows.sh` | device token to seal into a private build |
| `JARVIS_RELEASE_DIR` | `build-windows.sh` | where the installer gets copied |
