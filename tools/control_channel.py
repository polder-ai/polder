"""run-all's control channel and stop protocol (ADR 0015).

A launcher, a desktop shell, or the ``polder`` command has no console to press Ctrl+C in. They
reach the supervisor through this channel instead:

* **ControlChannel**: a small HTTP server on ``127.0.0.1`` on a free port. Every request must
  carry ``Authorization: Bearer <token>``; the token is random per run and is written, with the
  port, to the owner-only run file (:mod:`polder_sdk.runfile`). The channel refuses a peer that
  is not loopback, a ``Host`` header other than the loopback address it listens on (DNS
  rebinding), and any request with an ``Origin`` header (a web page). A client's
  ``X-Polder-Nonce`` gets an ``X-Polder-Proof`` (HMAC of the nonce under the token) on every
  answer, refusals included, so a client can check it talks to this run before it sends the
  token. A connection must deliver its request within a deadline. The channel never logs a
  request line, a header, or the token. Routes: ``GET /status``, ``POST /stop``,
  ``POST /index`` (an optional JSON body ``{"retry_failed": true}``, #402), and for the setup
  wizard (#48) ``POST /jobs`` (a JSON body ``{"kind": ..., "args": {...}}``),
  ``GET /jobs/<id>``, ``POST /jobs/<id>/cancel``, and ``POST /reload``. A controller without
  the setup methods answers those with 404. The gateway reaches the channel as a client: run-all
  passes it :data:`ENV_CONTROL_URL` and :data:`ENV_CONTROL_TOKEN` in its environment, and no
  other process.
* **stop_in_order**: the stop protocol. It asks each service to shut down cleanly, the last
  service of the inventory first, gives each a few seconds before it moves on, waits for all of
  them up to the grace period, and then stops what still runs. It returns a report of which
  services stopped cleanly and which it had to kill.
* **ParentWatch**: with ``--parent-pid``, the parent going away counts as a stop.

Standard library only, plus :mod:`polder_sdk.net` for the loopback check.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import os
import re
import secrets
import socket
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Protocol

from polder_sdk.net import is_loopback, require_loopback
from polder_sdk.runfile import (
    AUTH_SCHEME,
    NONCE_HEADER,
    PROOF_HEADER,
    channel_proof,
    process_watch,
    valid_nonce,
)

CONTROL_HOST = "127.0.0.1"
# Only POST /jobs and POST /index read their body (a small JSON object: a 1024-character path,
# escaped, or 32 license ids fit); anything larger is refused unread.
MAX_BODY_BYTES = 16 * 1024
# What run-all puts in the environment of the gateway (the service with `gateway: true`) only.
ENV_CONTROL_URL = "POLDER_CONTROL_URL"
ENV_CONTROL_TOKEN = "POLDER_CONTROL_TOKEN"
# /jobs/<id> and /jobs/<id>/cancel: a job id is lowercase hex.
_JOB_PATH = re.compile(r"^/jobs/([0-9a-f]{16,64})(/cancel)?$")
_JOB_BODY_KEYS = frozenset({"kind", "args"})
_INDEX_BODY_KEYS = frozenset({"retry_failed"})
# A client that sends nothing for this long is disconnected.
REQUEST_TIMEOUT_S = 10.0
# A client must have sent its whole request (line, headers, body) within this long.
REQUEST_DEADLINE_S = 15.0


class Controller(Protocol):
    """What the channel asks the supervisor. Each returns (HTTP status, JSON body)."""

    def status(self) -> tuple[int, dict[str, Any]]: ...

    def stop(self, reason: str) -> tuple[int, dict[str, Any]]: ...

    def index(self, retry_failed: bool = False) -> tuple[int, dict[str, Any]]: ...


class SetupController(Protocol):
    """The setup routes (#48); a controller may leave them out (the routes then answer 404)."""

    def submit_job(self, kind: str, args: dict[str, Any]) -> tuple[int, dict[str, Any]]: ...

    def job(self, job_id: str) -> tuple[int, dict[str, Any]]: ...

    def cancel_job(self, job_id: str) -> tuple[int, dict[str, Any]]: ...

    def reload(self) -> tuple[int, dict[str, Any]]: ...


class BadRequest(ValueError):
    """A request body the channel refuses (400); the message is safe to send back."""


def parse_job_request(raw: bytes) -> tuple[str, dict[str, Any]]:
    """``(kind, args)`` from the body of ``POST /jobs``; raises :class:`BadRequest`.

    The body is a JSON object with a string ``kind`` and an optional object ``args``, nothing
    else. Whether the kind and its args are allowed is the controller's decision.
    """
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BadRequest("the body must be a JSON object") from None
    if not isinstance(body, dict):
        raise BadRequest("the body must be a JSON object")
    unknown = set(body) - _JOB_BODY_KEYS
    if unknown:
        raise BadRequest("unknown key(s) in the body: " + ", ".join(sorted(map(str, unknown))))
    kind = body.get("kind")
    if not isinstance(kind, str) or not kind:
        raise BadRequest("`kind` must be a non-empty string")
    args = body.get("args", {})
    if not isinstance(args, dict):
        raise BadRequest("`args` must be a JSON object")
    return kind, args


def parse_index_request(raw: bytes) -> bool:
    """``retry_failed`` from the body of ``POST /index``; raises :class:`BadRequest`.

    No body (``polder index``, an older gateway) is a plain run. Otherwise the body is a JSON
    object whose only key is ``retry_failed``, a boolean (#402).
    """
    if not raw:
        return False
    try:
        body = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise BadRequest("the body must be a JSON object") from None
    if not isinstance(body, dict):
        raise BadRequest("the body must be a JSON object")
    unknown = set(body) - _INDEX_BODY_KEYS
    if unknown:
        raise BadRequest("unknown key(s) in the body: " + ", ".join(sorted(map(str, unknown))))
    retry_failed = body.get("retry_failed", False)
    if not isinstance(retry_failed, bool):
        raise BadRequest("`retry_failed` must be true or false")
    return retry_failed


def new_token() -> str:
    """A random token for one run of the supervisor (256 bits)."""
    return secrets.token_urlsafe(32)


def token_matches(header: str | None, token: str) -> bool:
    """True when ``header`` is ``Bearer <token>``; constant-time on the token."""
    if not header:
        return False
    scheme, _, value = header.partition(" ")
    if scheme != AUTH_SCHEME:
        return False
    return hmac.compare_digest(value.strip().encode("utf-8"), token.encode("utf-8"))


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    # A new supervisor must not share a port with a dying one.
    allow_reuse_address = False

    def __init__(self, address: tuple[str, int], channel: ControlChannel) -> None:
        self.channel = channel
        super().__init__(address, _Handler)


class _Handler(BaseHTTPRequestHandler):
    server: _Server
    timeout = REQUEST_TIMEOUT_S
    deadline_s = REQUEST_DEADLINE_S
    server_version = "polder-run-all"
    sys_version = ""

    def setup(self) -> None:
        super().setup()
        # A slow client that sends a byte now and then never hits the socket timeout; the
        # deadline closes it anyway. Cancelled once the request is read.
        self._deadline = threading.Timer(self.deadline_s, self._expire)
        self._deadline.daemon = True
        self._deadline.start()

    def _expire(self) -> None:
        with contextlib.suppress(OSError):
            self.connection.shutdown(socket.SHUT_RDWR)

    def finish(self) -> None:
        self._deadline.cancel()
        super().finish()

    # Never log a request line or a header: the Authorization header carries the token.
    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send(self, status: int, body: dict[str, Any]) -> None:
        payload = json.dumps(body).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Connection", "close")
        nonce = self.headers.get(NONCE_HEADER, "") if self.headers else ""
        if valid_nonce(nonce):
            self.send_header(PROOF_HEADER, channel_proof(self.server.channel.token, nonce))
        self.end_headers()
        with contextlib.suppress(OSError):
            self.wfile.write(payload)

    def _refusal(self) -> tuple[int, str] | None:
        """Why this request is refused, or None when it may proceed."""
        channel = self.server.channel
        if not is_loopback(str(self.client_address[0])):
            return HTTPStatus.FORBIDDEN, "loopback clients only"
        if self.headers.get("Origin") is not None:
            return HTTPStatus.FORBIDDEN, "browser requests are not accepted"
        if self.headers.get("Host", "") not in channel.allowed_hosts:
            return HTTPStatus.FORBIDDEN, "unexpected Host header"
        length = self.headers.get("Content-Length", "0")
        if not (length.isascii() and length.isdigit()):
            return HTTPStatus.BAD_REQUEST, "invalid Content-Length"
        if int(length) > MAX_BODY_BYTES:
            return HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "request body too large"
        if not token_matches(self.headers.get("Authorization"), channel.token):
            return HTTPStatus.UNAUTHORIZED, "missing or wrong token"
        return None

    def _dispatch(self, method: str) -> None:
        channel = self.server.channel
        channel._enter()
        try:
            self._route(method)
        finally:
            channel._leave()

    def _route(self, method: str) -> None:
        refusal = self._refusal()
        if refusal is not None:
            status, message = refusal
            self._send(status, {"error": message})
            return
        length = int(self.headers.get("Content-Length", "0") or "0")
        raw = self.rfile.read(length) if length else b""
        self._deadline.cancel()  # the request is read; a stop may take its time to answer
        controller = self.server.channel.controller
        routes: dict[tuple[str, str], Callable[[], tuple[int, dict[str, Any]]]] = {
            ("GET", "/status"): controller.status,
            ("POST", "/stop"): lambda: controller.stop("polder stop"),
            ("POST", "/index"): lambda: _index(controller, raw),
        }
        routes.update(_setup_routes(controller, raw))
        path = self.path.split("?", 1)[0]
        handler = routes.get((method, path))
        known = path in {p for _m, p in routes}
        if handler is None:
            handler, job_path = _job_route(controller, method, path)
            known = known or job_path
        if handler is None:
            status = HTTPStatus.METHOD_NOT_ALLOWED if known else HTTPStatus.NOT_FOUND
            self._send(status, {"error": f"{method} {path} is not a control route"})
            return
        try:
            status, body = handler()
        except BadRequest as exc:
            status, body = HTTPStatus.BAD_REQUEST, {"error": str(exc)}
        except Exception as exc:  # the supervisor must survive a failing route
            status, body = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": type(exc).__name__}
        self._send(status, body)

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def do_PUT(self) -> None:
        self._dispatch("PUT")

    def do_DELETE(self) -> None:
        self._dispatch("DELETE")


def _index(controller: Controller, raw: bytes) -> tuple[int, dict[str, Any]]:
    """``POST /index``: a plain run, or with ``retry_failed`` (which a controller must take)."""
    if parse_index_request(raw):
        return controller.index(retry_failed=True)
    return controller.index()


def _has_setup_routes(controller: object) -> bool:
    return all(
        callable(getattr(controller, name, None))
        for name in ("submit_job", "job", "cancel_job", "reload")
    )


def _setup_routes(
    controller: object, raw: bytes
) -> dict[tuple[str, str], Callable[[], tuple[int, dict[str, Any]]]]:
    """``POST /jobs`` and ``POST /reload`` when the controller offers them."""
    if not _has_setup_routes(controller):
        return {}
    setup: SetupController = controller  # type: ignore[assignment]

    def submit() -> tuple[int, dict[str, Any]]:
        kind, args = parse_job_request(raw)
        return setup.submit_job(kind, args)

    return {("POST", "/jobs"): submit, ("POST", "/reload"): setup.reload}


def _job_route(
    controller: object, method: str, path: str
) -> tuple[Callable[[], tuple[int, dict[str, Any]]] | None, bool]:
    """The handler of ``/jobs/<id>[/cancel]`` for ``method``; (None, path known) otherwise."""
    match = _JOB_PATH.fullmatch(path)
    if match is None or not _has_setup_routes(controller):
        return None, False
    setup: SetupController = controller  # type: ignore[assignment]
    job_id, cancel = match.group(1), bool(match.group(2))
    if cancel and method == "POST":
        return (lambda: setup.cancel_job(job_id)), True
    if not cancel and method == "GET":
        return (lambda: setup.job(job_id)), True
    return None, True


class ControlChannel:
    """The loopback HTTP endpoint of one supervisor run."""

    def __init__(
        self,
        controller: Controller,
        *,
        host: str = CONTROL_HOST,
        token: str | None = None,
    ) -> None:
        require_loopback(host, "run-all control")
        self.controller = controller
        self.token = token or new_token()
        self._server = _Server((host, 0), self)
        self.host = host
        self.port = int(self._server.server_address[1])
        self.allowed_hosts = {
            f"127.0.0.1:{self.port}",
            f"localhost:{self.port}",
            f"[::1]:{self.port}",
        }
        self._thread: threading.Thread | None = None
        self._inflight = 0
        self._idle = threading.Condition()

    def _enter(self) -> None:
        with self._idle:
            self._inflight += 1

    def _leave(self) -> None:
        with self._idle:
            self._inflight -= 1
            self._idle.notify_all()

    def wait_idle(self, timeout_s: float) -> bool:
        """Wait until no request is being answered (a stop request gets its report first)."""
        with self._idle:
            return self._idle.wait_for(lambda: self._inflight == 0, timeout=timeout_s)

    def __repr__(self) -> str:  # never show the token
        return f"ControlChannel({self.host}:{self.port})"

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.2},
            name="control-channel",
            daemon=True,
        )
        self._thread.start()

    def close(self) -> None:
        if self._thread is not None:
            self._server.shutdown()
            self._thread.join(timeout=5)
            self._thread = None
        self._server.server_close()


