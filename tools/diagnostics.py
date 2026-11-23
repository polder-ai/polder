#!/usr/bin/env python3
"""Print a redacted diagnostics report that a beta tester can paste into an issue.

    uv run python tools/diagnostics.py --markdown          # a fenced block to paste
    uv run python tools/diagnostics.py --out report.json   # or a file
    uv run python tools/diagnostics.py --verify            # also hash the model files

The report is one JSON document: the Polder version and git commit, the operating system, CPU
architecture and Python, the hardware report of ``polder_sdk.hardware``, the active and recorded
system profile, whether the models of that profile are on disk, the llama.cpp, uv, node and pnpm
versions, the health of every service in ``tools/run-all.yaml``, and the last lines of the
run-all log.

It never sends anything anywhere. The only network traffic is one body-less GET per enabled
service to 127.0.0.1 (a redirect is reported, never followed); the report goes to stdout or to
``--out``. It reads no document, index, database, or model content: a model file is checked for
existence and size (and, with ``--verify``, hashed).

Everything is redacted before it is printed: the home directory, the user name and the account
SIDs of Windows, the query string and credentials of URLs, tokens, keys and other long key-like
strings. Settings appear only from a small allowlist (profile id, ports, enabled flags), and a
log line that may carry a question, an answer or document text is withheld. Read the output once
before you post it.

Configuration lives in ``tools/diagnostics.yaml``. PyYAML is needed for ``tools/run-all.yaml`` and
``tools/models.yaml``: run the tool with ``uv run`` (a missing PyYAML is reported, not fatal).
Otherwise it uses only the standard library; ``polder_sdk.hardware`` and ``polder_sdk.paths`` are
loaded by file path, like ``tools/setup.py`` does.
"""

from __future__ import annotations

import argparse
import contextlib
import getpass
import hashlib
import http.client
import importlib.util
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import time
import tomllib
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import ModuleType
from typing import Any

# Stdlib-only sibling: the checked reader of the llama.cpp installs. `tools/` is sys.path[0]
# when this script runs as `python tools/diagnostics.py`.
import llama_install

TOOLS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TOOLS_DIR.parent
SDK_SRC = REPO_ROOT / "packages" / "sdk" / "src" / "polder_sdk"
SDK_PYPROJECT = REPO_ROOT / "packages" / "sdk" / "pyproject.toml"
CONFIG_FILE = TOOLS_DIR / "diagnostics.yaml"

REPORT_VERSION = 1
#: Health checks only ever go here. Never configurable: loopback stays loopback.
LOOPBACK = "127.0.0.1"
ENV_PROFILE = "POLDER_PROFILE"
ENV_DATA_DIR = "POLDER_DATA_DIR"
STATE_FILE_NAME = "state.json"
CHECKOUT_STATE_DIR = "data"
LLAMA_ACTIVE_FILE = "active.json"
DEFAULT_LLAMA_INSTALL_DIR = "runtime/llama.cpp"
#: At most this many bytes of a health answer are read.
MAX_HEALTH_BODY = 16 * 1024
HASH_CHUNK = 8 * 1024 * 1024
#: ``git`` is asked for a short hash: a full one is a 40-character run the redactor would mask.
GIT_SHORT = 12

PLACEHOLDER_WITHHELD = "<line withheld: may contain a question, an answer, or document text>"


class DiagnosticsError(Exception):
    """A configuration file is missing or invalid."""


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------

_URL_USERINFO = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://)[^/\s@\"'<>]+@")
_URL_QUERY = re.compile(r"(?i)(\b[a-z][a-z0-9+.-]*://[^\s?#\"'<>]*)[?#][^\s\"'<>]*")
# An access-log request line has no scheme: `"GET /ask?q=text HTTP/1.1"`.
_REQUEST_LINE = re.compile(r"\b(GET|POST|PUT|PATCH|DELETE|HEAD|OPTIONS)(\s+/[^\s?#]*)[?#]\S*")
_SECRET_KEY = (
    r"(?:access[_-]?token|refresh[_-]?token|id[_-]?token|token|api[_-]?key|apikey|secret|"
    r"client[_-]?secret|password|passwd|pwd|authorization|credential|private[_-]?key|"
    r"session[_-]?id|cookie)"
)
_SECRET_ASSIGNMENT = re.compile(
    r"(?i)(?<![A-Za-z0-9])([\"']?)(" + _SECRET_KEY + r")([\"']?)(\s*[=:]\s*)"
    r"((?:(?:Bearer|Basic)\s+)?(?:\"[^\"]*\"|'[^']*'|[^\s,;&\"'}\]]+))"
)
_BEARER = re.compile(r"(?i)\b(Bearer)\s+[A-Za-z0-9._~+/=-]+")
_BASIC = re.compile(r"\b(Basic)\s+[A-Za-z0-9+/=]{8,}")
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]*")
_KEY_PREFIX = re.compile(
    r"\b(?:sk|pk|rk|ghp|gho|ghs|ghu|github_pat|xox[a-z]|AKIA|glpat)[-_A-Za-z0-9]{12,}"
)
# 32 or more base64url or hex characters in a row: a token, a key, a digest.
_LONG_RUN = re.compile(r"(?<![A-Za-z0-9_+\-])[A-Za-z0-9_+\-]{32,}(?![A-Za-z0-9_+\-])")
# A dot and a TLD that starts with a letter keep `python@3.14` and `pkg@1.0.0-alpha` intact.
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@(?:[A-Za-z0-9-]+\.)+[A-Za-z][A-Za-z0-9-]*[A-Za-z0-9]")
# A user, group, or machine SID names an account and its domain or computer:
# S-1-5-21-<a>-<b>-<c>[-<rid>], and S-1-12-1-… for Microsoft Entra accounts. Well-known SIDs
# (S-1-5-18, S-1-5-32-544, S-1-3-4) are the same everywhere and stay.
_ACCOUNT_SID = re.compile(r"(?i)(?<![A-Za-z0-9_-])S-1-(?:5-21|12-1)(?:-\d{1,10}){3,4}(?![0-9-])")
_WINDOWS_USER_DIR = re.compile(r"(?i)([A-Za-z]:[\\/]{1,2}Users[\\/]{1,2})[^\\/\s\"'<>:*?|]+")
_POSIX_USER_DIR = re.compile(r"(?<![\w.])(/(?:Users|home))/[^/\s\"'<>:]+")
# A log line with one of these field names may hold what a person typed or a document said.
_CONTENT_FIELD = re.compile(
    r"(?i)(?<![A-Za-z0-9])[\"']?(question|answer|query|prompt|messages?|content|text|snippet|"
    r"passage|excerpt|completion|document|body|input_value|input|detail)[\"']?\s*[=:]"
)
#: A user name shorter than this is not replaced as a word (it would garble ordinary text);
#: the home directory is replaced whatever the length.
MIN_USER_NAME_WORD = 3


