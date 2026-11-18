"""tools/run-pipelines.py: the profile preflight's endpoint probe.

A llama-server that run-all started with an API key (#53) answers ``/v1/models`` with 401 to a
request without the key. It still answers, so the probe reports it reachable. A local HTTP
server on 127.0.0.1 stands in for it.

    uv run pytest tools/tests/test_run_pipelines.py -q
"""

from __future__ import annotations

import importlib.util
import socket
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _load_run_pipelines():
    # The file name has a hyphen, so a plain import cannot reach it.
    if "run_pipelines" in sys.modules:
        return sys.modules["run_pipelines"]
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("run_pipelines", TOOLS_DIR / "run-pipelines.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


run_pipelines = _load_run_pipelines()


class _Unauthorized(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b'{"error": {"code": 401, "message": "Invalid API Key"}}'
        self.send_response(401)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: Any) -> None:
        return


@pytest.fixture
def keyed_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    for name in ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Unauthorized)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}"
    finally:
        server.shutdown()
        server.server_close()


def test_a_server_that_asks_for_a_key_is_reachable(keyed_server: str) -> None:
    assert run_pipelines._endpoint_ok(f"{keyed_server}/v1/models") is True


def test_a_port_nobody_listens_on_is_not_reachable() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    # The socket is closed: nothing listens there now.
    assert run_pipelines._endpoint_ok(f"http://127.0.0.1:{port}/v1/models", timeout=2) is False
