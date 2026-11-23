#!/usr/bin/env python3
"""Print a one-time admin sign-in link for the local API gateway (single-user mode).

With sign-in off, the gateway makes whoever opens ``/admin/claim?code=<claim code>`` the
administrator in that browser (see docs/operations/settings.md). The admin token never leaves
its file and never appears in a URL: this tool reads it where the gateway keeps it and prints a
link with a claim code derived from it, to stdout only:

    python3 tools/admin-url.py

A claim code is ``v1.<issued-at>.<random nonce>.<HMAC-SHA256(token, "claim|iat|nonce")>``
(base64url, no padding). The gateway accepts it for CLAIM_CODE_TTL_S seconds and only once
(apps/api/src/admin/admin-session.service.ts); run the tool again for a new link.

The link uses ``https://`` when the gateway serves TLS (``api.tls``, or
``POLDER_API_TLS_CERT_PATH``) or redirects to it (``identity.requireHttps``, or
``POLDER_IDENTITY_REQUIRE_HTTPS``), else ``http://``; the host is always 127.0.0.1.

Where the token comes from (the rule of apps/api/src/admin/admin-token.ts; the documented place
is "Where the token lives" in docs/operations/settings.md):

1. ``POLDER_ADMIN_TOKEN``, when set;
2. else the file ``admin-token`` in ``POLDER_DATA_DIR``, when set;
3. else the file ``admin-token`` next to the threads database (``threads.databasePath``,
   default ``data/threads.db``, relative to the project root).

The project root and the platform file are found like the gateway finds them: ``POLDER_ROOT``,
else the nearest directory above the working directory with ``profiles/``, ``polder.yaml`` or
``polder.example.yaml`` (else the checkout this tool is in); then ``POLDER_CONFIG``, else
``<POLDER_DATA_DIR>/config/polder.yaml``, else ``polder.yaml``, else ``polder.example.yaml``
there. The port is ``POLDER_API_PORT``, else ``api.port``, else 3000; the database path
``POLDER_THREADS_DATABASE_PATH``, else ``threads.databasePath``. Only those keys and the https
switches above are read, with a small reader for the plain YAML the example uses (block or
one-line ``{...}`` mappings, ``${VAR:-default}`` references): this tool needs nothing beyond the
standard library. When it misreads an unusual file, set the environment variables above.

Exit status 1, with the reason on stderr, when no usable token exists (the gateway has not run
yet, the database is in memory, or the file is not a valid token). In an installed Polder (the
project root has ``bundle.json``) run by hand without ``POLDER_DATA_DIR``, the "no admin token"
message also points at the launcher, which opens a sign-in link when it starts.

A gateway that cannot check or keep the token file private does not use it: it logs a
``SECURITY:`` warning and keeps a token in memory for that run, and no sign-in link exists then.
This tool does not check the file's permissions; when it reads the file it says so on stderr
(MEMORY_MODE_NOTE), so a link that does not work has an explanation.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os
import re
import secrets
import sys
import time
from pathlib import Path

ADMIN_TOKEN_ENV = "POLDER_ADMIN_TOKEN"
DATA_DIR_ENV = "POLDER_DATA_DIR"
ADMIN_TOKEN_FILE = "admin-token"
DEFAULT_PORT = 3000
DEFAULT_DATABASE_PATH = "data/threads.db"
ROOT_FILE_MARKERS = ("polder.yaml", "polder.example.yaml")
TOKEN_PATTERN = re.compile(r"^[A-Za-z0-9_-]{32,}$")
#: Printed to stderr after a link made from the token file.
MEMORY_MODE_NOTE = (
    "note: if the gateway logged a SECURITY warning that its admin token lives in memory, it "
    "does not use this file and this link will not work (see docs/operations/settings.md)"
)
#: Added to the "no admin token" error in an installed Polder when POLDER_DATA_DIR is not set.
LAUNCHER_HINT = (
    "In an installed Polder, start it again with Polder.command (macOS) or Polder.cmd "
    "(Windows): it opens a sign-in link."
)
ENV_REF = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)(?::-([^}]*))?\}")
CHECKOUT = Path(__file__).resolve().parent.parent
#: How long the gateway accepts a claim code (CLAIM_CODE_TTL_S in admin-session.service.ts).
CLAIM_CODE_TTL_S = 300
TRUE_VALUES = {"true", "1", "yes", "on"}
NULL_VALUES = {"", "null", "~"}


class AdminUrlError(Exception):
    """No sign-in link can be printed; the message says why."""


def project_root(env: dict[str, str], cwd: Path) -> Path:
    """``POLDER_ROOT``, else the nearest marked ancestor of ``cwd``, else this checkout."""
    override = env.get("POLDER_ROOT", "").strip()
    if override:
        return (cwd / Path(override).expanduser()).resolve()
    start = cwd.resolve()
    for candidate in (start, *start.parents):
        if (candidate / "profiles").is_dir() or any(
            (candidate / marker).is_file() for marker in ROOT_FILE_MARKERS
        ):
            return candidate
    return CHECKOUT


def config_path(env: dict[str, str], root: Path, cwd: Path) -> Path | None:
    """The platform file the gateway would read, or None when there is none."""
    explicit = env.get("POLDER_CONFIG", "").strip()
    if explicit:
        path = (cwd / Path(explicit).expanduser()).resolve()
        if not path.is_file():
            raise AdminUrlError(f"POLDER_CONFIG points at {path}, which does not exist")
        return path
    data_dir = env.get(DATA_DIR_ENV, "").strip()
    if data_dir:
        in_data_dir = (cwd / Path(data_dir).expanduser()).resolve() / "config" / "polder.yaml"
        if in_data_dir.is_file():
            return in_data_dir
    for name in ROOT_FILE_MARKERS:
        if (root / name).is_file():
            return root / name
    return None


def _scalar(raw: str, env: dict[str, str]) -> str:
    """A plain YAML scalar: comment and quotes removed, ``${VAR:-default}`` resolved."""
    value = raw.strip()
    if value[:1] in {'"', "'"}:
        end = value.find(value[0], 1)
        value = value[1:end] if end > 0 else value[1:]
    else:
        value = re.split(r"\s+#", value, maxsplit=1)[0].strip()

    def resolve(match: re.Match[str]) -> str:
        name, default = match.group(1), match.group(2)
        if name in env:
            return env[name]
        if default is not None:
            return default
        raise AdminUrlError(f"${{{name}}} is not set (referenced in the platform file)")

    return ENV_REF.sub(resolve, value)


def _section_entry(
    text: str, section: str, key: str, env: dict[str, str]
) -> tuple[bool, str | None]:
    """Whether ``section.key`` is set (also as a nested block), and its scalar value if any."""
    found = read_section_key(text, section, key, env, nested_marker=True)
    if found is None:
        return False, None
    if found == _NESTED:
        return True, None
    return found.strip().lower() not in NULL_VALUES, found


_NESTED = "\x00nested"


def read_section_key(
    text: str, section: str, key: str, env: dict[str, str], *, nested_marker: bool = False
) -> str | None:
    """The value of ``section.key`` in a plain YAML text, or None when it is not there.

    A key whose value is a nested block reads as None, or as an internal marker with
    ``nested_marker`` (for ``_section_entry``).
    """
    lines = text.splitlines()
    for index, line in enumerate(lines):
        match = re.match(rf"^{re.escape(section)}:\s*(.*)$", line)
        if not match:
            continue
        rest = match.group(1).strip()
        if rest.startswith("{"):
            body = rest[1 : rest.rfind("}")] if "}" in rest else rest[1:]
            for part in body.split(","):
                name, sep, value = part.partition(":")
                if sep and name.strip() == key:
                    return _scalar(value, env)
            return None
        indent: int | None = None
        for child in lines[index + 1 :]:
            if not child.strip() or child.lstrip().startswith("#"):
                continue
            width = len(child) - len(child.lstrip(" "))
            if width == 0:
                break
            if indent is None:
                indent = width
            if width != indent:
                continue
            name, sep, value = child.strip().partition(":")
            if sep and name.strip() == key:
                if value.strip():
                    return _scalar(value, env)
                return _NESTED if nested_marker else None
        return None
    return None


def token_path(env: dict[str, str], root: Path, cwd: Path, text: str) -> Path | None:
    """The token file, or None when the database is in memory (no state directory)."""
    data_dir = env.get(DATA_DIR_ENV, "").strip()
    if data_dir:
        return (cwd / Path(data_dir).expanduser()).resolve() / ADMIN_TOKEN_FILE
    database = env.get("POLDER_THREADS_DATABASE_PATH", "").strip() or (
        read_section_key(text, "threads", "databasePath", env) or DEFAULT_DATABASE_PATH
    )
    if database == ":memory:":
        return None
    path = Path(database).expanduser()
    return (path if path.is_absolute() else root / path).resolve().parent / ADMIN_TOKEN_FILE


def api_port(env: dict[str, str], text: str) -> int:
    raw = env.get("POLDER_API_PORT", "").strip() or read_section_key(text, "api", "port", env)
    if not raw:
        return DEFAULT_PORT
    if not raw.isdigit() or not 1 <= int(raw) <= 65535:
        raise AdminUrlError(f"api.port must be a port number, got {raw!r}")
    return int(raw)


def uses_https(env: dict[str, str], text: str) -> bool:
    """True when the gateway serves TLS (api.tls) or redirects to https (identity.requireHttps)."""
    if env.get("POLDER_API_TLS_CERT_PATH", "").strip():
        return True
    if _section_entry(text, "api", "tls", env)[0]:
        return True
    raw = env.get("POLDER_IDENTITY_REQUIRE_HTTPS", "").strip()
    if not raw:
        raw = read_section_key(text, "identity", "requireHttps", env) or ""
    return raw.strip().lower() in TRUE_VALUES


def claim_code(token: str, now: float | None = None, nonce: str | None = None) -> str:
    """A claim code for ``token``: valid CLAIM_CODE_TTL_S seconds from ``now``, once."""
    iat = str(int(time.time() if now is None else now))
    nonce = secrets.token_urlsafe(16) if nonce is None else nonce
    digest = hmac.new(token.encode(), f"claim|{iat}|{nonce}".encode(), hashlib.sha256).digest()
    mac = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    return f"v1.{iat}.{nonce}.{mac}"


def admin_url(env: dict[str, str], cwd: Path, now: float | None = None) -> str:
    """A one-time sign-in link on 127.0.0.1, or AdminUrlError saying why there is none."""
    root = project_root(env, cwd)
    path = config_path(env, root, cwd)
    text = path.read_text(encoding="utf-8") if path is not None else ""
    port = api_port(env, text)
    scheme = "https" if uses_https(env, text) else "http"

    token = env.get(ADMIN_TOKEN_ENV, "").strip()
    where = ADMIN_TOKEN_ENV
    if not token:
        file = token_path(env, root, cwd, text)
        if file is None:
            raise AdminUrlError(
                "the threads database is in memory, so the gateway keeps its admin token in "
                f"memory only; set {DATA_DIR_ENV} or {ADMIN_TOKEN_ENV} and restart the gateway"
            )
        if not file.is_file():
            message = (
                f"no admin token at {file}: start the gateway once with sign-in off "
                "(it creates the token), or set POLDER_DATA_DIR as the gateway has it"
            )
            if (root / "bundle.json").is_file() and not env.get(DATA_DIR_ENV, "").strip():
                message = f"{message}. {LAUNCHER_HINT}"
            raise AdminUrlError(message)
        token = file.read_text(encoding="utf-8").strip()
        where = str(file)
    if not TOKEN_PATTERN.fullmatch(token):
        raise AdminUrlError(
            f"the admin token in {where} is not valid (at least 32 characters of A-Z, a-z, 0-9, "
            "_ and -); delete the file and restart the gateway to get a new one"
        )
    return f"{scheme}://127.0.0.1:{port}/admin/claim?code={claim_code(token, now)}"


def main() -> int:
    env = dict(os.environ)
    try:
        url = admin_url(env, Path.cwd())
    except (AdminUrlError, OSError) as err:
        print(f"admin-url: {err}", file=sys.stderr)
        return 1
    print(url)
    if not env.get(ADMIN_TOKEN_ENV, "").strip():
        print(f"admin-url: {MEMORY_MODE_NOTE}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
