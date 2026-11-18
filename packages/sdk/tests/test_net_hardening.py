"""DNS rebinding and proxy hardening (#53): ``polder_sdk.net`` and the shared clients.

- ``loopback_hosts_only`` answers 400 to a request whose ``Host`` is not a loopback name.
- The inference, embedding and VLM clients never hand a request for a loopback server to a
  proxy from the environment: two local HTTP servers stand in for the model server and for a
  proxy that ``HTTP_PROXY`` names, and the proxy must see nothing.
- A remote server the user opted in to (``192.0.2.10``, RFC 5737) is still reached through the
  environment's proxy: the local recording proxy gets the request, so nothing leaves the
  machine. Everything listens on 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import json
import threading
import urllib.error
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from polder_sdk import net
from polder_sdk.embedding_client import EmbeddingClient
from polder_sdk.inference_client import AsyncInferenceClient, InferenceClient
from polder_sdk.vlm_ocr import VlmOcrClient, VlmOcrError

starlette = pytest.importorskip("starlette")

from starlette.applications import Starlette  # noqa: E402
from starlette.requests import Request  # noqa: E402
from starlette.responses import JSONResponse  # noqa: E402
from starlette.routing import Route  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

# --- Host allow-list ---------------------------------------------------------------------


def _search(request: Request) -> JSONResponse:
    return JSONResponse({"hits": ["from the documents"]})


def _healthz(request: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


def _agent_app(started: list[bool] | None = None) -> Starlette:
    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        if started is not None:
            started.append(True)
        yield

    return Starlette(
        routes=[Route("/search", _search, methods=["POST"]), Route("/healthz", _healthz)],
        lifespan=lifespan,
    )


@pytest.fixture
def client() -> Iterator[TestClient]:
    with TestClient(net.loopback_hosts_only(_agent_app(), "127.0.0.1")) as c:
        yield c


@pytest.mark.parametrize(
    "host", ["127.0.0.1:7777", "localhost:7777", "LOCALHOST:7777", "[::1]:7777", "127.0.0.1"]
)
def test_a_loopback_host_reaches_the_service(client: TestClient, host: str) -> None:
    assert client.post("/search", json={"q": "x"}, headers={"host": host}).status_code == 200
    assert client.get("/healthz", headers={"host": host}).status_code == 200


@pytest.mark.parametrize(
    "host",
    [
        "evil.example:3000",
        "evil.example:7777",
        "127.0.0.1.evil.example:7777",
        "localhost.example.com:7777",
        "192.0.2.10:7777",
        "0.0.0.0:7777",
    ],
)
def test_another_host_is_refused(client: TestClient, host: str) -> None:
    search = client.post("/search", json={"q": "x"}, headers={"host": host})
    assert search.status_code == 400
    assert "from the documents" not in search.text
    assert client.get("/healthz", headers={"host": host}).status_code == 400


def test_another_loopback_bind_address_is_accepted_only_for_that_service() -> None:
    assert "127.0.0.2" in net.loopback_host_names("127.0.0.2")
    assert "127.0.0.2" not in net.loopback_host_names("127.0.0.1")
    assert net.loopback_host_names("0.0.0.0") == list(net.LOOPBACK_HOST_NAMES)
    with TestClient(net.loopback_hosts_only(_agent_app(), "127.0.0.2")) as c:
        assert c.get("/healthz", headers={"host": "127.0.0.2:7777"}).status_code == 200


def test_the_app_keeps_its_lifespan_and_is_not_changed() -> None:
    started: list[bool] = []
    app = _agent_app(started)
    with TestClient(net.loopback_hosts_only(app)):
        assert started == [True]
    # The wrapped app itself is untouched: other users of it (tests) see no Host check.
    with TestClient(app) as c:
        assert c.get("/healthz").status_code == 200


# --- No proxy for local servers -----------------------------------------------------------


class _Recorder(ThreadingHTTPServer):
    """A local HTTP server that records the request lines it gets and answers ``body``."""

    def __init__(self, status: int, body: dict[str, Any]) -> None:
        self.seen: list[str] = []
        self.status = status
        self.body = json.dumps(body).encode("utf-8")
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                recorder.seen.append(f"{self.command} {self.path}")
                length = int(self.headers.get("Content-Length") or 0)
                if length:
                    self.rfile.read(length)
                self.send_response(recorder.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(recorder.body)))
                self.end_headers()
                self.wfile.write(recorder.body)

            do_GET = _answer
            do_POST = _answer

            def log_message(self, *args: Any) -> None:
                return

        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"


@pytest.fixture
def servers(monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[_Recorder, _Recorder]]:
    """(model server, proxy): the environment sends HTTP through the proxy."""
    model = _Recorder(200, {"response": "text from the image", "status": "ok"})
    proxy = _Recorder(502, {"error": "the proxy must not be used"})
    threads = [threading.Thread(target=s.serve_forever, daemon=True) for s in (model, proxy)]
    for t in threads:
        t.start()
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, proxy.url)
    # urllib.request.urlopen caches its opener, with the proxies of the environment it was
    # first built in: start from none, so it reads this environment.
    monkeypatch.setattr(urllib.request, "_opener", None)
    try:
        yield model, proxy
    finally:
        for s in (model, proxy):
            s.shutdown()
            s.server_close()


def test_the_environment_proxy_is_in_effect_for_a_default_opener(
    servers: tuple[_Recorder, _Recorder],
) -> None:
    # The control: without the hardening, a request to 127.0.0.1 goes to the proxy.
    model, proxy = servers
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.build_opener().open(f"{model.url}/health", timeout=5)
    assert proxy.seen
    assert model.seen == []


def test_the_direct_opener_has_no_proxy(servers: tuple[_Recorder, _Recorder]) -> None:
    model, proxy = servers
    with net.direct_opener().open(f"{model.url}/health", timeout=5) as resp:
        assert resp.status == 200
    assert model.seen == ["GET /health"]
    assert proxy.seen == []


def test_the_inference_clients_ignore_the_environment_proxy(
    servers: tuple[_Recorder, _Recorder],
) -> None:
    model, proxy = servers
    sync = InferenceClient(model.url)
    try:
        assert sync._client.trust_env is False
        assert sync.health() is True
    finally:
        sync.close()

    async def check_async() -> bool:
        client = AsyncInferenceClient(model.url)
        try:
            assert client._client.trust_env is False
            return await client.health()
        finally:
            await client.aclose()

    assert asyncio.run(check_async()) is True
    assert model.seen == ["GET /health", "GET /health"]
    assert proxy.seen == []


def test_the_embedding_client_ignores_the_environment_proxy(
    servers: tuple[_Recorder, _Recorder],
) -> None:
    model, proxy = servers
    assert EmbeddingClient(model.url).is_healthy() is True
    assert model.seen == ["GET /health"]
    assert proxy.seen == []


def test_the_vlm_ocr_client_ignores_the_environment_proxy(
    servers: tuple[_Recorder, _Recorder],
) -> None:
    model, proxy = servers
    assert VlmOcrClient(model.url, "vision-model", timeout_s=5).extract(b"png") == (
        "text from the image"
    )
    assert model.seen == ["POST /api/generate"]
    assert proxy.seen == []


REMOTE = "http://192.0.2.10:8005"


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://127.0.0.1:8080", True),
        ("http://localhost:11434/", True),
        ("http://[::1]:8010", True),
        ("https://127.0.0.2", True),
        ("127.0.0.1:11434", True),
        ("localhost", True),
        (REMOTE, False),
        ("https://inference.example.test", False),
        ("http://127.0.0.1.example.test:8080", False),
        ("", False),
        (None, False),
        ("http://[not-an-ip", False),
    ],
)
def test_is_loopback_url(url: str | None, expected: bool) -> None:
    assert net.is_loopback_url(url) is expected


def test_the_inference_clients_keep_the_environment_proxy_for_a_remote_server(
    servers: tuple[_Recorder, _Recorder],
) -> None:
    _model, proxy = servers
    sync = InferenceClient(REMOTE)
    try:
        assert sync._client.trust_env is True
        sync.health()
    finally:
        sync.close()

    async def check_async() -> None:
        client = AsyncInferenceClient(REMOTE)
        try:
            assert client._client.trust_env is True
            await client.health()
        finally:
            await client.aclose()

    asyncio.run(check_async())
    assert proxy.seen == [f"GET {REMOTE}/health", f"GET {REMOTE}/health"]


def test_the_embedding_client_keeps_the_environment_proxy_for_a_remote_server(
    servers: tuple[_Recorder, _Recorder],
) -> None:
    _model, proxy = servers
    EmbeddingClient(REMOTE).is_healthy()
    assert proxy.seen == [f"GET {REMOTE}/health"]


def test_the_vlm_ocr_client_keeps_the_environment_proxy_for_a_remote_server(
    servers: tuple[_Recorder, _Recorder],
) -> None:
    _model, proxy = servers
    with pytest.raises(VlmOcrError):  # the recording proxy answers 502
        VlmOcrClient(REMOTE, "vision-model", timeout_s=5).extract(b"png")
    assert proxy.seen == [f"POST {REMOTE}/api/generate"]