# ---------------------------------------------------------------------------
# Stop protocol
# ---------------------------------------------------------------------------


class Stoppable(Protocol):
    @property
    def name(self) -> str: ...

    @property
    def running(self) -> bool: ...


@dataclass
class StopReport:
    """Which services stopped cleanly, which were killed, and which were already down."""

    reason: str = ""
    clean: list[str] = field(default_factory=list)
    killed: list[str] = field(default_factory=list)
    not_running: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "reason": self.reason,
            "clean": list(self.clean),
            "killed": list(self.killed),
            "not_running": list(self.not_running),
        }

    def summary(self) -> str:
        parts = [f"stopped cleanly: {', '.join(self.clean) or 'none'}"]
        if self.killed:
            parts.append(f"killed after the grace period: {', '.join(self.killed)}")
        if self.not_running:
            parts.append(f"already stopped: {', '.join(self.not_running)}")
        return "; ".join(parts)


def stop_in_order[S: Stoppable](
    services: Sequence[S],
    *,
    grace_s: float,
    step_s: float,
    clean_stop: Callable[[S], None],
    hard_stop: Callable[[S], None],
    reason: str = "",
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
    log: Callable[[str], None] = lambda _msg: None,
) -> StopReport:
    """Stop ``services`` the other way round from how they are listed.

    The inventory lists dependencies first (model servers, then agents, then the gateway), so
    the gateway is asked first and stops taking requests before what it calls goes away. Each
    service gets ``clean_stop``, then up to ``step_s`` seconds to exit before the next one is
    asked; every service is asked within the grace period. After ``grace_s`` seconds in total,
    ``hard_stop`` ends whatever still runs.
    """
    report = StopReport(reason=reason)
    deadline = clock() + grace_s
    asked: list[S] = []
    for service in reversed(services):
        if not service.running:
            report.not_running.append(service.name)
            continue
        try:
            clean_stop(service)
        except OSError as exc:
            log(f"{service.name}: clean stop failed ({exc})")
        asked.append(service)
        step_end = min(deadline, clock() + step_s)
        while service.running and clock() < step_end:
            sleep(0.1)
    if any(s.running for s in asked):
        log(f"waiting up to {max(0.0, deadline - clock()):.0f}s for the services to shut down")
    while any(s.running for s in asked) and clock() < deadline:
        sleep(0.2)
    for service in asked:
        if service.running:
            try:
                hard_stop(service)
            except OSError as exc:
                log(f"{service.name}: kill failed ({exc})")
            report.killed.append(service.name)
        else:
            report.clean.append(service.name)
    return report


# ---------------------------------------------------------------------------
# The parent going away
# ---------------------------------------------------------------------------


def parent_alive_check(parent_pid: int) -> Callable[[], bool]:
    """A check that is True while ``parent_pid`` still runs.

    POSIX: the parent is gone once this process has another parent (it was re-parented), which
    also holds when the old pid is reused. Windows has no re-parenting: a handle to the parent,
    opened at start, is waited on.
    """
    if os.name == "nt":
        # A handle opened now pins that process; a later one with the same id does not count.
        return process_watch(parent_pid)
    return lambda: os.getppid() == parent_pid


class ParentWatch:
    """Calls ``on_exit`` once when the parent process is gone."""

    def __init__(
        self,
        alive: Callable[[], bool],
        on_exit: Callable[[], None],
        interval_s: float = 1.0,
    ) -> None:
        self._alive = alive
        self._on_exit = on_exit
        self._interval_s = interval_s
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._run, name="parent-watch", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stop.set()

    def check_once(self) -> bool:
        """One probe; True (and ``on_exit`` called) when the parent is gone."""
        if self._alive():
            return False
        self._on_exit()
        return True

    def _run(self) -> None:
        while not self._stop.wait(self._interval_s):
            if self.check_once():
                return
