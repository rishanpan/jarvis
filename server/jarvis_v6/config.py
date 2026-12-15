"""Runtime configuration for the Jarvis v6 API.

Everything comes from the environment so that the same artefact runs under the
systemd unit, under pytest, and on a developer laptop. Secrets are read from a
file, never from the environment of the unit, so `systemctl show` cannot leak
them.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

BUILD_VERSION = "8.2.0"
SCHEMA_VERSION = 1

DEFAULT_MODEL = "deepseek/deepseek-v4.1-flash-1017"
DEFAULT_TTS_MODEL = "hexgrad/kokoro-82m"
DEFAULT_TTS_VOICE = "am_onyx"
DEFAULT_STT_MODEL = "openai/whisper-large-v3-turbo"
# Cheapest vision route on OpenRouter that reads a 1024 px frame well enough to
# name a part and box it. Overridable per deployment; measured price per call
# gets written down rather than being guessed here.
DEFAULT_VISION_MODEL = "google/gemini-2.5-flash"
DEFAULT_SEARXNG_URL = "http://127.0.0.1:8888"
# Only these device ids get the admin scope (Server tab). It is a setting rather
# than a constant so a replacement laptop can be granted it without a code change.
DEFAULT_ADMIN_DEVICES: tuple[str, ...] = ()  # set JARVIS_ADMIN_DEVICES to your own device id(s)
ADMIN_SCOPE = "admin"


def _env_str(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return float(raw)


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def read_secret_file(path: Path) -> dict[str, str]:
    """Parse a KEY=value file. Missing or unreadable is not an error here.

    The API must start without a key so that `/v1/health` answers and the
    failure is a typed `not_configured` tool error rather than a crash loop.
    """
    values: dict[str, str] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return values
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        values[key.strip()] = value.strip().strip('"').strip("'")
    return values


@dataclass(frozen=True)
class Limits:
    """Per-device and per-turn ceilings from the plan (§4.5, §1.5, Section B §8)."""

    max_sockets_per_device: int = 2
    max_turns_in_flight: int = 1
    turn_deadline_s: float = 45.0
    brain_timeout_s: float = 30.0
    tool_calls_per_turn: int = 8
    utterance_max_bytes: int = 2 * 1024 * 1024
    utterance_max_seconds: float = 15.0
    utterance_per_minute: int = 6
    commands_per_second: float = 10.0
    command_burst: int = 30
    replay_events: int = 2000
    replay_seconds: float = 300.0
    frame_max_bytes: int = 256 * 1024


@dataclass(frozen=True)
class Budgets:
    """The 6,000-token context budget from Section F §2.3 (tokens, estimated)."""

    system: int = 700
    tools: int = 900
    facts: int = 500
    tasks: int = 200
    summary: int = 600
    recent_turns: int = 2000
    current: int = 1000
    total: int = 6000
    # V8.2: 400 was chosen for short spoken replies, but a complex map or tool
    # prompt can spend it before writing a word; the turn then had no reply at
    # all. 700 leaves room for the reasoning and the one-sentence answer.
    max_output_tokens: int = 700
    spoken_reply_chars: int = 420

    def as_dict(self) -> dict[str, int]:
        return {
            "system": self.system,
            "tools": self.tools,
            "facts": self.facts,
            "tasks": self.tasks,
            "summary": self.summary,
            "recent_turns": self.recent_turns,
            "current": self.current,
            "total": self.total,
        }


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    secrets_file: Path
    host: str
    port: int
    model: str
    tts_model: str
    tts_voice: str
    tts_backend: str
    stt_model: str
    openrouter_base: str
    monthly_budget_usd: float
    token_ttl_days: int
    access_ttl_s: int
    ws_ticket_ttl_s: int
    pairing_ttl_s: int
    mock_upstream: bool
    flights_enabled: bool
    log_level: str
    limits: Limits = field(default_factory=Limits)
    budgets: Budgets = field(default_factory=Budgets)
    secrets: dict[str, str] = field(default_factory=dict)
    # --- v7 additions (all defaulted, so every existing Settings() still builds) ---
    searxng_url: str = DEFAULT_SEARXNG_URL
    vision_model: str = DEFAULT_VISION_MODEL
    tavily_file: Path = Path("/opt/jarvis/secrets/tavily.env")
    drive_creds_file: Path = Path("/opt/jarvis/secrets/google-drive.json")
    drive_root_name: str = "Jarvis"
    # B-16: a disconnected Drive must say so, never show invented files. The mock
    # stays for tests and for a demo instance, and only when explicitly asked.
    drive_allow_mock: bool = False
    search_max_per_turn: int = 3
    tavily_daily_cap: int = 200
    admin_devices: tuple[str, ...] = DEFAULT_ADMIN_DEVICES
    admin_rate_per_min: int = 60
    admin_write_per_min: int = 20
    # Hostnames the health tab checks certificates for: the public name and the
    # IP fallback, both of which Caddy serves.
    public_hosts: tuple[str, ...] = ()
    service_units: tuple[str, ...] = ("jarvis-v6.service", "caddy.service", "searxng.service")
    # --- v8 voice (P0-1/P0-2). All defaulted, so an older Settings() still builds.
    # `auto` uses the local Whisper when the model is on disk, the cloud when
    # there is a key, and reports what is missing when neither is true.
    stt_backend: str = "auto"
    whisper_dir: Path = Path("/opt/jarvis/models/whisper")
    whisper_model: str = "base.en"
    whisper_threads: int = 2
    local_tts_url: str = "http://127.0.0.1:8790"
    # P0-2 DECISION: cloud Kokoro is the voice; the local model is the automatic
    # fallback so a reply is never silent. Kokoro takes no `speed` parameter, so
    # speed is applied to the audio server-side (tts_speed) and the client only
    # plays it.
    tts_fallback_local: bool = True
    # Ask the provider for word timings. Kokoro's endpoints advertise
    # `supported_parameters: []`, but the 5b probe against hexgrad/kokoro-82m
    # returned HTTP 200 *with* timestamps on 8 Dec, so this is on: SpeechEngine
    # stops asking after the first explicit refusal instead of paying a 404 on
    # every phrase.
    tts_timestamps: bool = True
    # P0-2 natural-v2: slightly faster than natural speech reads as a real person
    # rather than an announcer. Rishan picked 1.05 by ear on 9 Dec from the three
    # rendered variants; the videos measure 146 Hz / 171 wpm, and 1.10 was the
    # closest number but a shade quick for him. Applied to the audio by
    # audio_time.stretch_pcm16, pitch preserved.
    tts_speed: float = 1.05
    # How far each phrase may wander around that speed (0 disables it): a
    # metronome reads as a machine, +/- 3 % reads as life.
    tts_pace_variation: float = 0.03
    # A turn that has to call a tool before it can answer spends one model round
    # on the call and a second on the sentence that describes it. The first sound
    # used to wait for both (the B1 multi-turn rows: 5.4-10.4 s against a
    # 6.5 s budget). One short acknowledgement, spoken the moment a tool call goes
    # out, puts first audio inside a second without inventing any answer.
    ack_tool_calls: bool = True

    # --- v8.1 server providers (W4). All defaulted, so every existing Settings()
    # still builds, and a missing file is a `not_configured` tool error rather
    # than a crash. The real client is chosen by the presence of each file.
    calendar_creds_file: Path = Path("/opt/jarvis/secrets/google-calendar.json")
    calendar_allow_mock: bool = False
    spotify_creds_file: Path = Path("/opt/jarvis/secrets/spotify.json")
    spotify_allow_mock: bool = False
    # "NOS=https://...,BBC=https://..." overrides the built-in news feeds, so a
    # briefing draws from whatever the deployment configured.
    news_feeds: str = ""

    # ---- derived ----
    @property
    def db_path(self) -> Path:
        return self.data_dir / "jarvis.sqlite3"

    @property
    def tts_cache_dir(self) -> Path:
        return self.data_dir / "tts-cache"

    @property
    def media_dir(self) -> Path:
        return self.data_dir / "media"

    @property
    def api_key(self) -> Optional[str]:
        key = self.secrets.get("OPENROUTER_API_KEY", "").strip()
        if not key or key.startswith("PLACEHOLDER"):
            return None
        return key

    @property
    def has_key(self) -> bool:
        return self.api_key is not None

    @property
    def adsb_key(self) -> Optional[str]:
        """adsb.lol's optional key, read at call time.

        Keyless works but is metered at 500 requests/day per IP and its operators
        ask automated clients to use a key (W39 licence note). Free tiers: 1000/day
        on request. Empty or placeholder means keyless, which is still allowed.
        """
        value = (self.secrets.get("ADSB_LOL_API_KEY") or "").strip()
        if not value or value.startswith("PLACEHOLDER"):
            return None
        return value

    @property
    def tavily_key(self) -> Optional[str]:
        """Read at call time, never at import: the file may land after boot."""
        value = (read_secret_file(self.tavily_file).get("TAVILY_API_KEY") or "").strip()
        if not value or value.startswith("PLACEHOLDER"):
            return None
        return value

    @property
    def has_drive_credentials(self) -> bool:
        try:
            return self.drive_creds_file.stat().st_size > 0
        except OSError:
            return False

    @property
    def ws_url_path(self) -> str:
        return "/v1/ws"


def load_settings(overrides: Optional[dict] = None) -> Settings:
    overrides = overrides or {}
    data_dir = Path(overrides.get("data_dir") or _env_str("JARVIS_DATA_DIR", "/opt/jarvis/data"))
    secrets_file = Path(
        overrides.get("secrets_file")
        or _env_str("JARVIS_SECRETS_FILE", "/opt/jarvis/secrets/openrouter.env")
    )
    settings = Settings(
        data_dir=data_dir,
        secrets_file=secrets_file,
        host=_env_str("JARVIS_HOST", "127.0.0.1"),
        port=_env_int("JARVIS_PORT", 8760),
        model=_env_str("JARVIS_MODEL", DEFAULT_MODEL),
        tts_model=_env_str("JARVIS_TTS_MODEL", DEFAULT_TTS_MODEL),
        tts_voice=_env_str("JARVIS_TTS_VOICE", DEFAULT_TTS_VOICE),
        tts_backend=_env_str("JARVIS_TTS_BACKEND", "cloud"),
        tts_fallback_local=_env_bool("JARVIS_TTS_FALLBACK_LOCAL", True),
        tts_timestamps=_env_bool("JARVIS_TTS_TIMESTAMPS", True),
        tts_speed=_env_float("JARVIS_TTS_SPEED", 1.05),
        tts_pace_variation=_env_float("JARVIS_TTS_PACE_VARIATION", 0.03),
        stt_model=_env_str("JARVIS_STT_MODEL", DEFAULT_STT_MODEL),
        stt_backend=_env_str("JARVIS_STT_BACKEND", "auto"),
        whisper_dir=Path(_env_str("JARVIS_WHISPER_DIR", "/opt/jarvis/models/whisper")),
        whisper_model=_env_str("JARVIS_WHISPER_MODEL", "base.en"),
        whisper_threads=_env_int("JARVIS_WHISPER_THREADS", 2),
        local_tts_url=_env_str("JARVIS_LOCAL_TTS_URL", "http://127.0.0.1:8790"),
        openrouter_base=_env_str("JARVIS_OPENROUTER_BASE", "https://openrouter.ai/api/v1"),
        monthly_budget_usd=_env_float("JARVIS_MONTHLY_BUDGET_USD", 5.0),
        token_ttl_days=_env_int("JARVIS_TOKEN_TTL_DAYS", 90),
        access_ttl_s=_env_int("JARVIS_ACCESS_TTL_S", 900),
        ws_ticket_ttl_s=_env_int("JARVIS_WS_TICKET_TTL_S", 30),
        pairing_ttl_s=_env_int("JARVIS_PAIRING_TTL_S", 300),
        mock_upstream=_env_bool("JARVIS_MOCK_UPSTREAM", False),
        # W39: flights are on by default. The old gate existed because OpenSky's
        # terms want a written agreement for a live product; the tool now reads
        # the keyless adsb.lol feed (adsb.fi as fallback), so that gate is gone.
        # JARVIS_FLIGHTS_ENABLED was that gate and is retired: a live env that
        # still carries =false must not silence the feed. JARVIS_FLIGHTS_DISABLED
        # is the operator's switch now.
        flights_enabled=not _env_bool("JARVIS_FLIGHTS_DISABLED", False),
        log_level=_env_str("JARVIS_LOG_LEVEL", "INFO"),
        secrets=read_secret_file(secrets_file),
        searxng_url=_env_str("JARVIS_SEARXNG_URL", DEFAULT_SEARXNG_URL),
        vision_model=_env_str("JARVIS_VISION_MODEL", DEFAULT_VISION_MODEL),
        tavily_file=Path(
            overrides.get("tavily_file")
            or _env_str("JARVIS_TAVILY_FILE", "/opt/jarvis/secrets/tavily.env")
        ),
        drive_creds_file=Path(
            overrides.get("drive_creds_file")
            or _env_str("JARVIS_DRIVE_CREDS_FILE", "/opt/jarvis/secrets/google-drive.json")
        ),
        drive_root_name=_env_str("JARVIS_DRIVE_ROOT", "Jarvis"),
        drive_allow_mock=_env_bool("JARVIS_DRIVE_MOCK", False),
        calendar_creds_file=Path(
            overrides.get("calendar_creds_file")
            or _env_str("JARVIS_CALENDAR_CREDS_FILE", "/opt/jarvis/secrets/google-calendar.json")
        ),
        calendar_allow_mock=_env_bool("JARVIS_CALENDAR_MOCK", False),
        spotify_creds_file=Path(
            overrides.get("spotify_creds_file")
            or _env_str("JARVIS_SPOTIFY_CREDS_FILE", "/opt/jarvis/secrets/spotify.json")
        ),
        spotify_allow_mock=_env_bool("JARVIS_SPOTIFY_MOCK", False),
        news_feeds=_env_str("JARVIS_NEWS_FEEDS", ""),
        search_max_per_turn=_env_int("JARVIS_SEARCH_MAX_PER_TURN", 3),
        tavily_daily_cap=_env_int("JARVIS_TAVILY_DAILY_CAP", 200),
        admin_devices=tuple(
            part.strip()
            for part in _env_str(
                "JARVIS_ADMIN_DEVICES", ",".join(DEFAULT_ADMIN_DEVICES)
            ).split(",")
            if part.strip()
        ),
        admin_rate_per_min=_env_int("JARVIS_ADMIN_RATE_PER_MIN", 60),
        admin_write_per_min=_env_int("JARVIS_ADMIN_WRITE_PER_MIN", 20),
        public_hosts=tuple(
            part.strip()
            for part in _env_str("JARVIS_PUBLIC_HOSTS", ",".join(())).split(",")
            if part.strip()
        ),
        service_units=tuple(
            part.strip()
            for part in _env_str(
                "JARVIS_SERVICE_UNITS", "jarvis-v6.service,caddy.service,searxng.service"
            ).split(",")
            if part.strip()
        ),
    )
    return settings
