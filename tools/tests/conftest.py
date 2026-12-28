"""Shared fixtures for the tools tests: no network, and a local stand-in for huggingface.co.

``_loopback_only`` (autouse) makes every connection to an address other than loopback fail, so
no tools test can reach the internet, even by accident.

``fake_hub`` serves files from memory on 127.0.0.1 (a free port) with the behavior the model
downloader has to cope with: range requests and ``If-Range``, redirects, error statuses,
bodies cut short, and responses that do not continue a partial file. Nothing leaves the machine.
"""

from __future__ import annotations

import ipaddress
import os
import re
import socket
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest


@dataclass
class Route:
    """How the fake hub answers one path."""

    body: bytes = b""
    etag: str | None = '"v1"'
    #: Redirect (302) to this URL instead of serving a body.
    location: str | None = None
    #: Answer a Range request with 206; False sends the whole body with 200.
    honor_range: bool = True
    #: Per request, in order: send only this many bytes of the body, then close.
    truncate: list[int] = field(default_factory=list)
    #: Per request, in order: answer with this status and no body.
    failures: list[int] = field(default_factory=list)
    #: Shift the start in Content-Range, to send a 206 that does not continue the file.
    range_shift: int = 0
    #: Send this ETag on a 206 instead of the route's own.
    range_etag: str | None = None
    content_type: str = "application/octet-stream"
    #: Send no Content-Length: the body ends when the connection closes.
    no_length: bool = False


@dataclass
class Seen:
    """One request the fake hub received."""

    host: str
    path: str
    headers: dict[str, str]


class FakeHub:
    """A threaded HTTP server on 127.0.0.1 with routes set by the test."""

    def __init__(self) -> None:
        self.routes: dict[str, Route] = {}
        self.requests: list[Seen] = []
        hub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: Any) -> None:  # keep test output clean
                return

            def do_GET(self) -> None:
                hub.requests.append(
                    Seen(self.headers.get("Host", ""), self.path, dict(self.headers.items()))
                )
                route = hub.routes.get(self.path)
                if route is None:
                    self._empty(404)
                    return
                if route.failures:
                    self._empty(route.failures.pop(0))
                    return
                if route.location:
                    self.send_response(302)
                    self.send_header("Location", route.location)
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._serve(route)

            def _empty(self, status: int) -> None:
                self.send_response(status)
                self.send_header("Content-Length", "0")
                self.end_headers()

            def _serve(self, route: Route) -> None:
                body, start, status = route.body, 0, 200
                wanted = re.match(r"^bytes=(\d+)-$", self.headers.get("Range", ""))
                if_range = self.headers.get("If-Range")
                if wanted and route.honor_range and (if_range is None or if_range == route.etag):
                    start = int(wanted.group(1))
                    if start >= len(body):
                        self._empty(416)
                        return
                    status = 206
                self.send_response(status)
                self.send_header("Content-Type", route.content_type)
                etag = route.range_etag if status == 206 and route.range_etag else route.etag
                if etag:
                    self.send_header("ETag", etag)
                if route.no_length:
                    self.close_connection = True
                else:
                    self.send_header("Content-Length", str(len(body) - start))
                if status == 206:
                    first = start + route.range_shift
                    self.send_header("Content-Range", f"bytes {first}-{len(body) - 1}/{len(body)}")
                self.end_headers()
                payload = body[start:]
                if route.truncate:
                    payload = payload[: route.truncate.pop(0)]
                    self.close_connection = True
                self.wfile.write(payload)
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )

    def serve(self, path: str, body: bytes = b"", **options: Any) -> Route:
        route = Route(body=body, **options)
        self.routes[path] = route
        return route

    def redirect(self, path: str, location: str) -> Route:
        return self.serve(path, location=location)

    def url(self, path: str, host: str = "127.0.0.1") -> str:
        return f"http://{host}:{self.port}{path}"

    def paths(self) -> list[str]:
        return [seen.path for seen in self.requests]


def _is_loopback(address: Any) -> bool:
    if not isinstance(address, tuple):
        return True  # AF_UNIX and other local sockets
    host = str(address[0])
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tools tests run offline: a connection to anything but loopback raises."""
    real_connect = socket.socket.connect
    real_connect_ex = socket.socket.connect_ex

    def connect(self: socket.socket, address: Any) -> None:
        if not _is_loopback(address):
            raise OSError(f"tools tests must not connect to {address!r}")
        real_connect(self, address)

    def connect_ex(self: socket.socket, address: Any) -> int:
        if not _is_loopback(address):
            raise OSError(f"tools tests must not connect to {address!r}")
        return real_connect_ex(self, address)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)


@pytest.fixture(autouse=True)
def _no_installed_llama_key(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No API key of inference tiers installed on this machine (``polder_sdk.llama_key``)."""
    monkeypatch.setenv("POLDER_LLAMA_API_KEY_FILE", str(tmp_path / "no-llama-key"))


@pytest.fixture
def fake_hub() -> Iterator[FakeHub]:
    hub = FakeHub()
    hub.thread.start()
    try:
        yield hub
    finally:
        hub.server.shutdown()
        hub.server.server_close()


@pytest.fixture(autouse=True)
def _restore_polder_root() -> Iterator[None]:
    """Restore ``POLDER_ROOT`` after each test.

    run-all's ``main()`` pins ``POLDER_ROOT`` to its installation in ``os.environ`` when it is
    unset (``pin_project_root``); without this the value would leak into later tests.
    """
    before = os.environ.get("POLDER_ROOT")
    try:
        yield
    finally:
        if before is None:
            os.environ.pop("POLDER_ROOT", None)
        else:
            os.environ["POLDER_ROOT"] = before
