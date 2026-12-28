"""The local llama-server API key (#53): ``polder_sdk.net.llama_auth_headers`` and the clients.

run-all starts its llama-servers with a random key and gives the services it starts that key in
``POLDER_LLAMA_API_KEY``. The inference and embedding clients send it as
``Authorization: Bearer <key>``:

- to a loopback server, on every route, also through a client the caller passes in;
- never to a remote server the user opted in to (``192.0.2.10``, RFC 5737): the environment's
  proxy is a local recording server here, so the request that would go to the remote server is
  seen on the wire and nothing leaves the machine;
- never on a redirect (the embedding client's header is unredirected);
- from run-all's owner-only run file when the variable is unset (a pipeline in a second
  terminal), through the run file's owner check: an unsafe or unreadable file gives no key;
- before that, from the key file of the installed inference tiers (test_llama_key.py covers the
  file itself);
- not at all without any of these, as with a llama-server started by hand without a key.

Every test points ``POLDER_DATA_DIR`` at its own temporary folder, so the run file of a Polder
running on this machine is never read. Everything listens on 127.0.0.1.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import subprocess
import sys
import threading
import urllib.request
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import httpx
import pytest

from polder_sdk import llama_key, net, runfile
from polder_sdk.embedding_client import EmbeddingClient, EmbeddingServiceError
from polder_sdk.inference_client import AsyncInferenceClient, InferenceClient, InferenceError

KEY = "test-key-not-a-secret"
BEARER = f"Bearer {KEY}"
REMOTE = "http://192.0.2.10:8005"
MESSAGES = [{"role": "user", "content": "synthetic question"}]


def _answer_for(path: str, body: dict[str, Any]) -> tuple[str, bytes]:
    """(content type, body) a llama-server would send for ``path``."""
    stream = bool(body.get("stream"))
    if path.endswith("/v1/chat/completions"):
        chunk: dict[str, Any] = {"choices": [{"delta": {"content": "ok"}}]}
        whole: dict[str, Any] = {"choices": [{"message": {"content": "ok"}}]}
    elif path.endswith("/v1/completions"):
        chunk = whole = {"choices": [{"text": "ok"}]}
    elif path.endswith("/v1/embeddings"):
        count = len(body.get("input") or [])
        whole = {"data": [{"embedding": [1.0, 0.0], "index": i} for i in range(count)]}
        chunk = whole
    else:
        whole = chunk = {"status": "ok"}
    if stream:
        text = f"data: {json.dumps(chunk)}\n\ndata: [DONE]\n\n"
        return "text/event-stream", text.encode("utf-8")
    return "application/json", json.dumps(whole).encode("utf-8")


class _Recorder(ThreadingHTTPServer):
    """A model server (or an HTTP proxy) that records each request with its Authorization."""

    daemon_threads = True

    def __init__(self, redirect_to: str = "", redirect_status: int = 307) -> None:
        self.seen: list[tuple[str, str, str | None]] = []
        recorder = self

        class Handler(BaseHTTPRequestHandler):
            def _answer(self) -> None:
                recorder.seen.append((self.command, self.path, self.headers.get("Authorization")))
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                if redirect_to:
                    self.send_response(redirect_status)
                    self.send_header("Location", f"{redirect_to}{self.path}")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                body = json.loads(raw) if raw else {}
                content_type, payload = _answer_for(self.path, body)
                self.send_response(200)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = _answer
            do_POST = _answer

            def log_message(self, *args: Any) -> None:
                return

        super().__init__(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server_address[1]}"


@pytest.fixture
def start_server() -> Iterator[Any]:
    """Start recording servers on 127.0.0.1; all are shut down after the test."""
    started: list[_Recorder] = []

    def start(redirect_to: str = "", redirect_status: int = 307) -> _Recorder:
        server = _Recorder(redirect_to, redirect_status)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append(server)
        return server

    try:
        yield start
    finally:
        for server in started:
            server.shutdown()
            server.server_close()


@pytest.fixture(autouse=True)
def data_dir(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """An empty data directory of this test's own: the run file is ``<tmp>/data/run.json``."""
    folder = tmp_path / "data"
    folder.mkdir()
    monkeypatch.setenv("POLDER_DATA_DIR", str(folder))
    monkeypatch.delenv(net.ENV_LLAMA_API_KEY, raising=False)
    return folder


@pytest.fixture
def with_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(net.ENV_LLAMA_API_KEY, KEY)


