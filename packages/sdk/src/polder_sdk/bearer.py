"""Bearer-token check for loopback services that one other Polder process calls (#120).

run-all creates one random token per run and hands it, through the environment only, to the two
processes that need it: the service and its one caller (the API gateway). Without the token any
local process could call the service. :class:`BearerTokenMiddleware` enforces it:

- It is a plain ASGI middleware, not a route dependency: a framework may read a request body
  (a multipart upload, a streamed file) before dependencies run, and a refused request must never
  reach the disk. A refused body is never read.
- It denies by default. With ``path_prefix`` unset every path is protected except the exact
  ``exempt_paths``; with ``path_prefix`` set only that prefix (the path itself and everything
  below it) is protected and the rest of the application keeps its own rules.
- A refusal is always the same ``401 {"detail":"unauthorized"}`` with ``WWW-Authenticate:
  Bearer``, whether the header is missing, malformed, or wrong. Without a configured token the
  answer is the same 401, or, with ``unavailable_detail`` set, ``503 {"detail": <detail>}``: the
  service then tells its caller that the feature is switched off instead of that the caller is
  wrong.

No request is logged here, and the token never appears in a message, an exception, or a ``repr``.
Only the standard library is imported at runtime; Starlette types are used for annotations only.
"""

from __future__ import annotations

import hmac
import json
import os
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from polder_sdk.net import valid_llama_key

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

_SCHEME = b"bearer"
#: Body of every 401 the middleware sends.
REFUSAL_BODY = b'{"detail":"unauthorized"}'
_REFUSAL_HEADERS = [
    (b"content-type", b"application/json"),
    (b"content-length", str(len(REFUSAL_BODY)).encode("ascii")),
    (b"www-authenticate", b"Bearer"),
]
# RFC 6455 policy violation: a WebSocket handshake without the token is closed.
_WS_POLICY_VIOLATION = 1008


def read_token(env_var: str, environ: Mapping[str, str] | None = None) -> str | None:
    """The token in ``env_var``, or None when it is unset or not a valid token.

    A valid token has the format of the llama-server key (:func:`polder_sdk.net.valid_llama_key`):
    16 to 512 characters of the base64, base64url, and token alphabets.
    """
    env = os.environ if environ is None else environ
    value = (env.get(env_var) or "").strip()
    return value if valid_llama_key(value) else None


def _credentials(scope: Scope) -> bytes | None:
    """The credentials of the one ``Authorization: Bearer`` header, else None."""
    found: list[bytes] = [
        value for name, value in scope.get("headers", []) if name == b"authorization"
    ]
    if len(found) != 1:
        return None
    scheme, sep, credentials = found[0].strip().partition(b" ")
    if not sep or scheme.lower() != _SCHEME:
        return None
    return credentials.strip() or None


def authorized(scope: Scope, expected: str | None) -> bool:
    """True when the request carries exactly ``expected`` as its bearer token (constant time)."""
    if expected is None:
        return False
    given = _credentials(scope)
    if given is None:
        return False
    return hmac.compare_digest(given, expected.encode("ascii"))


def _normalized(path: str) -> str:
    """``path`` with runs of slashes folded and case folded, for the prefix test only.

    Routing never sees this value. Folding only widens what counts as protected: ``//projects``
    or ``/Projects`` is refused rather than slipping past the prefix test into a router that
    might still match it.
    """
    parts = [part for part in path.split("/") if part]
    return ("/" + "/".join(parts)).casefold()


class BearerTokenMiddleware:
    """Refuses requests without the service's bearer token (see the module docstring).

    Args:
        app: the wrapped ASGI application.
        token: returns the expected token at request time; None means none is configured, so
            every protected request is refused.
        exempt_paths: exact paths answered without the token (a liveness probe). Only consulted
            when ``path_prefix`` is unset.
        path_prefix: protect only this path and everything below it (``/projects`` protects
            ``/projects`` and ``/projects/...``, not ``/projectsx``). None protects every path.
        unavailable_detail: when set, a protected request while no token is configured gets
            ``503 {"detail": unavailable_detail}`` instead of the 401.
    """

    def __init__(
        self,
        app: ASGIApp,
        token: Callable[[], str | None],
        *,
        exempt_paths: frozenset[str] = frozenset(),
        path_prefix: str | None = None,
        unavailable_detail: str | None = None,
    ) -> None:
        if path_prefix is not None and (
            not path_prefix.startswith("/") or _normalized(path_prefix) == "/"
        ):
            raise ValueError("path_prefix must be an absolute path below '/'")
        self.app = app
        self._token = token
        self._exempt = frozenset(exempt_paths)
        self._prefix = None if path_prefix is None else _normalized(path_prefix)
        self._unavailable: bytes | None = (
            None
            if unavailable_detail is None
            else json.dumps({"detail": unavailable_detail}, separators=(",", ":")).encode("utf-8")
        )

    def __repr__(self) -> str:
        if self._prefix is not None:
            return f"{type(self).__name__}(prefix={self._prefix!r})"
        return f"{type(self).__name__}(exempt={sorted(self._exempt)})"

    def _protected(self, scope: Scope) -> bool:
        path = str(scope.get("path") or "")
        if self._prefix is None:
            return path not in self._exempt
        normalized = _normalized(path)
        return normalized == self._prefix or normalized.startswith(self._prefix + "/")

    async def _refuse_http(self, send: Send, expected: str | None) -> None:
        if expected is None and self._unavailable is not None:
            body = self._unavailable
            headers = [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
            ]
            await send({"type": "http.response.start", "status": 503, "headers": headers})
            await send({"type": "http.response.body", "body": body})
            return
        await send(
            {"type": "http.response.start", "status": 401, "headers": list(_REFUSAL_HEADERS)}
        )
        await send({"type": "http.response.body", "body": REFUSAL_BODY})

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self.app(scope, receive, send)
        elif kind == "http":
            if not self._protected(scope):
                await self.app(scope, receive, send)
                return
            expected = self._token()
            if authorized(scope, expected):
                await self.app(scope, receive, send)
                return
            # The body is never read: a refused upload does not reach the disk.
            await self._refuse_http(send, expected)
        elif kind == "websocket":
            if self._prefix is not None and not self._protected(scope):
                await self.app(scope, receive, send)
                return
            if authorized(scope, self._token()):
                await self.app(scope, receive, send)
                return
            await send({"type": "websocket.close", "code": _WS_POLICY_VIOLATION, "reason": ""})
        # Any other scope type is unknown to the service and gets nothing.
