"""Talk to a running supervisor through its control channel (ADR 0015).

The run file gives the loopback port and the token. Before the token is ever sent, the client
sends a random nonce without it and checks the answer's proof (an HMAC of the nonce under the
token): a program that took over the port of a supervisor that is gone cannot give it, and never
sees the token. Every request then carries the token in an ``Authorization`` header. Requests
never go through a proxy and never follow a redirect, and answers are read up to a size limit.
"""

from __future__ import annotations

import hmac
import http.client
import json
import secrets
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Any

from polder_sdk.runfile import (
    AUTH_SCHEME,
    NONCE_HEADER,
    PROOF_HEADER,
    RunFileError,
    RunFileUnsafe,
    RunInfo,
    channel_proof,
    loopback_url,
    read_run_file,
    remove_run_file,
    supervisor_reachable,
)

#: The control channel's answers are small; a status of a large installation is a few kilobytes.
MAX_ANSWER_BYTES = 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A request that carries a secret never follows a redirect: a 3xx is an HTTP error."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


class ChannelError(RuntimeError):
    """The supervisor did not answer, or answered something it should not have."""


class SupervisorState(Enum):
    NONE = "none"  # no run file: Polder is not running
    RUNNING = "running"  # the run file's supervisor answers and proved it knows the token
    STALE = "stale"  # a run file whose supervisor is gone (or whose port another program holds)
    UNREADABLE = "unreadable"  # a run file that is not one
    UNSAFE = "unsafe"  # a run file this user did not write; never used, never removed


@dataclass(frozen=True)
class Supervisor:
    state: SupervisorState
    info: RunInfo | None = None
    problem: str = ""


def find_supervisor(path: Path, *, verify: bool = True) -> Supervisor:
    """What the run file at ``path`` says about a running supervisor."""
    try:
        info = read_run_file(path)
    except RunFileUnsafe as exc:
        return Supervisor(SupervisorState.UNSAFE, problem=str(exc))
    except RunFileError as exc:
        return Supervisor(SupervisorState.UNREADABLE, problem=str(exc))
    if info is None:
        return Supervisor(SupervisorState.NONE)
    if not supervisor_reachable(info):
        return Supervisor(SupervisorState.STALE, info)
    if verify:
        try:
            ControlClient(info).verify()
        except ChannelError as exc:
            return Supervisor(SupervisorState.STALE, info, problem=str(exc))
    return Supervisor(SupervisorState.RUNNING, info)


def clear_stale(path: Path, found: Supervisor) -> bool:
    """Remove a stale or unreadable run file; True when one was removed. Never an unsafe one."""
    if found.state is SupervisorState.STALE and found.info is not None:
        return remove_run_file(path, found.info.pid, found.info.token)
    if found.state is SupervisorState.UNREADABLE:
        return remove_run_file(path)
    return False


