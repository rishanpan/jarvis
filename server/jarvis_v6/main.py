"""Entry point: `python -m jarvis_v6.main`.

Binds 127.0.0.1 only, by decision (no Tailscale, no Cloudflare, no public port
until Rishan says otherwise).
"""

from __future__ import annotations

import logging
import os

import uvicorn

from .api import create_app
from .config import load_settings


def main() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    app = create_app(settings)
    uvicorn.run(
        app,
        host=settings.host,
        port=settings.port,
        log_level=settings.log_level.lower(),
        access_log=False,
        proxy_headers=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