@pytest.fixture
def run_file_key(data_dir: Path) -> Path:
    """A run file as run-all writes it (owner-only), holding the key; the variable is unset."""
    info = runfile.RunInfo(pid=os.getpid(), port=9, token="control-token", llama_api_key=KEY)
    return runfile.write_run_file(data_dir / runfile.RUN_FILE_NAME, info)


@pytest.fixture
def proxy(monkeypatch: pytest.MonkeyPatch, start_server: Any) -> _Recorder:
    """The environment's HTTP proxy: a recording server, so a remote request stays local."""
    recorder: _Recorder = start_server()
    for name in ("NO_PROXY", "no_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(name, raising=False)
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, recorder.url)
    # urlopen caches the opener it first built, with that environment's proxies.
    monkeypatch.setattr(urllib.request, "_opener", None)
    return recorder


def _use_sync(client: InferenceClient) -> None:
    assert client.health() is True
    assert client.chat_completion(MESSAGES) == "ok"
    assert list(client.chat_completion_stream(MESSAGES)) == ["ok"]
    assert client.completion("synthetic prompt") == "ok"
    assert list(client.completion_stream("synthetic prompt")) == ["ok"]


async def _use_async(client: AsyncInferenceClient) -> None:
    assert await client.health() is True
    assert await client.chat_completion(MESSAGES) == "ok"
    assert [t async for t in client.chat_completion_stream(MESSAGES)] == ["ok"]
    assert await client.completion("synthetic prompt") == "ok"
    assert [t async for t in client.completion_stream("synthetic prompt")] == ["ok"]


ROUTES = [
    "/health",
    "/v1/chat/completions",
    "/v1/chat/completions",
    "/v1/completions",
    "/v1/completions",
]


# --- llama_auth_headers ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "url", ["http://127.0.0.1:8005", "http://localhost:8010/", "http://[::1]:8005"]
)
def test_the_header_is_made_for_a_loopback_url(url: str) -> None:
    environ = {net.ENV_LLAMA_API_KEY: KEY}

    assert net.llama_auth_headers(url, environ) == {"Authorization": BEARER}


@pytest.mark.parametrize(
    ("url", "environ"),
    [
        (REMOTE, {net.ENV_LLAMA_API_KEY: KEY}),
        ("https://inference.example.test", {net.ENV_LLAMA_API_KEY: KEY}),
        ("http://127.0.0.1.example.test:8005", {net.ENV_LLAMA_API_KEY: KEY}),
        ("http://127.0.0.1:8005", {}),
        ("http://127.0.0.1:8005", {net.ENV_LLAMA_API_KEY: "  "}),
    ],
)
def test_no_header_for_a_remote_url_or_without_a_key(
    url: str, environ: dict[str, str], data_dir: Path
) -> None:
    nowhere = {
        "POLDER_DATA_DIR": str(data_dir),
        "POLDER_LLAMA_API_KEY_FILE": str(data_dir / "no-llama-key"),
    }
    assert net.llama_auth_headers(url, {**environ, **nowhere}) == {}


def test_the_header_reads_the_process_environment_by_default(with_key: None) -> None:
    assert net.llama_auth_headers("http://127.0.0.1:8005") == {"Authorization": BEARER}


# --- Inference clients -----------------------------------------------------------------------


def test_the_sync_client_sends_the_key_on_every_route(with_key: None, start_server: Any) -> None:
    server = start_server()
    with InferenceClient(server.url) as client:
        _use_sync(client)

    assert [(path, auth) for _m, path, auth in server.seen] == [(r, BEARER) for r in ROUTES]


def test_the_async_client_sends_the_key_on_every_route(with_key: None, start_server: Any) -> None:
    server = start_server()

    async def use() -> None:
        async with AsyncInferenceClient(server.url) as client:
            await _use_async(client)

    asyncio.run(use())

    assert [(path, auth) for _m, path, auth in server.seen] == [(r, BEARER) for r in ROUTES]


def test_a_client_passed_in_gets_the_key_too(with_key: None, start_server: Any) -> None:
    server = start_server()
    with httpx.Client(trust_env=False) as http:
        client = InferenceClient(server.url, client=http)
        assert client.chat_completion(MESSAGES) == "ok"

    assert server.seen == [("POST", "/v1/chat/completions", BEARER)]


def test_without_the_variable_the_clients_send_no_key(
    monkeypatch: pytest.MonkeyPatch, start_server: Any
) -> None:
    monkeypatch.delenv(net.ENV_LLAMA_API_KEY, raising=False)
    server = start_server()
    with InferenceClient(server.url) as client:
        _use_sync(client)

    async def use() -> None:
        async with AsyncInferenceClient(server.url) as client:
            await _use_async(client)

    asyncio.run(use())

    assert [auth for _m, _p, auth in server.seen] == [None] * (2 * len(ROUTES))