class ControlClient:
    """Requests to one supervisor's control channel."""

    def __init__(self, info: RunInfo, timeout_s: float = 10.0) -> None:
        self.info = info
        self.timeout_s = timeout_s
        self._verified = False

    def __repr__(self) -> str:  # never show the token
        return f"ControlClient(127.0.0.1:{self.info.port})"

    def _send(
        self,
        method: str,
        path: str,
        *,
        authorized: bool,
        timeout_s: float | None,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        nonce = secrets.token_hex(16)
        headers = {NONCE_HEADER: nonce}
        if authorized:
            headers["Authorization"] = f"{AUTH_SCHEME} {self.info.token}"
        data = b"" if method == "POST" else None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urllib.request.Request(
            f"http://127.0.0.1:{self.info.port}{path}",
            data=data,
            method=method,
            headers=headers,
        )
        try:
            with _OPENER.open(request, timeout=timeout_s or self.timeout_s) as response:
                status, raw, proof = (
                    int(response.status),
                    response.read(MAX_ANSWER_BYTES + 1),
                    response.headers.get(PROOF_HEADER, ""),
                )
        except urllib.error.HTTPError as exc:
            status, raw, proof = (
                int(exc.code),
                exc.read(MAX_ANSWER_BYTES + 1),
                exc.headers.get(PROOF_HEADER, "") if exc.headers else "",
            )
        except (TimeoutError, OSError) as exc:
            raise ChannelError(f"the supervisor did not answer ({type(exc).__name__})") from exc
        if not hmac.compare_digest(str(proof), channel_proof(self.info.token, nonce)):
            raise ChannelError("the program on the control port is not this Polder's supervisor")
        if 300 <= status < 400:
            raise ChannelError(f"the supervisor answered with a redirect (HTTP {status})")
        if len(raw) > MAX_ANSWER_BYTES:
            raise ChannelError("the supervisor's answer is too large")
        try:
            answer = json.loads(raw.decode("utf-8")) if raw else {}
        except ValueError as exc:
            raise ChannelError("the supervisor answered something that is not JSON") from exc
        if not isinstance(answer, dict):
            raise ChannelError("the supervisor answered something that is not a JSON object")
        return status, answer

    def verify(self) -> None:
        """Check, without sending the token, that the listener knows it.

        Raises:
            ChannelError: no answer, or an answer without the right proof.
        """
        if not self._verified:
            self._send("GET", "/status", authorized=False, timeout_s=5.0)
            self._verified = True

    def request(
        self,
        method: str,
        path: str,
        timeout_s: float | None = None,
        body: dict[str, Any] | None = None,
    ) -> tuple[int, dict[str, Any]]:
        self.verify()
        return self._send(method, path, authorized=True, timeout_s=timeout_s, body=body)

    def status(self) -> tuple[int, dict[str, Any]]:
        return self.request("GET", "/status")

    def stop(self, timeout_s: float) -> tuple[int, dict[str, Any]]:
        return self.request("POST", "/stop", timeout_s=timeout_s)

    def index(self, *, retry_failed: bool = False) -> tuple[int, dict[str, Any]]:
        """Start an index run; with ``retry_failed`` it also parses the files that failed (#402)."""
        body = {"retry_failed": True} if retry_failed else None
        return self.request("POST", "/index", timeout_s=30.0, body=body)


def agent_index_run(port: int, timeout_s: float = 2.0) -> dict[str, Any] | None:
    """The current or last index run of the agent on this loopback port: ``index.run`` of its
    ``GET /v1/status`` (ADR 0025), which takes no credential.

    An empty dict before its first run, None without a usable answer.

    Raises:
        LookupError: the agent has no such route, so asking again is no use.
    """
    try:
        with _OPENER.open(f"http://127.0.0.1:{port}/v1/status", timeout=timeout_s) as response:
            raw = response.read(MAX_ANSWER_BYTES + 1)
        body = json.loads(raw) if len(raw) <= MAX_ANSWER_BYTES else None
    except urllib.error.HTTPError as exc:
        exc.close()
        if exc.code == 404:
            raise LookupError("the agent has no index status") from exc
        return None
    except (OSError, ValueError, http.client.HTTPException):
        return None
    index = body.get("index") if isinstance(body, dict) else None
    if not isinstance(index, dict) or "run" not in index:
        return None
    run = index["run"]
    if run is None:
        return {}
    return run if isinstance(run, dict) and type(run.get("id")) in (int, str) else None


def gateway_ready(url: str, timeout_s: float = 2.0) -> bool:
    """True when the gateway at ``url`` answers its health check.

    Only a loopback address counts (see :func:`polder_sdk.runfile.loopback_url`). http:
    ``GET <url>healthz`` must answer 200, without following a redirect. https (a gateway with its
    own certificate, which this machine may not trust): a TCP connection is enough.
    """
    safe = loopback_url(url)
    if not safe:
        return False
    if safe.startswith("https://"):
        host_port = safe.split("://", 1)[1].split("/", 1)[0]
        host, _, port = host_port.rpartition(":")
        try:
            with socket.create_connection((host.strip("[]"), int(port)), timeout_s):
                return True
        except (OSError, ValueError):
            return False
    try:
        with _OPENER.open(safe + "healthz", timeout=timeout_s) as response:
            return int(response.status) == 200
    except (OSError, ValueError):
        return False