def _path_variants(path: str) -> list[str]:
    """The ways one path can appear in a log: as given, with forward slashes, JSON-escaped."""
    variants = [path]
    if "\\" in path:
        variants.append(path.replace("\\", "/"))
        variants.append(path.replace("\\", "\\\\"))
    return variants


def _path_pattern(path: str) -> re.Pattern[str] | None:
    text = path.rstrip("\\/")
    if not text or text in ("/", "~"):
        return None
    alternatives = sorted({re.escape(v) for v in _path_variants(text)}, key=len, reverse=True)
    return re.compile("(?i)(?:" + "|".join(alternatives) + r")(?=$|[\\/\s\"'<>:,;)\]}])")


class Redactor:
    """Masks what must not leave the machine; built for one report and applied to all of it."""

    def __init__(
        self,
        *,
        home: str | None = None,
        user_names: Sequence[str] = (),
        repo_root: str | None = None,
        data_dir: str | None = None,
    ) -> None:
        self._replacements: list[tuple[re.Pattern[str], str]] = []
        # Most specific first: the checkout and the data directory usually sit under the home.
        for path, replacement in ((repo_root, "<repo>"), (data_dir, "<data>"), (home, "~")):
            pattern = _path_pattern(path) if path else None
            if pattern is not None:
                self._replacements.append((pattern, replacement))
        names = {name for name in user_names if name and len(name) >= MIN_USER_NAME_WORD}
        self._user_pattern = (
            re.compile(
                r"(?i)(?<![A-Za-z0-9])(?:"
                + "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
                + r")(?![A-Za-z0-9])"
            )
            if names
            else None
        )

    def redact(self, text: str) -> str:
        """Return ``text`` with paths, the user name, SIDs, URL queries, and secrets masked."""
        text = _URL_USERINFO.sub(r"\1", text)
        text = _URL_QUERY.sub(r"\1", text)
        text = _REQUEST_LINE.sub(r"\1\2", text)
        for pattern, replacement in self._replacements:
            text = pattern.sub(replacement, text)
        text = _WINDOWS_USER_DIR.sub(r"\1<user>", text)
        text = _POSIX_USER_DIR.sub(r"\1/<user>", text)
        if self._user_pattern is not None:
            text = self._user_pattern.sub("<user>", text)
        text = _ACCOUNT_SID.sub("<sid>", text)
        text = _SECRET_ASSIGNMENT.sub(r"\1\2\3\4<redacted>", text)
        text = _BEARER.sub(r"\1 <redacted>", text)
        text = _BASIC.sub(r"\1 <redacted>", text)
        text = _JWT.sub("<redacted>", text)
        text = _KEY_PREFIX.sub("<redacted>", text)
        text = _EMAIL.sub("<email>", text)
        return _LONG_RUN.sub("<redacted>", text)

    def redact_value(self, value: Any) -> Any:
        """Redact every string in a JSON-like structure (keys of mappings included)."""
        if isinstance(value, str):
            return self.redact(value)
        if isinstance(value, Mapping):
            return {self.redact(str(key)): self.redact_value(item) for key, item in value.items()}
        if isinstance(value, list | tuple):
            return [self.redact_value(item) for item in value]
        return value


def current_user_names(env: Mapping[str, str], home: Path | None) -> list[str]:
    """The account's name as the OS, the environment, and the home folder name it."""
    names: list[str] = []
    for key in ("USER", "USERNAME", "LOGNAME"):
        names.append(env.get(key, "").strip())
    if home is not None:
        names.append(home.name)
    with contextlib.suppress(Exception):  # no account name available (container, odd platform)
        names.append(getpass.getuser())
    seen: dict[str, None] = {}
    for name in names:
        if name:
            seen.setdefault(name)
    return list(seen)


