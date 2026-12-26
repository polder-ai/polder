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
- :func:`without_llama_arg_env` drops the ``LLAMA_ARG_*`` variables from an environment before a
  llama-server is started with it.
- :func:`llama_auth_headers` is the ``Authorization`` header for a local llama-server. run-all
  starts its llama-servers with a random API key per run and hands the key to the services it
  starts in :data:`ENV_LLAMA_API_KEY`. A program run-all did not start (a pipeline in a second
  terminal) reads the key from the key file of the installed inference tiers
  (:mod:`polder_sdk.llama_key`), which is then run-all's key too, or else from run-all's
  owner-only run file. The header goes to loopback URLs only: the key never leaves the machine,
  not even to a remote server the user opted in to.

Only the standard library is imported at import time: stdlib-only clients such as
:mod:`polder_sdk.embedding_client` use this module. Starlette is imported when an app is
wrapped, and :mod:`polder_sdk.llama_key` and :mod:`polder_sdk.runfile` when the key is looked up
in a file.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import urllib.parse
import urllib.request
from collections.abc import Mapping
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from starlette.types import ASGIApp

logger = logging.getLogger(__name__)

#: Problems with the installed key file that this process has logged, so each is logged once.
_logged_key_problems: set[str] = set()

#: The API key of the local llama-servers, in the environment of every service run-all starts
#: (the installed inference tiers' key, else random per run; never logged; on disk only in the
#: tiers' key file and run-all's owner-only run file). Unset when no run-all started the process:
#: the key then comes from one of those files, and without them clients send no key, as a
#: llama-server started by hand without one expects.
ENV_LLAMA_API_KEY = "POLDER_LLAMA_API_KEY"

#: llama-server reads each of its options also from a variable with this prefix (for example
#: ``LLAMA_ARG_CACHE_DISK``), compared without regard to case.
LLAMA_ARG_ENV_PREFIX = "LLAMA_ARG_"

#: What a llama-server API key may look like: 16 to 512 characters of the base64, base64url
#: and token alphabets, ASCII only, so it is always a valid header value
#: (``secrets.token_urlsafe(32)``, what run-all makes, is 43 of them).
_LLAMA_KEY = re.compile(r"[A-Za-z0-9._~+/=-]{16,512}")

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


def without_llama_arg_env(env: Mapping[str, str]) -> dict[str, str]:
    """A copy of ``env`` without the ``LLAMA_ARG_*`` variables.

    llama-server reads every option also from a ``LLAMA_ARG_<NAME>`` variable, and some options
    have no command-line flag that turns them off. A variable left in the shell from other
    llama.cpp use would so change how a server that Polder starts runs. Callers filter the
    environment they inherit with this and add the variables a service's own configuration sets
    afterwards. The prefix is compared in upper case, because Windows environment names do not
    differ by case.
    """
    return {
        key: value for key, value in env.items() if not key.upper().startswith(LLAMA_ARG_ENV_PREFIX)
    }


def llama_auth_headers(url: str | None, environ: Mapping[str, str] | None = None) -> dict[str, str]:
    """``{"Authorization": "Bearer <key>"}`` for a request to a local llama-server, else ``{}``.

    Empty when ``url`` is not a loopback URL: the local key is never sent to another machine.
    The key is :data:`ENV_LLAMA_API_KEY` from ``environ`` (default: ``os.environ``); when that
    is unset or blank, the key of the installed inference tiers (see :func:`installed_key`), then
    the ``llama_api_key`` of run-all's run file (see :func:`run_file_key`): a run file a crash
    left behind holds a dead key, and a current one holds the installed key anyway.
    Empty without any, and for a key :func:`valid_llama_key` refuses. Clients call this
    once, when they are built. A urllib client adds the
    header with ``Request.add_unredirected_header``, so a redirect does not carry it elsewhere.
    """
    if not is_loopback_url(url):
        return {}
    env = os.environ if environ is None else environ
    key = (env.get(ENV_LLAMA_API_KEY) or "").strip() or installed_key(env) or run_file_key(env)
    if not valid_llama_key(key):
        return {}
    return {"Authorization": f"Bearer {key}"}


def valid_llama_key(key: str) -> bool:
    """True for a key that fits :data:`_LLAMA_KEY` (the one format, here and in the run file).

    Anything else (too short, too long, white space, non-ASCII) is no key at all: a client
    sends none rather than fail on a header httpx or urllib cannot encode.
    """
    return _LLAMA_KEY.fullmatch(key) is not None


def installed_key(environ: Mapping[str, str] | None = None) -> str:
    """The key of the installed inference tiers (:mod:`polder_sdk.llama_key`), else ``""``.

    Never raises: a missing, unsafe, or unreadable key file gives ``""``. A file that is there but
    gives no key is logged once per process, because the tiers then answer 401.
    """
    try:
        from polder_sdk.llama_key import KeyFileError, key_file, read_key

        try:
            return read_key(key_file(os.environ if environ is None else environ))
        except KeyFileError as exc:  # its text never quotes the file's content
            problem = str(exc)
            if problem not in _logged_key_problems:
                _logged_key_problems.add(problem)
                logger.warning("The inference tiers' API key is not used: %s", problem)
            return ""
    except Exception:  # a client must never fail on the fallback
        return ""


def run_file_key(environ: Mapping[str, str] | None = None) -> str:
    """The llama-server key a running run-all recorded in its run file, else ``""``.

    The run file is ``run.json`` next to ``state.json`` (:func:`polder_sdk.runfile.run_file`),
    read through :func:`polder_sdk.runfile.read_run_file` and its owner-only check: a file
    another user owns or can read gives no key. Never raises: a missing, unsafe, or unreadable
    file, or a run file without a key, gives ``""``.
    """
    try:
        from polder_sdk.runfile import read_run_file, run_file

        info = read_run_file(run_file(os.environ if environ is None else environ))
    except Exception:  # a client must never fail on the fallback
        return ""
    return info.llama_api_key if info is not None else ""


def direct_opener() -> urllib.request.OpenerDirector:
    """A urllib opener without proxies.

    ``HTTP_PROXY``, ``HTTPS_PROXY`` and the system proxy settings are ignored, so text sent to a
    local server is never handed to a proxy.
    """
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))
