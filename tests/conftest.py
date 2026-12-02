"""Shared fixtures: a local HTTP server with programmable routes (no internet needed)."""

from __future__ import annotations

import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

FIXTURES = Path(__file__).parent / "fixtures"

# Minimal byte strings that pass magic-number sniffing.
PNG_BYTES = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
JPEG_BYTES = b"\xff\xd8\xff\xe0" + b"\x00" * 64


class _Routes(dict):
    """path -> (status, content_type, body_bytes, extra_headers)"""

    def add(self, path, body, status=200, content_type="text/html; charset=utf-8", headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self[path] = (status, content_type, body, headers or {})


@pytest.fixture
def server():
    routes = _Routes()
    hits: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            hits.append(self.path)
            status, ctype, body, headers = routes.get(
                self.path, (404, "text/plain", b"not found", {})
            )
            self.send_response(status)
            if ctype:
                self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{httpd.server_address[1]}"
    try:
        yield base, routes, hits
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def fast_config(tmp_path):
    """ScrapeConfig suitable for local tests: no delays, no retries, private hosts allowed."""
    from scrape import ScrapeConfig

    return ScrapeConfig(
        out_root=tmp_path / "out",
        min_delay=0.0,
        max_delay=0.0,
        max_retries=0,
        timeout=5,
        render="never",
        allow_private_hosts=True,
        log=lambda msg: None,
    )


def read_fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")