def make_redactor(
    env: Mapping[str, str], root: Path, data_dir: Path | None, home: Path | None = None
) -> Redactor:
    """A redactor for this machine: its home folder, account names, checkout, and data folder."""
    if home is None:
        try:
            home = Path.home()
        except RuntimeError:
            home = None
    return Redactor(
        home=str(home) if home is not None else None,
        user_names=current_user_names(env, home),
        repo_root=str(root),
        data_dir=str(data_dir) if data_dir is not None else None,
    )


def withhold_or_redact(line: str, redactor: Redactor, max_chars: int) -> str:
    """One log line, safe to show: withheld when it names a content field, else redacted."""
    if _CONTENT_FIELD.search(line):
        return PLACEHOLDER_WITHHELD
    text = redactor.redact(line.rstrip("\r\n"))
    if len(text) > max_chars:
        return f"{text[:max_chars]}...[{len(text) - max_chars} more characters]"
    return text


# ---------------------------------------------------------------------------
# Probes (everything that touches the machine; tests replace them)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CommandResult:
    returncode: int
    stdout: str
    stderr: str


Runner = Callable[[Sequence[str], float], CommandResult]


def run_command(cmd: Sequence[str], timeout: float) -> CommandResult:
    """Run an argument list without a shell; captured output, killed after ``timeout``."""
    done = subprocess.run(
        list(cmd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        stdin=subprocess.DEVNULL,
    )
    return CommandResult(done.returncode, done.stdout or "", done.stderr or "")


@dataclass(frozen=True)
class HttpResult:
    """One health answer: the status, a bounded body, or why there was none."""

    status: int | None = None
    body: bytes = b""
    error: str | None = None  # "timeout", "unreachable", "protocol_error"
    elapsed_ms: int | None = None


HttpGet = Callable[[int, str, float], HttpResult]


def http_get_loopback(port: int, path: str, timeout: float) -> HttpResult:
    """GET ``path`` on 127.0.0.1:``port``. No body, no proxy, no redirect is followed."""
    connection = http.client.HTTPConnection(LOOPBACK, port, timeout=timeout)
    started = time.monotonic()
    try:
        # Connect first: a timeout here means nothing answers on the port. Windows reports a
        # closed loopback port as a connect timeout, not as a refusal.
        connection.connect()
    except OSError:
        connection.close()
        return HttpResult(error="unreachable")
    try:
        connection.request(
            "GET", path, headers={"Accept": "application/json", "User-Agent": "polder-diagnostics"}
        )
        response = connection.getresponse()
        body = response.read(MAX_HEALTH_BODY)
        elapsed = round((time.monotonic() - started) * 1000)
        return HttpResult(status=response.status, body=body, elapsed_ms=elapsed)
    except TimeoutError:
        return HttpResult(error="timeout")
    except http.client.HTTPException:
        return HttpResult(error="protocol_error")
    except OSError:
        return HttpResult(error="unreachable")
    finally:
        connection.close()


def load_module_by_path(name: str, path: Path) -> ModuleType:
    """Import a stdlib-only file without its package (``tools/setup.py`` does the same)."""
    if name in sys.modules:
        return sys.modules[name]
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module  # dataclasses resolve annotations through it
    spec.loader.exec_module(module)
    return module


def detect_hardware() -> dict[str, Any]:
    """The ``polder_sdk.hardware`` report as a dictionary (probes that fail are in ``errors``)."""
    module = load_module_by_path("polder_hardware_for_diagnostics", SDK_SRC / "hardware.py")
    report: dict[str, Any] = module.detect_hardware().to_dict()
    return report


def resolve_tool_commands() -> dict[str, list[str] | None]:
    """Command prefixes for uv, node, and pnpm, resolved like the other tools do."""
    helpers = load_module_by_path("bootstrap_helpers", TOOLS_DIR / "bootstrap_helpers.py")
    node = shutil.which("node") or shutil.which("node.exe")
    uv: list[str] | None = helpers.resolve_uv()
    pnpm: list[str] | None = helpers.resolve_pnpm()
    return {"uv": uv, "node": [node] if node else None, "pnpm": pnpm}


@dataclass
class Probes:
    """The injectable edges of the report."""

    hardware: Callable[[], dict[str, Any]] = detect_hardware
    run: Runner = run_command
    http_get: HttpGet = http_get_loopback
    tool_commands: Callable[[], dict[str, list[str] | None]] = resolve_tool_commands
    now: Callable[[], datetime] = lambda: datetime.now(UTC)


@dataclass
class Context:
    """What the collectors share."""

    root: Path
    env: Mapping[str, str]
    config: dict[str, Any]
    probes: Probes
    paths: ModuleType | None
    verify: bool = False
    log_dir: str = ""
    lines: int | None = None
    include_logs: bool = True
    home: Path | None = None  # the user's home folder; None = this account's
    errors: list[str] = field(default_factory=list)

    def data_dir(self) -> Path | None:
        """``POLDER_DATA_DIR`` as the SDK resolves it, or None in checkout mode."""
        if self.paths is None:
            return None
        try:
            result: Path | None = self.paths.data_dir(self.env)
        except ValueError as exc:
            self.errors.append(f"data directory: {exc}")
            return None
        return result


# ---------------------------------------------------------------------------
# Configuration files
# ---------------------------------------------------------------------------


def _read_yaml(path: Path) -> Any:
    try:
        import yaml
    except ImportError as exc:
        raise DiagnosticsError("PyYAML is not installed; run with `uv run python ...`") from exc
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise DiagnosticsError(f"cannot read {path.name}: {exc.strerror or exc}") from exc
    except yaml.YAMLError as exc:
        raise DiagnosticsError(f"{path.name} is not valid YAML") from exc


def load_config(path: Path = CONFIG_FILE) -> dict[str, Any]:
    """Read and check ``tools/diagnostics.yaml``.

    Raises:
        DiagnosticsError: the file is missing, unparseable, or lacks a required value.
    """
    raw = _read_yaml(path)
    if not isinstance(raw, dict):
        raise DiagnosticsError(f"{path.name}: the top level must be a mapping")
    health = raw.get("health")
    logs = raw.get("logs")
    if not isinstance(health, dict) or not isinstance(logs, dict):
        raise DiagnosticsError(f"{path.name}: `health` and `logs` must be mappings")
    numbers = (
        ("command_timeout_s", raw.get("command_timeout_s")),
        ("health.timeout_s", health.get("timeout_s")),
        ("logs.tail_lines", logs.get("tail_lines")),
        ("logs.max_files", logs.get("max_files")),
        ("logs.read_kb", logs.get("read_kb")),
        ("logs.max_line_chars", logs.get("max_line_chars")),
    )
    for name, value in numbers:
        if isinstance(value, bool) or not isinstance(value, int | float) or value <= 0:
            raise DiagnosticsError(f"{path.name}: {name} must be a positive number")
    for name in ("paths_by_type", "paths_by_service"):
        table = health.get(name)
        if not isinstance(table, dict) or not all(
            isinstance(k, str) and isinstance(v, str) and v.startswith("/")
            for k, v in table.items()
        ):
            raise DiagnosticsError(f"{path.name}: health.{name} must map names to /paths")
    ports = health.get("default_ports_by_type")
    if not isinstance(ports, dict) or not all(
        isinstance(k, str) and isinstance(v, int) and not isinstance(v, bool) and 0 < v < 65536
        for k, v in ports.items()
    ):
        raise DiagnosticsError(f"{path.name}: health.default_ports_by_type must map types to ports")
    keys = health.get("reported_keys")
    if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
        raise DiagnosticsError(f"{path.name}: health.reported_keys must be a list of names")
    if not isinstance(logs.get("default_prefix"), str) or not logs["default_prefix"]:
        raise DiagnosticsError(f"{path.name}: logs.default_prefix must be a non-empty string")
    return raw


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


# ---------------------------------------------------------------------------
# Sections
# ---------------------------------------------------------------------------


def sdk_version(pyproject: Path = SDK_PYPROJECT) -> str | None:
    """The version in ``packages/sdk/pyproject.toml``: the version of Polder."""
    try:
        data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return None
    version = _mapping(data.get("project")).get("version")
    return version if isinstance(version, str) else None


def git_facts(ctx: Context) -> dict[str, Any]:
    """The short commit of a checkout and whether it has uncommitted changes."""
    if not (ctx.root / ".git").exists() or shutil.which("git") is None:
        return {"git_commit": None, "git_dirty": None}
    base = ["git", "-C", str(ctx.root)]
    timeout = float(ctx.config["command_timeout_s"])
    commit: str | None = None
    dirty: bool | None = None
    try:
        head = ctx.probes.run([*base, "rev-parse", f"--short={GIT_SHORT}", "HEAD"], timeout)
        if head.returncode == 0 and head.stdout.strip():
            commit = head.stdout.strip().splitlines()[0]
            status = ctx.probes.run(
                [*base, "status", "--porcelain", "--untracked-files=no"], timeout
            )
            if status.returncode == 0:
                dirty = bool(status.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        ctx.errors.append("git: could not run")
    return {"git_commit": commit, "git_dirty": dirty}


def system_facts(hardware: Mapping[str, Any]) -> dict[str, Any]:
    """OS, architecture, and Python: from the hardware report where it has them."""
    return {
        "os": hardware.get("os") or sys.platform,
        "os_version": hardware.get("os_version") or None,
        "arch": hardware.get("arch") or None,
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "python_arch": hardware.get("python_arch") or None,
    }


def state_file_path(ctx: Context) -> Path:
    """``<data>/state.json`` with a data directory, else ``<root>/data/state.json``."""
    data = ctx.data_dir()
    if data is not None:
        return data / STATE_FILE_NAME
    return ctx.root / CHECKOUT_STATE_DIR / STATE_FILE_NAME


def profile_facts(ctx: Context) -> dict[str, Any]:
    """The profile in this shell, the profile ``state.json`` recorded, and the one in use.

    Only the profile id, its role, how it was chosen, when, and the hardware fingerprint are
    copied: no other value of ``state.json`` or of the profile file.
    """
    env_id = ctx.env.get(ENV_PROFILE, "").strip() or None
    recorded: dict[str, Any] = {}
    state_path = state_file_path(ctx)
    if state_path.is_file():
        try:
            document = json.loads(state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            ctx.errors.append("state.json: not readable JSON")
            document = {}
        entry = _mapping(_mapping(document).get("profile"))
        for key in ("id", "chosen", "recorded_at", "hardware_fingerprint"):
            if isinstance(entry.get(key), str):
                recorded[key] = entry[key]
    active = env_id or recorded.get("id")
    role: str | None = None
    if active:
        role = _profile_role(ctx, active)
    return {
        "active": active,
        "source": "environment" if env_id else ("state.json" if recorded else "none"),
        "environment_id": env_id,
        "recorded": recorded or None,
        "role": role,
        "mismatch": bool(env_id and recorded.get("id") and env_id != recorded["id"]),
    }


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def _profile_file(ctx: Context, profile_id: str) -> Path | None:
    if not _SAFE_ID.match(profile_id):
        return None
    override = ctx.env.get("POLDER_PROFILES_DIR", "").strip()
    directory = Path(override).expanduser() if override else ctx.root / "profiles"
    path = directory / f"{profile_id}.yaml"
    return path if path.is_file() else None


def _profile_header(ctx: Context, profile_id: str) -> dict[str, Any]:
    path = _profile_file(ctx, profile_id)
    if path is None:
        return {}
    try:
        return _mapping(_mapping(_read_yaml(path)).get("profile"))
    except DiagnosticsError as exc:
        ctx.errors.append(f"profile {profile_id}: {exc}")
        return {}


def _profile_role(ctx: Context, profile_id: str) -> str | None:
    role = _profile_header(ctx, profile_id).get("role")
    return role if isinstance(role, str) else None


def configured_models_dir(ctx: Context) -> Path | None:
    """The relocated models folder: ``paths.modelsDir`` of polder.yaml, else ``<data>/models``."""
    if ctx.paths is None:
        return None
    override = ""
    candidates: list[Path] = []
    data_file = ctx.paths.platform_config_file(ctx.env) if ctx.data_dir() else None
    if data_file is not None:
        candidates.append(data_file)
    candidates.append(ctx.root / "polder.yaml")
    for candidate in candidates:
        if candidate.is_file():
            try:
                raw = _read_yaml(candidate)
            except DiagnosticsError as exc:
                ctx.errors.append(f"polder.yaml: {exc}")
                break
            value = _mapping(_mapping(raw).get("paths")).get("modelsDir")
            override = os.path.expandvars(value) if isinstance(value, str) else ""
            break
    try:
        result: Path | None = ctx.paths.relocated_models_dir(override or None, ctx.env)
    except ValueError as exc:
        ctx.errors.append(f"paths.modelsDir: {exc}")
        return None
    return result


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(HASH_CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _hf_cache_dir(ctx: Context, models: Path | None) -> Path:
    if ctx.env.get("HF_HUB_CACHE"):
        return Path(ctx.env["HF_HUB_CACHE"])
    if ctx.env.get("HF_HOME"):
        return Path(ctx.env["HF_HOME"]) / "hub"
    if models is not None:
        return models / "huggingface" / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def model_facts(ctx: Context, profile: Mapping[str, Any]) -> dict[str, Any]:
    """Which models of the active profile are on disk: existence and size, never content."""
    try:
        raw = _mapping(_read_yaml(ctx.root / "tools" / "models.yaml"))
    except DiagnosticsError as exc:
        return {"error": str(exc), "entries": []}
    active = profile.get("active")
    models_dir = configured_models_dir(ctx)
    entries: list[dict[str, Any]] = []
    for item in raw.get("models") or []:
        entry = _mapping(item)
        name = entry.get("name")
        if not isinstance(name, str):
            continue
        profiles = entry.get("profiles") or []
        if active and profiles and active not in profiles:
            continue
        kind = entry.get("kind")
        fact: dict[str, Any] = {"name": name, "kind": kind, "present": None}
        if kind == "gguf" and isinstance(entry.get("target_path"), str) and ctx.paths is not None:
            target = Path(
                ctx.paths.model_path(entry["target_path"], root=ctx.root, models=models_dir)
            )
            fact["present"] = target.is_file()
            if target.is_file():
                size = target.stat().st_size
                fact["size_bytes"] = size
                expected = entry.get("size")
                fact["size_matches"] = size == expected if isinstance(expected, int) else None
                if ctx.verify:
                    pinned = entry.get("sha256")
                    fact["sha256_ok"] = (
                        sha256_file(target) == str(pinned).lower() if pinned else None
                    )
        elif kind == "hf" and isinstance(entry.get("repo_id"), str):
            repo = _hf_cache_dir(ctx, models_dir) / (
                "models--" + entry["repo_id"].replace("/", "--")
            )
            snapshots = repo / "snapshots"
            revision = entry.get("revision")
            if isinstance(revision, str) and revision:
                fact["present"] = (snapshots / revision).is_dir()
            else:
                fact["present"] = snapshots.is_dir() and any(snapshots.iterdir())
        entries.append(fact)
    return {
        "profile": active,
        "all_profiles": not active,
        "relocated": models_dir is not None,
        "entries": entries,
    }


def _first_line(text: str, limit: int = 120) -> str:
    for line in text.splitlines():
        if line.strip():
            return line.strip()[:limit]
    return ""


def tool_version(ctx: Context, prefix: list[str] | None) -> dict[str, Any]:
    """``found`` and the first line of ``--version``."""
    if not prefix:
        return {"found": False, "version": None}
    try:
        done = ctx.probes.run([*prefix, "--version"], float(ctx.config["command_timeout_s"]))
    except subprocess.TimeoutExpired:
        return {"found": True, "version": None, "error": "timed out"}
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return {"found": True, "version": None, "error": type(exc).__name__}
    text = _first_line(done.stdout) or _first_line(done.stderr)
    return {"found": True, "version": text or None}


def llama_install_root(ctx: Context) -> Path:
    """``install_dir`` of tools/llama.yaml (relative to the checkout), else the default."""
    configured = DEFAULT_LLAMA_INSTALL_DIR
    try:
        raw = _mapping(_read_yaml(ctx.root / "tools" / "llama.yaml"))
        value = raw.get("install_dir")
        if isinstance(value, str) and value.strip():
            configured = value.strip()
    except DiagnosticsError:
        pass
    path = Path(configured).expanduser()
    return path if path.is_absolute() else ctx.root / path


def _profile_backend_build(
    ctx: Context, root: Path, backend: str
) -> tuple[Path | None, str, dict[str, Any]] | None:
    """The build for a profile's ``llama.backend``, as run-all picks it; None to look further.

    None when the backend has no build in tools/llama.yaml for this platform or is not
    installed. A damaged or foreign build is reported (run-all refuses to start it).
    """
    try:
        raw = _mapping(_read_yaml(ctx.root / "tools" / "llama.yaml"))
        os_name, arch = llama_install.detect_platform()
    except (DiagnosticsError, llama_install.LlamaInstallError):
        return None
    version = str(raw.get("version") or "").strip()
    listed = {
        str(item.get("backend", "")).strip().lower()
        for item in raw.get("assets") or []
        if isinstance(item, dict)
        and (str(item.get("os", "")).lower(), str(item.get("arch", "")).lower()) == (os_name, arch)
    }
    if backend not in listed:
        return None
    record = {"version": version, "backend": backend}
    try:
        build = llama_install.install_for_backend(root, version, os_name, arch, backend)
    except llama_install.LlamaInstallError:
        return None, "profile backend (refused: damaged or foreign install)", record
    if build is None:
        return None
    return build.server, "profile backend" if build.pinned else "profile backend (unpinned)", record


def find_llama_server(
    ctx: Context, profile_id: str | None
) -> tuple[Path | None, str, dict[str, Any]]:
    """Locate llama-server like run-all does: profile ``llama.dir``, the build for the profile's
    ``llama.backend``, active.json, current/, PATH.

    Returns the path (or None), where it came from, and the install record's allowlisted keys.
    """
    name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    backend = ""
    if profile_id:
        header = _profile_header(ctx, profile_id)
        wanted = _mapping(header.get("llama")).get("backend")
        backend = wanted.strip().lower() if isinstance(wanted, str) else ""
        configured = _mapping(header.get("llama")).get("dir")
        if isinstance(configured, str) and configured:
            external = Path(configured).expanduser()
            if external.is_dir():
                for path in external.rglob(name):
                    if path.is_file():
                        return path, "profile", {}
            return None, "profile (llama.dir has no server)", {}
    root = llama_install_root(ctx)
    if backend:
        by_backend = _profile_backend_build(ctx, root, backend)
        if by_backend is not None:
            return by_backend
    record: dict[str, Any] = {}
    record_path = root / LLAMA_ACTIVE_FILE
    if record_path.is_file():
        try:
            data = _mapping(json.loads(record_path.read_text(encoding="utf-8")))
        except (OSError, ValueError):
            data = {}
        record = {
            k: data[k] for k in ("version", "backend", "asset") if isinstance(data.get(k), str)
        }
        # The record is untrusted (#69): checked as setup-llama.py and run-all check it.
        try:
            active = llama_install.active_server(root)
        except llama_install.ActiveRecordError:
            active = None
        if active is not None:
            return Path(str(active["server"])), "active.json", record
        return None, "active.json (refused: unsafe or missing server)", record
    current = root / "current" / name
    if current.is_file():
        return current, "current", record
    found = shutil.which("llama-server")
    return (Path(found), "PATH", record) if found else (None, "none", record)


def llama_facts(ctx: Context, profile_id: str | None) -> dict[str, Any]:
    """Whether a llama.cpp runtime is installed, and which version it reports."""
    server, source, record = find_llama_server(ctx, profile_id)
    fact: dict[str, Any] = {
        "found": server is not None,
        "source": source,
        "recorded": record or None,
    }
    if server is None:
        fact["version"] = None
        return fact
    try:
        done = ctx.probes.run([str(server), "--version"], float(ctx.config["command_timeout_s"]))
    except subprocess.TimeoutExpired:
        fact["version"] = None
        fact["error"] = "timed out"
        return fact
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        fact["version"] = None
        fact["error"] = type(exc).__name__
        return fact
    lines = [ln.strip() for ln in (done.stdout + "\n" + done.stderr).splitlines() if ln.strip()]
    version = next((ln for ln in lines if "version" in ln.lower()), lines[0] if lines else "")
    fact["version"] = version[:120] or None
    return fact


_SHORT_WORD = re.compile(r"^[\w .+-]{1,40}$")


def reported_fields(body: bytes, keys: Sequence[str]) -> dict[str, str]:
    """Copy ``keys`` from a JSON health answer when the value is a short word or version."""
    try:
        data = json.loads(body.decode("utf-8", errors="replace"))
    except ValueError:
        return {}
    result: dict[str, str] = {}
    if isinstance(data, dict):
        for key in keys:
            value = data.get(key)
            if isinstance(value, str) and _SHORT_WORD.match(value):
                result[key] = value
    return result


def _config_present(ctx: Context, spec: Mapping[str, Any]) -> bool | None:
    """Whether a service that ``requires_config`` has it (run-all skips it otherwise)."""
    required = str(spec.get("requires_config") or "").strip()
    if not required:
        return None
    if (ctx.root / required).is_file():
        return True
    if ctx.paths is not None and ctx.data_dir() is not None:
        counterpart = ctx.paths.config_file_for(required, ctx.env)
        if counterpart is not None and counterpart.is_file():
            return True
    env_name = str(spec.get("config_env") or "").strip()
    return bool(env_name and ctx.env.get(env_name, "").strip())


def service_facts(ctx: Context, run_all: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Health of every service of ``tools/run-all.yaml``: one loopback GET each."""
    health = ctx.config["health"]
    timeout = float(health["timeout_s"])
    results: list[dict[str, Any]] = []
    for name, raw_spec in _mapping(run_all.get("services")).items():
        spec = _mapping(raw_spec)
        service_type = spec.get("type")
        port = spec.get("port", health["default_ports_by_type"].get(service_type))
        enabled = spec.get("enabled", True) is not False
        fact: dict[str, Any] = {
            "name": name,
            "type": service_type,
            "port": port if isinstance(port, int) and not isinstance(port, bool) else None,
            "enabled": enabled,
        }
        path = health["paths_by_service"].get(name) or health["paths_by_type"].get(service_type)
        if not enabled:
            fact["state"] = "disabled"
        elif fact["port"] is None or path is None:
            fact["state"] = "not_probed"
        elif _config_present(ctx, spec) is False:
            fact["state"] = "not_configured"
        else:
            fact["url"] = f"http://{LOOPBACK}:{fact['port']}{path}"
            result = ctx.probes.http_get(fact["port"], path, timeout)
            fact.update(_health_state(result, health["reported_keys"]))
        results.append(fact)
    return results


def _health_state(result: HttpResult, keys: Sequence[str]) -> dict[str, Any]:
    if result.status is None:
        return {"state": result.error or "unreachable"}
    if 200 <= result.status < 300:
        state = "ok"
    elif 300 <= result.status < 400:
        state = "redirect_not_followed"
    else:
        state = "http_error"
    fact: dict[str, Any] = {"state": state, "http_status": result.status}
    if result.elapsed_ms is not None:
        fact["latency_ms"] = result.elapsed_ms
    reported = reported_fields(result.body, keys) if state == "ok" else {}
    if reported:
        fact["reported"] = reported
    return fact


_EXPAND_LEFTOVER = re.compile(r"\$\{?\w+\}?|%\w+%")


def resolve_log_dir(ctx: Context, run_all: Mapping[str, Any]) -> Path | None:
    """``--log-dir``, else ``logging.dir`` of run-all.yaml, else ``<data>/logs/run-all``."""
    logging_config = _mapping(run_all.get("logging"))
    raw = ctx.log_dir.strip() or str(logging_config.get("dir") or "").strip()
    if raw:
        expanded = os.path.expandvars(raw)
        if _EXPAND_LEFTOVER.search(expanded):
            return None
        return Path(expanded).expanduser()
    if ctx.paths is not None and ctx.data_dir() is not None:
        fallback: Path | None = ctx.paths.logs_dir("run-all", ctx.env)
        return fallback
    return None


def log_files(directory: Path, prefix: str) -> list[Path]:
    """Daily log files ``<prefix>-YYYY-MM-DD[.N].log``, oldest first (by the name, not mtime)."""
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d{{4}}-\d{{2}}-\d{{2}})(?:\.(\d+))?\.log$")
    found: list[tuple[str, int, Path]] = []
    try:
        children = list(directory.iterdir())
    except OSError:
        return []
    for child in children:
        match = pattern.match(child.name)
        if match and child.is_file() and not child.is_symlink():
            found.append((match.group(1), int(match.group(2) or 0), child))
    return [path for _, _, path in sorted(found)]


def tail_lines(path: Path, count: int, max_bytes: int) -> list[str]:
    """The last ``count`` lines of a file, reading at most ``max_bytes`` from its end."""
    with path.open("rb") as handle:
        size = handle.seek(0, os.SEEK_END)
        start = max(0, size - max_bytes)
        handle.seek(start)
        data = handle.read()
    lines = data.decode("utf-8", errors="replace").splitlines()
    if start > 0 and lines:
        lines = lines[1:]  # the first line was cut in the middle
    return lines[-count:] if count > 0 else []


def log_facts(ctx: Context, run_all: Mapping[str, Any], redactor: Redactor) -> dict[str, Any]:
    """The last lines of the newest run-all log files, redacted."""
    cfg = ctx.config["logs"]
    count = ctx.lines if ctx.lines is not None else int(cfg["tail_lines"])
    directory = resolve_log_dir(ctx, run_all)
    if directory is None:
        return {
            "directory": None,
            "files": [],
            "lines": [],
            "note": "no run-all log directory is configured; start run-all with --log-dir",
        }
    prefix = str(_mapping(run_all.get("logging")).get("file_prefix") or cfg["default_prefix"])
    files = log_files(directory, prefix)[-int(cfg["max_files"]) :]
    collected: list[str] = []
    used: list[str] = []
    for path in reversed(files):
        if len(collected) >= count:
            break
        try:
            chunk = tail_lines(path, count - len(collected), int(cfg["read_kb"]) * 1024)
        except OSError:
            ctx.errors.append(f"log {path.name}: not readable")
            continue
        collected = [*chunk, *collected]
        used.append(path.name)
    shown = [withhold_or_redact(line, redactor, int(cfg["max_line_chars"])) for line in collected]
    return {
        "directory": str(directory),
        "files": list(reversed(used)),
        "lines": shown,
        "withheld": sum(1 for line in shown if line == PLACEHOLDER_WITHHELD),
    }


# ---------------------------------------------------------------------------
# The report
# ---------------------------------------------------------------------------


def collect_report(ctx: Context) -> dict[str, Any]:
    """Gather every section. A section that fails adds a line to ``errors`` and the rest runs."""

    def guard(label: str, fn: Callable[[], Any], default: Any) -> Any:
        try:
            return fn()
        except Exception as exc:  # a probe must never stop the report
            ctx.errors.append(f"{label}: {type(exc).__name__}: {exc}")
            return default

    run_all_file = ctx.root / "tools" / "run-all.yaml"
    run_all: dict[str, Any] = {}
    try:
        run_all = _mapping(_read_yaml(run_all_file))
    except DiagnosticsError as exc:
        ctx.errors.append(f"run-all.yaml: {exc}")

    hardware: dict[str, Any] = guard("hardware", ctx.probes.hardware, {})
    profile = guard("profile", lambda: profile_facts(ctx), {"active": None})
    commands = guard("tools", ctx.probes.tool_commands, {})
    data_dir = ctx.data_dir()
    redactor = make_redactor(ctx.env, ctx.root, data_dir, ctx.home)

    report: dict[str, Any] = {
        "diagnostics_version": REPORT_VERSION,
        "generated_at": ctx.probes.now().isoformat(timespec="seconds"),
        "polder": {"version": sdk_version(ctx.root / "packages" / "sdk" / "pyproject.toml")}
        | guard("git", lambda: git_facts(ctx), {}),
        "system": system_facts(hardware),
        "hardware": hardware,
        "profile": profile,
        "data_directory_mode": data_dir is not None,
        "models": guard("models", lambda: model_facts(ctx, profile), {"entries": []}),
        "tools": {
            "uv": guard("uv", lambda: tool_version(ctx, commands.get("uv")), {}),
            "node": guard("node", lambda: tool_version(ctx, commands.get("node")), {}),
            "pnpm": guard("pnpm", lambda: tool_version(ctx, commands.get("pnpm")), {}),
            "llama_cpp": guard("llama.cpp", lambda: llama_facts(ctx, profile.get("active")), {}),
        },
        "services": guard("services", lambda: service_facts(ctx, run_all), []),
    }
    if ctx.include_logs:
        report["logs"] = guard("logs", lambda: log_facts(ctx, run_all, redactor), {})
    report["errors"] = ctx.errors
    redacted: dict[str, Any] = redactor.redact_value(report)
    return redacted


def render_json(report: Mapping[str, Any]) -> str:
    return json.dumps(report, indent=2, ensure_ascii=False)


def render_markdown(report: Mapping[str, Any]) -> str:
    """The report in a code fence long enough that nothing inside it can close it."""
    body = render_json(report)
    longest = max((len(m) for m in re.findall(r"`+", body)), default=0)
    fence = "`" * max(3, longest + 1)
    return f"{fence}json\n{body}\n{fence}\n"


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="diagnostics.py",
        description=(
            "Print a redacted JSON report of this installation for a bug report. The report "
            "goes to stdout or to --out and is never sent anywhere. Nothing is read from your "
            "documents, indices, databases, or models; the only network traffic is one GET per "
            "service to 127.0.0.1."
        ),
    )
    parser.add_argument(
        "--markdown", action="store_true", help="print a fenced code block, ready to paste"
    )
    parser.add_argument("--out", metavar="FILE", help="write the report to FILE instead of stdout")
    parser.add_argument(
        "--lines", type=int, metavar="N", help="log lines to include (default: diagnostics.yaml)"
    )
    parser.add_argument("--no-logs", action="store_true", help="leave the log lines out")
    parser.add_argument(
        "--verify", action="store_true", help="also hash the model files (slow; reads each file)"
    )
    parser.add_argument(
        "--log-dir", default="", metavar="DIR", help="directory of the run-all log files"
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.lines is not None and args.lines < 0:
        print("[diagnostics] ERROR: --lines must be 0 or more", file=sys.stderr)
        return 2
    try:
        config = load_config()
    except DiagnosticsError as exc:
        print(f"[diagnostics] ERROR: {exc}", file=sys.stderr)
        return 2
    try:
        paths: ModuleType | None = load_module_by_path(
            "polder_paths_for_diagnostics", SDK_SRC / "paths.py"
        )
    except ImportError:
        paths = None
    ctx = Context(
        root=REPO_ROOT,
        env=os.environ,
        config=config,
        probes=Probes(),
        paths=paths,
        verify=args.verify,
        log_dir=args.log_dir,
        lines=args.lines,
        include_logs=not args.no_logs,
    )
    report = collect_report(ctx)
    text = render_markdown(report) if args.markdown else render_json(report) + "\n"
    if args.out:
        try:
            Path(args.out).write_text(text, encoding="utf-8")
        except OSError as exc:
            print(f"[diagnostics] ERROR: cannot write {args.out}: {exc.strerror}", file=sys.stderr)
            return 1
        print(f"[diagnostics] wrote {args.out}; read it once before you share it", file=sys.stderr)
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
