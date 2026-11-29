"""Bearer-token check of the document-tools service (#120).

run-all creates one random token per run and hands it, in :data:`ENV_TOKEN`, to two children
only: this service and the API gateway. Every route except ``GET /healthz`` needs
``Authorization: Bearer <token>``; without it any local process could upload files, read job
results, or list the tools.

The middleware itself lives in :mod:`polder_sdk.bearer`, shared with the filesystem agent's
projects routes. This module binds it to this service: the environment variable and the one
exempt path. It denies by default: :data:`EXEMPT_PATHS` is the only way past it without the
token, and non-HTTP scopes other than ``lifespan`` are refused too.

A refusal is always the same 401, whether the header is missing, malformed, or wrong, or the
service has no token: nothing tells a caller which. No request is logged and the token never
appears in a message, an exception, or a ``repr``.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from polder_sdk import bearer
from polder_sdk.bearer import authorized

if TYPE_CHECKING:
    from starlette.types import ASGIApp

__all__ = ["ENV_TOKEN", "EXEMPT_PATHS", "BearerTokenMiddleware", "authorized", "read_token"]

#: The per-run token, in the environment of this service and the gateway (never argv, never a
#: config file key).
ENV_TOKEN = "POLDER_DOCUMENT_TOOLS_TOKEN"

#: The only paths answered without the token (the liveness probe).
EXEMPT_PATHS: frozenset[str] = frozenset({"/healthz"})


def read_token(environ: Mapping[str, str] | None = None) -> str | None:
    """The token from :data:`ENV_TOKEN`, or None when it is unset or not a valid token.

    A valid token has the format of the llama-server key (:func:`polder_sdk.net.valid_llama_key`):
    16 to 512 characters of the base64, base64url, and token alphabets.
    """
    return bearer.read_token(ENV_TOKEN, environ)


class BearerTokenMiddleware(bearer.BearerTokenMiddleware):
    """Refuses every request but :data:`EXEMPT_PATHS` that lacks the service's bearer token.

    ``token`` returns the expected token at request time (None: none configured, so everything
    but the exempt paths is refused).
    """

    def __init__(self, app: ASGIApp, token: Callable[[], str | None]) -> None:
        super().__init__(app, token, exempt_paths=EXEMPT_PATHS)
