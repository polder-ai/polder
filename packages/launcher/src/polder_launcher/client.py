"""Talk to a running supervisor through its control channel (ADR 0015).

The run file gives the loopback port and the token; every request carries the token in an
``Authorization`` header. Requests never go through a proxy: the channel is on ``127.0.0.1``.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from polder_sdk.runfile import (
    AUTH_SCHEME,
    RunFileError,
    RunInfo,
    read_run_file,
    remove_run_file,
    supervisor_reachable,
)

_NO_PROXY = urllib.request.build_opener(urllib.request.ProxyHandler({}))


class ChannelError(RuntimeError):
    """The supervisor did not answer, or answered something that is not JSON."""


class SupervisorState(Enum):
    NONE = "none"  # no run file: Polder is not running
    RUNNING = "running"  # the run file's supervisor answers
    STALE = "stale"  # a run file whose supervisor is gone
    UNREADABLE = "unreadable"  # a run file that is not one


@dataclass(frozen=True)
class Supervisor:
    state: SupervisorState
    info: RunInfo | None = None
    problem: str = ""


def find_supervisor(path: Path) -> Supervisor:
    """What the run file at ``path`` says about a running supervisor."""
    try:
        info = read_run_file(path)
    except RunFileError as exc:
        return Supervisor(SupervisorState.UNREADABLE, problem=str(exc))
    if info is None:
        return Supervisor(SupervisorState.NONE)
    if supervisor_reachable(info):
        return Supervisor(SupervisorState.RUNNING, info)
    return Supervisor(SupervisorState.STALE, info)


def clear_stale(path: Path, found: Supervisor) -> bool:
    """Remove a stale or unreadable run file; True when one was removed."""
    if found.state is SupervisorState.STALE and found.info is not None:
        return remove_run_file(path, found.info.pid)
    if found.state is SupervisorState.UNREADABLE:
        return remove_run_file(path)
    return False


class ControlClient:
    """Requests to one supervisor's control channel."""

    def __init__(self, info: RunInfo, timeout_s: float = 10.0) -> None:
        self.info = info
        self.timeout_s = timeout_s

    def __repr__(self) -> str:  # never show the token
        return f"ControlClient(127.0.0.1:{self.info.port})"

    def request(
        self, method: str, path: str, timeout_s: float | None = None
    ) -> tuple[int, dict[str, Any]]:
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.info.port}{path}",
            data=b"" if method == "POST" else None,
            method=method,
            headers={"Authorization": f"{AUTH_SCHEME} {self.info.token}"},
        )
        try:
            with _NO_PROXY.open(request, timeout=timeout_s or self.timeout_s) as response:
                status, raw = int(response.status), response.read()
        except urllib.error.HTTPError as exc:
            status, raw = int(exc.code), exc.read()
        except (TimeoutError, OSError) as exc:
            raise ChannelError(f"the supervisor did not answer ({type(exc).__name__})") from exc
        try:
            body = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError as exc:
            raise ChannelError("the supervisor answered something that is not JSON") from exc
        if not isinstance(body, dict):
            raise ChannelError("the supervisor answered something that is not a JSON object")
        return status, body

    def status(self) -> tuple[int, dict[str, Any]]:
        return self.request("GET", "/status")

    def stop(self, timeout_s: float) -> tuple[int, dict[str, Any]]:
        return self.request("POST", "/stop", timeout_s=timeout_s)

    def index(self) -> tuple[int, dict[str, Any]]:
        return self.request("POST", "/index", timeout_s=30.0)


def gateway_ready(url: str, timeout_s: float = 2.0) -> bool:
    """True when the gateway at ``url`` answers its health check.

    http: ``GET <url>healthz`` must answer 200. https (a gateway with its own certificate,
    which this machine may not trust): a TCP connection is enough.
    """
    if not url:
        return False
    if url.startswith("https://"):
        host_port = url.split("://", 1)[1].split("/", 1)[0]
        host, _, port = host_port.rpartition(":")
        try:
            with socket.create_connection((host or "127.0.0.1", int(port or 443)), timeout_s):
                return True
        except (OSError, ValueError):
            return False
    try:
        with _NO_PROXY.open(url.rstrip("/") + "/healthz", timeout=timeout_s) as response:
            return int(response.status) == 200
    except (OSError, ValueError):
        return False
