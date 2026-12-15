# Setup

## Server

I run it on a small 4-core Linux VPS with systemd. Python 3.12 or newer.

```bash
sudo useradd --system --home /opt/jarvis jarvis
sudo mkdir -p /opt/jarvis/{data,secrets,models}
sudo git clone https://github.com/<you>/jarvis /opt/jarvis/app
cd /opt/jarvis
sudo python3 -m venv .venv
sudo .venv/bin/pip install -r app/server/requirements.txt
sudo .venv/bin/pip install -r app/server/requirements-voice.txt   # optional

sudo cp app/server/.env.example jarvis.env        # then edit it
sudo cp app/server/secrets.example/openrouter.env.example secrets/openrouter.env
sudo chmod 600 secrets/*.env && sudo chown -R jarvis:jarvis /opt/jarvis

sudo cp app/server/deploy/jarvis.service.example /etc/systemd/system/jarvis.service
sudo systemctl daemon-reload && sudo systemctl enable --now jarvis
curl -s http://127.0.0.1:8760/v1/health
```

The server only binds to 127.0.0.1. Put a reverse proxy with TLS in front of it. A minimal Caddyfile:

```
jarvis.example.com {
    reverse_proxy 127.0.0.1:8760
}
```

### Pairing a device

```bash
sudo -u jarvis /opt/jarvis/.venv/bin/python -m jarvis_v6.cli pair --name "my desktop"
```

This prints a one-time code that's valid for 5 minutes. Enter it in the app's pairing screen. To give that device the Server tab, add its id (`jarvis_v6.cli devices`) to `JARVIS_ADMIN_DEVICES`.

### Web search (optional)

Web search can use a self-hosted SearXNG instance (`JARVIS_SEARXNG_URL`) and/or Tavily if you add a key (`JARVIS_TAVILY_FILE`, capped per day by `JARVIS_TAVILY_DAILY_CAP`).

## Windows client

### Build from Linux

The build cross-compiles for Windows with `cargo-xwin`. You need Rust (with the `x86_64-pc-windows-msvc` target), Node 20+, `cargo-xwin`, `nsis`, `lld`, `llvm` and `clang`. `./scripts/build-windows.sh --check` tells you what's missing.

```bash
cd desktop
npm install
export JARVIS_API_HOST=https://jarvis.example.com
# optional: export JARVIS_API_HOST_FALLBACK=https://<your server IP>
./scripts/build-windows.sh
```

- Put your own updater public key in `src-tauri/tauri.conf.json` (`plugins.updater.pubkey`) and your private key in `desktop/secrets/updater.key` (gitignored) if you want auto-updates. Also change the updater endpoint.
- If `desktop/secrets/device.json` exists, the build seals that device token into the installer so the app starts paired. **Never publish an installer built like that.**

The installer is per-user (no admin needed) and unsigned, so SmartScreen will say "Windows protected your PC". Click *More info → Run anyway*.

### UI only, in a browser

```bash
cd desktop/ui
python3 tools/dev-server.py --ui . --api http://127.0.0.1:8760 --port 8100
# open http://127.0.0.1:8100
```

The dev server proxies `/v1` to the API, so the page gets the same-origin behaviour it has in the real app. Shell-only features (screen capture, hotkeys, tray) are not available in a browser.
