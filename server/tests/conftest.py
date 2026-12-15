from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# Every test runs offline. The live path is scripts/live_smoke.sh, which is the
# only thing allowed to touch OpenRouter.
os.environ.setdefault("JARVIS_MOCK_UPSTREAM", "1")
# Two documentation-only hosts (RFC 2606 / RFC 5737) so the cert checks have
# something to report without pointing at a real server.
os.environ.setdefault("JARVIS_PUBLIC_HOSTS", "jarvis.example.com,203.0.113.10")


@pytest.fixture()
def settings(tmp_path):
    from jarvis_v6.config import load_settings

    return load_settings(
        {
            "data_dir": str(tmp_path / "data"),
            "secrets_file": str(tmp_path / "secrets" / "openrouter.env"),
        }
    )


@pytest.fixture()
def db(settings):
    from jarvis_v6.db import Database

    database = Database(settings.db_path)
    yield database
    database.close()


@pytest.fixture()
def registry():
    from jarvis_v6.tools import build_registry

    return build_registry()


@pytest.fixture()
def upstream(settings):
    from jarvis_v6.upstream import Upstream

    return Upstream(settings=settings)


@pytest.fixture()
def orchestrator(settings, db, registry, upstream):
    from jarvis_v6.addressee import AddresseeGate
    from jarvis_v6.llm import LLMClient
    from jarvis_v6.orchestrator import Orchestrator
    from jarvis_v6.tools.timer import TimerService
    from jarvis_v6.tts import SpeechCache, SpeechEngine

    llm = LLMClient(upstream)
    return Orchestrator(
        db=db,
        settings=settings,
        registry=registry,
        llm=llm,
        speech=SpeechEngine(upstream, SpeechCache(settings.tts_cache_dir)),
        gate=AddresseeGate(llm=llm),
        timers=TimerService(),
    )


@pytest.fixture()
def client(settings):
    from fastapi.testclient import TestClient

    from jarvis_v6.api import create_app

    app = create_app(settings)
    with TestClient(app) as test_client:
        yield test_client