def test_a_remote_inference_server_never_gets_the_key(with_key: None, proxy: _Recorder) -> None:
    with InferenceClient(REMOTE) as client:
        _use_sync(client)

    async def use() -> None:
        async with AsyncInferenceClient(REMOTE) as client:
            await _use_async(client)

    asyncio.run(use())

    assert [path for _m, path, _a in proxy.seen] == [f"{REMOTE}{r}" for r in ROUTES * 2]
    assert [auth for _m, _p, auth in proxy.seen] == [None] * (2 * len(ROUTES))


# --- Embedding client ------------------------------------------------------------------------


def test_the_embedding_client_sends_the_key(with_key: None, start_server: Any) -> None:
    server = start_server()
    client = EmbeddingClient(server.url)

    assert client.is_healthy() is True
    assert client.encode(["synthetic text"]) == [[1.0, 0.0]]
    assert server.seen == [("GET", "/health", None), ("POST", "/v1/embeddings", BEARER)]


def test_the_embedding_client_sends_no_key_without_the_variable(
    monkeypatch: pytest.MonkeyPatch, start_server: Any
) -> None:
    monkeypatch.delenv(net.ENV_LLAMA_API_KEY, raising=False)
    server = start_server()

    assert EmbeddingClient(server.url).encode(["synthetic text"]) == [[1.0, 0.0]]
    assert server.seen == [("POST", "/v1/embeddings", None)]


def test_a_remote_embedding_server_never_gets_the_key(with_key: None, proxy: _Recorder) -> None:
    client = EmbeddingClient(REMOTE)

    client.is_healthy()
    client.encode(["synthetic text"])

    assert proxy.seen == [
        ("GET", f"{REMOTE}/health", None),
        ("POST", f"{REMOTE}/v1/embeddings", None),
    ]


def test_a_redirect_does_not_carry_the_embedding_key_on(with_key: None, start_server: Any) -> None:
    target = start_server()
    # urllib follows a 302 after a POST, as a GET.
    first = start_server(redirect_to=target.url, redirect_status=302)

    with pytest.raises(EmbeddingServiceError):
        EmbeddingClient(first.url).encode(["synthetic text"])

    assert first.seen == [("POST", "/v1/embeddings", BEARER)]
    assert target.seen == [("GET", "/v1/embeddings", None)]


# --- The run file as the fallback ------------------------------------------------------------


def test_without_the_variable_the_key_comes_from_the_run_file(
    run_file_key: Path, start_server: Any
) -> None:
    assert net.llama_auth_headers("http://127.0.0.1:8005") == {"Authorization": BEARER}
    server = start_server()
    with InferenceClient(server.url) as client:
        assert client.chat_completion(MESSAGES) == "ok"

    async def use() -> None:
        async with AsyncInferenceClient(server.url) as client:
            assert await client.completion("synthetic prompt") == "ok"

    asyncio.run(use())
    assert EmbeddingClient(server.url).encode(["synthetic text"]) == [[1.0, 0.0]]

    assert [auth for _m, _p, auth in server.seen] == [BEARER] * 3


