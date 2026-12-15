#!/usr/bin/env python3
"""Dev server: static UI + reverse proxy for /v1, including WebSocket upgrade.

Why this exists: jarvis-v6 answers no CORS headers, so a webview whose origin is
not the API origin cannot call it. In the shipped app the fix is either CORS on
the server or doing HTTP/WS in Rust; meanwhile this proxy gives the
UI the same-origin behaviour it will have in production, so the wiring can be
tested for real instead of being assumed.

    python3 tools/dev-server.py --ui . --api http://127.0.0.1:8761 --port 8100

It serves files from --ui and forwards /v1/* to --api. No caching, no auth of its
own: it is a development tool and binds to 127.0.0.1 only.
"""
from __future__ import annotations

import argparse
import http.server
import socket
import socketserver
import sys
import urllib.error
import urllib.request
from pathlib import Path

API = "http://127.0.0.1:8761"
ROOT = Path(".")

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "host", "content-length",
}


class Handler(http.server.SimpleHTTPRequestHandler):
    def end_headers(self):
        # A dev server must never let the browser serve yesterday's module.
        self.send_header("Cache-Control", "no-store")
        super().end_headers()

    protocol_version = "HTTP/1.1"

    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def log_message(self, fmt, *args):  # keep the console for errors only
        if args and str(args[1]).startswith(("4", "5")):
            sys.stderr.write("proxy %s\n" % (fmt % args))

    def _is_api(self) -> bool:
        return self.path.startswith("/v1/")

    def _proxy(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else None
        request = urllib.request.Request(API + self.path, data=body, method=method)
        for key, value in self.headers.items():
            if key.lower() not in HOP_BY_HOP:
                request.add_header(key, value)
        try:
            with urllib.request.urlopen(request, timeout=120) as response:
                payload = response.read()
                self.send_response(response.status)
                for key, value in response.headers.items():
                    if key.lower() not in HOP_BY_HOP:
                        self.send_header(key, value)
                # Same-origin for the browser: this is the whole point.
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)
        except urllib.error.HTTPError as error:
            payload = error.read()
            self.send_response(error.code)
            for key, value in error.headers.items():
                if key.lower() not in HOP_BY_HOP:
                    self.send_header(key, value)
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        except Exception as error:  # noqa: BLE001
            message = f"proxy error: {error}".encode()
            self.send_response(502)
            self.send_header("Content-Type", "text/plain")
            self.send_header("Content-Length", str(len(message)))
            self.end_headers()
            self.wfile.write(message)

    def do_GET(self):  # noqa: N802
        if self._is_api():
            if self.headers.get("Upgrade", "").lower() == "websocket":
                return self._tunnel()
            return self._proxy("GET")
        return super().do_GET()

    def _tunnel(self) -> None:
        """Pipe the WebSocket upgrade through, preserving already-buffered bytes.

        The first version used raw sockets and lost the client's hello frame: it
        had already been read into `self.rfile`'s buffer while the headers were
        parsed, so the server closed the socket with 4400 and the UI looked dead.
        Reading from rfile/wfile (and flushing) keeps those bytes in order.
        """
        from urllib.parse import urlsplit
        import threading

        parts = urlsplit(API)
        upstream = socket.create_connection((parts.hostname, parts.port or 80), timeout=30)
        lines = [f"GET {self.path} HTTP/1.1"]
        for key, value in self.headers.items():
            if key.lower() == "host":
                lines.append(f"Host: {parts.netloc}")
            else:
                lines.append(f"{key}: {value}")
        upstream.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())

        def up():
            try:
                while True:
                    chunk = self.rfile.read1(65536)
                    if not chunk:
                        break
                    upstream.sendall(chunk)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    upstream.shutdown(socket.SHUT_WR)
                except OSError:
                    pass

        def down():
            try:
                while True:
                    chunk = upstream.recv(65536)
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except (OSError, ValueError):
                pass

        thread = threading.Thread(target=up, daemon=True)
        thread.start()
        down()
        thread.join(timeout=5)
        upstream.close()
        self.close_connection = True

    def do_POST(self):  # noqa: N802
        if self._is_api():
            return self._proxy("POST")
        self.send_error(405)

    def do_DELETE(self):  # noqa: N802
        if self._is_api():
            return self._proxy("DELETE")
        self.send_error(405)

    def do_PATCH(self):  # noqa: N802
        if self._is_api():
            return self._proxy("PATCH")
        self.send_error(405)

    # WebSockets: terminate Upgrade here and pipe bytes both ways. The client
    # thinks it is talking to the same origin, so no Origin/CORS question arises.
    def do_OPTIONS(self):  # noqa: N802
        if self._is_api():
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Headers", "authorization,content-type")
            self.send_header("Access-Control-Allow-Methods", "GET,POST,DELETE,PATCH")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(405)


class Proxy(http.server.SimpleHTTPRequestHandler):
    pass


class ThreadedServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main() -> int:
    global API, ROOT
    parser = argparse.ArgumentParser()
    parser.add_argument("--ui", default=".")
    parser.add_argument("--api", default="http://127.0.0.1:8761")
    parser.add_argument("--port", type=int, default=8100)
    args = parser.parse_args()
    API = args.api.rstrip("/")
    ROOT = Path(args.ui).resolve()
    server = ThreadedServer(("127.0.0.1", args.port), Handler)
    print(f"serving {ROOT} on http://127.0.0.1:{args.port}  (api -> {API})", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
