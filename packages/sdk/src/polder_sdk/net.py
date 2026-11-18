"""Network guards shared by services that must never listen on a routable interface.

- :func:`require_loopback` keeps a service's bind address on loopback.
- :func:`loopback_hosts_only` wraps an ASGI app (FastAPI, Starlette) so it answers only
  requests whose ``Host`` header names loopback. A web page on another name that resolves to
  127.0.0.1 (DNS rebinding) still sends its own name, so it cannot use the browser to reach
  the service.
- :func:`direct_opener` is a urllib opener that ignores proxy settings from the environment and
  the system, so a request to a local server never leaves the machine through a proxy. Clients
  use it, or httpx's ``trust_env=False``, only when :func:`is_loopback_url` is true: a remote
  server the user opted in to is reached through the configured proxy as before.

Only the standard library is imported at import time: stdlib-only clients such as
:mod:`polder_sdk.embedding_client` use this module. Starlette is imported when an app is
wrapped.
"""

from __future__ import annotations

import ipaddress
import urllib.parse
import urllib.request
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.types import ASGIApp

#: ``Host`` header names a loopback-only service answers to. Starlette's
#: ``TrustedHostMiddleware`` compares the name without the port and keeps the brackets of an
#: IPv6 literal (``[::1]:8001`` is ``[::1]``); the bare ``::1`` is listed as well.
LOOPBACK_HOST_NAMES: tuple[str, ...] = ("127.0.0.1", "localhost", "[::1]", "::1")


def is_loopback(host: str | None) -> bool:
    """True when ``host`` is ``localhost`` or a loopback IP address (``127.0.0.0/8``, ``::1``)."""
    if not host:
        return False
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def is_loopback_url(url: str | None) -> bool:
    """True when the host of ``url`` is loopback (see :func:`is_loopback`).

    A value without a scheme (``127.0.0.1:11434``, as Ollama accepts) is read as ``http://``.
    """
    if not url:
        return False
    text = url.strip()
    if "://" not in text:
        text = f"http://{text}"
    try:
        host = urllib.parse.urlsplit(text).hostname
    except ValueError:
        return False
    return is_loopback(host)


def require_loopback(host: str, service: str) -> str:
    """Return ``host`` unchanged if it is a loopback address; raise ``ValueError`` otherwise.

    Internal services have no authentication of their own. Only the API gateway may talk to
    them, so they never bind to a routable interface.
    """
    if is_loopback(host):
        return host
    raise ValueError(
        f"host must be a loopback address (127.0.0.1, ::1, or localhost), got {host!r}: "
        f"the {service} service has no authentication and must stay behind the API gateway"
    )


def loopback_host_names(bind_host: str | None = None) -> list[str]:
    """The ``Host`` names :func:`loopback_hosts_only` accepts.

    :data:`LOOPBACK_HOST_NAMES`, plus ``bind_host`` when it is another loopback address (such
    as ``127.0.0.2``), so a service bound there can still be reached by its own address.
    """
    names = list(LOOPBACK_HOST_NAMES)
    if bind_host and is_loopback(bind_host):
        bare = bind_host.strip().strip("[]").lower()
        name = f"[{bare}]" if ":" in bare else bare
        if name not in names:
            names.append(name)
    return names


def loopback_hosts_only(app: ASGIApp, bind_host: str | None = None) -> ASGIApp:
    """``app`` behind Starlette's ``TrustedHostMiddleware`` with the loopback names.

    A request whose ``Host`` is not a loopback name gets 400 ``Invalid host header``. A service
    entry point serves the returned app: the gateway and run-all reach the services on
    ``127.0.0.1``, which passes; another name, such as ``evil.example:8001``, does not.
    ``bind_host`` is the address the service listens on (see :func:`loopback_host_names`).
    The app itself is not changed, and lifespan events pass through unchanged.
    """
    from starlette.middleware.trustedhost import TrustedHostMiddleware

    return TrustedHostMiddleware(
        app, allowed_hosts=loopback_host_names(bind_host), www_redirect=False
    )


def direct_opener() -> urllib.request.OpenerDirector:
    """A urllib opener without proxies.

    ``HTTP_PROXY``, ``HTTPS_PROXY`` and the system proxy settings are ignored, so text sent to a
    local server is never handed to a proxy.
    """
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))