def test_the_variable_wins_over_the_run_file(
    run_file_key: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(net.ENV_LLAMA_API_KEY, "key-from-the-environment")

    headers = net.llama_auth_headers("http://127.0.0.1:8005")

    assert headers == {"Authorization": "Bearer key-from-the-environment"}


def test_the_run_file_is_read_once_per_client(
    run_file_key: Path, start_server: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads: list[Path] = []
    real = runfile.read_run_file

    def counting(path: Path) -> runfile.RunInfo | None:
        reads.append(path)
        return real(path)

    monkeypatch.setattr(runfile, "read_run_file", counting)
    server = start_server()

    with InferenceClient(server.url) as client:
        _use_sync(client)
    embedding = EmbeddingClient(server.url)
    embedding.encode(["synthetic text"])
    embedding.encode(["synthetic text"])

    assert reads == [run_file_key, run_file_key], "once per client, not per request"
    assert {auth for _m, _p, auth in server.seen} == {BEARER}


def test_a_remote_url_never_reads_the_run_file(
    run_file_key: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(path: Path) -> None:
        pytest.fail("a remote URL must not read the run file")

    monkeypatch.setattr(runfile, "read_run_file", refuse)

    assert net.llama_auth_headers(REMOTE) == {}


def test_a_remote_server_never_gets_the_run_file_key(run_file_key: Path, proxy: _Recorder) -> None:
    with InferenceClient(REMOTE) as client:
        _use_sync(client)
    EmbeddingClient(REMOTE).encode(["synthetic text"])

    assert len(proxy.seen) == len(ROUTES) + 1
    assert [auth for _m, _p, auth in proxy.seen] == [None] * (len(ROUTES) + 1)


def test_a_run_file_that_is_not_yours_alone_gives_no_key(
    run_file_key: Path, monkeypatch: pytest.MonkeyPatch, start_server: Any
) -> None:
    # The owner check itself is runfile's (test_runfile.py covers it); here it refuses the file.
    monkeypatch.setattr(
        runfile, "_ownership_problem", lambda path, info: f"{path} is not owned by you"
    )
    server = start_server()

    with InferenceClient(server.url) as client:
        assert client.chat_completion(MESSAGES) == "ok"

    assert net.llama_auth_headers("http://127.0.0.1:8005") == {}
    assert server.seen == [("POST", "/v1/chat/completions", None)]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_run_file_others_can_read_gives_no_key(run_file_key: Path) -> None:
    run_file_key.chmod(0o644)

    assert net.llama_auth_headers("http://127.0.0.1:8005") == {}


# --- The key file of the installed inference tiers ---------------------------------------------

INSTALLED = "installed-key-not-a-secret"
INSTALLED_BEARER = f"Bearer {INSTALLED}"


@pytest.fixture
def installed_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The key file of installed tiers, private to this account."""
    path = tmp_path / "tiers" / "llama-api-key"
    readers = [runfile.current_user_sid()] if sys.platform == "win32" else []
    llama_key.write_key(path, INSTALLED, readers=readers)
    monkeypatch.setenv(llama_key.ENV_KEY_FILE, str(path))
    return path


def test_without_the_variable_every_client_sends_the_installed_key(
    installed_key: Path, start_server: Any
) -> None:
    server = start_server()
    with InferenceClient(server.url) as client:
        assert client.chat_completion(MESSAGES) == "ok"

    async def use() -> None:
        async with AsyncInferenceClient(server.url) as client:
            assert await client.completion("synthetic prompt") == "ok"

    asyncio.run(use())
    assert EmbeddingClient(server.url).encode(["synthetic text"]) == [[1.0, 0.0]]

    assert [auth for _m, _p, auth in server.seen] == [INSTALLED_BEARER] * 3


def test_the_installed_key_comes_after_the_variable_and_before_the_run_file(
    installed_key: Path, run_file_key: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = "http://127.0.0.1:8005"
    assert net.llama_auth_headers(url) == {"Authorization": INSTALLED_BEARER}

    monkeypatch.setenv(net.ENV_LLAMA_API_KEY, "key-from-the-environment")

    assert net.llama_auth_headers(url) == {"Authorization": "Bearer key-from-the-environment"}


def _overwrite(path: Path, content: bytes) -> None:
    """Replace what is in the key file and keep who may read it. On Windows its readers may not
    write to it, so the account that owns it takes that right first."""
    if sys.platform == "win32":
        grant = f"*{runfile.current_user_sid()}:F"
        command = [runfile.system_icacls(), str(path), "/grant", grant]
        subprocess.run(command, capture_output=True, timeout=60, check=True)
    with path.open("wb") as out:
        out.write(content)


def test_an_unusable_key_file_falls_through_to_the_run_file(
    installed_key: Path, run_file_key: Path
) -> None:
    _overwrite(installed_key, b"# no key here\n")

    assert net.installed_key() == ""
    assert net.llama_auth_headers("http://127.0.0.1:8005") == {"Authorization": BEARER}


def test_an_unusable_key_file_is_logged_once_without_its_content(
    installed_key: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(net, "_logged_key_problems", set())
    _overwrite(installed_key, b"secret words\n")

    for _ in range(2):
        assert net.installed_key() == ""

    (record,) = caplog.records
    assert record.levelname == "WARNING"
    assert str(installed_key) in record.getMessage()
    assert "secret words" not in caplog.text


def test_a_missing_key_file_is_not_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(llama_key.ENV_KEY_FILE, str(tmp_path / "none"))

    assert net.installed_key() == ""
    assert not caplog.records


def test_the_health_check_sends_no_key(installed_key: Path, start_server: Any) -> None:
    server = start_server()

    assert EmbeddingClient(server.url).is_healthy()
    assert server.seen == [("GET", "/health", None)]


def test_a_relative_key_file_never_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(llama_key.ENV_KEY_FILE, "relative/llama-api-key")

    assert net.llama_auth_headers("http://127.0.0.1:8005") == {}


def test_a_remote_url_never_reads_the_key_file(
    installed_key: Path, monkeypatch: pytest.MonkeyPatch, proxy: _Recorder
) -> None:
    reads: list[Path] = []
    monkeypatch.setattr(llama_key, "read_key", lambda path: reads.append(path) or INSTALLED)

    assert net.llama_auth_headers(REMOTE) == {}
    with InferenceClient(REMOTE) as client:
        _use_sync(client)
    EmbeddingClient(REMOTE).encode(["synthetic text"])

    assert reads == []
    assert [auth for _m, _p, auth in proxy.seen] == [None] * (len(ROUTES) + 1)


@pytest.mark.parametrize(("status", "named"), [(401, True), (403, False), (500, False)])
def test_only_a_refused_key_is_named_in_the_error(status: int, named: bool) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(status, text="refused")

    with httpx.Client(transport=httpx.MockTransport(answer)) as http:
        client = InferenceClient("http://127.0.0.1:8005", client=http)
        with pytest.raises(InferenceError) as raised:
            client.chat_completion(MESSAGES)

    assert raised.value.status == status
    assert str(raised.value).startswith(f"inference {status}")
    assert ("restart Polder if the key changed" in str(raised.value)) is named


def _document(**fields: Any) -> str:
    return json.dumps({"version": 1, "pid": 1, "port": 9, "token": "t", **fields})


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        json.dumps({"version": 1, "pid": 1, "port": 9}),
        _document(llama_api_key=42),
        _document(llama_api_key="with space"),
        _document(llama_api_key="line\r\nX-Injected: yes"),
    ],
)
def test_a_broken_run_file_gives_no_key_and_never_raises(data_dir: Path, content: str) -> None:
    info = runfile.RunInfo(pid=os.getpid(), port=9, token="control-token")
    path = runfile.write_run_file(data_dir / runfile.RUN_FILE_NAME, info)  # owner-only
    with path.open("w", encoding="utf-8") as out:
        out.write(content)

    assert net.run_file_key() == ""
    assert net.llama_auth_headers("http://127.0.0.1:8005") == {}


def test_an_unusable_data_dir_gives_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("POLDER_DATA_DIR", "relative/not/allowed")

    assert net.llama_auth_headers("http://127.0.0.1:8005") == {}


def test_the_run_info_keeps_the_key_out_of_its_repr(run_file_key: Path) -> None:
    info = runfile.read_run_file(run_file_key)

    assert info is not None
    assert info.llama_api_key == KEY
    assert KEY not in repr(info)
    assert "control-token" not in repr(info)


# --- One key format --------------------------------------------------------------------------

NON_ASCII = "sleutel-é-0123456789abcdef"


@pytest.mark.parametrize(
    ("key", "valid"),
    [
        (secrets.token_urlsafe(32), True),
        (KEY, True),
        ("A" * 16, True),
        ("abc+/=._~-0123456789", True),
        ("A" * 15, False),
        ("A" * 513, False),
        ("", False),
        (NON_ASCII, False),
        ("with a space 0123456789", False),
        ("line\r\nX-Injected: yes", False),
    ],
)
def test_one_key_format_for_the_environment_and_the_run_file(key: str, valid: bool) -> None:
    assert net.valid_llama_key(key) is valid
    assert runfile.valid_key(key) is valid


@pytest.mark.parametrize("key", [NON_ASCII, "too-short"])
def test_a_malformed_key_in_the_environment_is_ignored(
    key: str, monkeypatch: pytest.MonkeyPatch, start_server: Any
) -> None:
    monkeypatch.setenv(net.ENV_LLAMA_API_KEY, key)
    server = start_server()

    assert net.llama_auth_headers(server.url) == {}
    # No UnicodeEncodeError out of a health probe that must never raise.
    assert EmbeddingClient(server.url).is_healthy() is True
    with InferenceClient(server.url) as client:
        assert client.health() is True
    assert [auth for _m, _p, auth in server.seen] == [None, None]


def test_a_malformed_key_in_the_run_file_is_ignored(data_dir: Path) -> None:
    info = runfile.RunInfo(pid=os.getpid(), port=9, token="control-token")
    path = runfile.write_run_file(data_dir / runfile.RUN_FILE_NAME, info)  # owner-only
    with path.open("w", encoding="utf-8") as out:
        out.write(_document(llama_api_key=NON_ASCII))

    assert net.run_file_key() == ""
    assert net.llama_auth_headers("http://127.0.0.1:8005") == {}
