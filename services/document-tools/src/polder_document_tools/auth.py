"""Bearer-token check of the document-tools service (#120).

run-all creates one random token per run and hands it, in :data:`ENV_TOKEN`, to two children
only: this service and the API gateway. Every route except ``GET /healthz`` needs
``Authorization: Bearer <token>``; without it any local process could upload files, read job
results, or list the tools.

The check is a plain ASGI middleware, not a route dependency: FastAPI reads a multipart body
before dependencies run, and a refused upload must never reach the disk. It denies by default:
:data:`EXEMPT_PATHS` is the only way past it without the token, and non-HTTP scopes other than
``lifespan`` are refused too.

A refusal is always the same 401, whether the header is missing, malformed, or wrong, or the
service has no token: nothing tells a caller which. No request is logged and the token never
appears in a message, an exception, or a ``repr``.
"""

from __future__ import annotations

import hmac
import os
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from polder_sdk.net import valid_llama_key

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

#: The per-run token, in the environment of this service and the gateway (never argv, never a
#: config file key).
ENV_TOKEN = "POLDER_DOCUMENT_TOOLS_TOKEN"

#: The only paths answered without the token (the liveness probe).
EXEMPT_PATHS: frozenset[str] = frozenset({"/healthz"})

_SCHEME = b"bearer"
_REFUSAL_BODY = b'{"detail":"unauthorized"}'
_REFUSAL_HEADERS = [
    (b"content-type", b"application/json"),
    (b"content-length", str(len(_REFUSAL_BODY)).encode("ascii")),
    (b"www-authenticate", b"Bearer"),
]
# RFC 6455 policy violation: a WebSocket handshake without the token is closed.
_WS_POLICY_VIOLATION = 1008


def read_token(environ: Mapping[str, str] | None = None) -> str | None:
    """The token from :data:`ENV_TOKEN`, or None when it is unset or not a valid token.

    A valid token has the format of the llama-server key (:func:`polder_sdk.net.valid_llama_key`):
    16 to 512 characters of the base64, base64url, and token alphabets.
    """
    env = os.environ if environ is None else environ
    value = (env.get(ENV_TOKEN) or "").strip()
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
    """True when the request carries exactly ``expected`` as its bearer token."""
    if expected is None:
        return False
    given = _credentials(scope)
    if given is None:
        return False
    return hmac.compare_digest(given, expected.encode("ascii"))


class BearerTokenMiddleware:
    """Refuses every request but :data:`EXEMPT_PATHS` that lacks the service's bearer token.

    ``token`` returns the expected token at request time (None: none configured, so everything
    but the exempt paths is refused).
    """

    def __init__(self, app: ASGIApp, token: Callable[[], str | None]) -> None:
        self.app = app
        self._token = token

    def __repr__(self) -> str:
        return f"{type(self).__name__}(exempt={sorted(EXEMPT_PATHS)})"

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        kind = scope["type"]
        if kind == "lifespan":
            await self.app(scope, receive, send)
        elif kind == "http":
            if scope.get("path") in EXEMPT_PATHS or authorized(scope, self._token()):
                await self.app(scope, receive, send)
                return
            # The body is never read: a refused upload does not reach the disk.
            await send(
                {"type": "http.response.start", "status": 401, "headers": list(_REFUSAL_HEADERS)}
            )
            await send({"type": "http.response.body", "body": _REFUSAL_BODY})
        elif kind == "websocket":
            if authorized(scope, self._token()):
                await self.app(scope, receive, send)
                return
            await send({"type": "websocket.close", "code": _WS_POLICY_VIOLATION, "reason": ""})
        # Any other scope type is unknown to this service and gets nothing.
