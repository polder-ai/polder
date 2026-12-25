#!/usr/bin/env python3
"""Download and verify the models listed in ``tools/models.yaml``.

Operator tool: run it once per machine, and again when a model changes. This is Polder's one
networked phase (ADR 0008): the services themselves never download anything, and they run with
``HF_HUB_OFFLINE=1``.

Commands::

    uv run python tools/download-models.py list                         # inventory + licenses
    uv run python tools/download-models.py download --profile cpu-16gb  # fetch + verify
    uv run python tools/download-models.py verify --only qwen3.5-4b-q4_k_m
    uv run python tools/download-models.py compute                      # print SHA256 of files
    uv run python tools/download-models.py pin --only bge-m3 --write-hashes pinned.yaml

Why pinning matters: llama.cpp parses GGUF metadata at load time, and parser
bugs in that code path have been security issues before, so a swapped model
file can be an attack vector. Every ``gguf`` entry carries a SHA256 pin; a
download that does not match is deleted, and ``verify`` (wired into the
inference-server units as ``ExecStartPre=``) fails so the server never starts on
an unverified file. ``hf`` entries pin a commit and, under ``files:``, the SHA256 of
every file; an entry without ``files:`` is refused unless ``--allow-unpinned`` is passed,
like a GGUF entry without ``sha256``. ``pin --write-hashes <copy.yaml>`` takes the hashes
from the repository listing (LFS files) or a small download (Git files) and writes them
into a copy of the inventory for the maintainer to review and commit.

Licenses: every entry names its license. Entries with a ``license_warning``
(non-commercial or otherwise restricted terms) are refused unless you pass
``--accept-license <license-id or model name>`` after reading the terms.

Network: every request goes to a host in ``ALLOWED_HOSTS`` over HTTPS, and every redirect hop
is checked against the same list; ``HF_ENDPOINT`` and other mirrors are ignored. The system's
proxy settings apply (environment variables, else the macOS or Windows settings) unless
``--no-proxy`` is passed. ``gguf``
files and the files of ``hf`` snapshots are fetched from ``huggingface.co/<repo>/resolve/<rev>``
by this script (standard library only); ``hf`` files land in the Hugging Face cache layout
(``blobs/``, ``snapshots/<rev>/``, ``refs/``) that the services read offline. An entry's
``allow_patterns`` limits a snapshot to the files a service loads. ``ollama`` tags are pulled
by ``tools/setup-ollama.py``.

Interrupted downloads resume: the ``.part`` file stays, and the next run asks for the missing
bytes with an HTTP range request, but only when the ``.part`` is the very file an earlier run of
this script created for the same URL and pin, and the server confirms with ``206`` that it is
sending the rest of the same object. Otherwise the download starts over. Transient errors
(timeouts, dropped connections, HTTP 429 and 5xx) are retried with exponential backoff
(``--retries``). The SHA256 is checked over the whole file before it is moved into place.

Progress: human-readable by default; ``--progress json`` prints one JSON object per event on
standard output (``model``, ``file``, ``phase``, ``bytes``, ``total``, ``rate``, ``eta``) and
moves every other message to standard error. See docs/operations/model-downloads.md.

Gated repositories need ``HF_TOKEN`` in the environment; it is sent to
huggingface.co only, never to the download CDN it redirects to.

Where models land: a relative ``target_path`` starts at the repository root, so in
a checkout GGUF files go to ``models/``. With ``POLDER_DATA_DIR`` set, or
``paths.modelsDir`` in ``polder.yaml``, a leading ``models/`` maps onto that models
directory instead, and ``HF_HOME`` defaults to ``<models>/huggingface`` (an
``HF_HOME`` already in the environment wins). See ``polder_sdk.paths``. A download
creates that folder owner-only, leaves a ``.polder-models`` marker in it (the
cleanup tool deletes unattended only in a marked folder), and warns when other
users could write to it.

Without a network, import an offline model pack instead: ``tools/model-pack.py``.
"""

from __future__ import annotations

import argparse
import contextlib
import fnmatch
import hashlib
import http.client
import json
import os
import re
import shutil
import ssl
import stat
import sys
import tempfile
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import IO, Any, BinaryIO, TextIO

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "tools" / "models.yaml"
KINDS = ("gguf", "hf", "ollama")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
REPO_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*/[A-Za-z0-9][A-Za-z0-9._-]*$")
CONTENT_RANGE_RE = re.compile(r"^bytes (\d+)-(\d+)/(\d+)$")
GLOB_CHARS = frozenset("*?[")
CHUNK = 8 * 1024 * 1024
#: The repository file listing is a small JSON document; anything larger is refused.
LISTING_LIMIT = 16 * 1024 * 1024
DEFAULT_RETRIES = 5
#: The most a file without a ``size`` in models.yaml may grow to, with or without a
#: Content-Length; a ``size`` caps its own entry.
MAX_FILE_BYTES = 64 * 1024**3
#: ``pin`` downloads a file stored in Git (not LFS) to hash it only below this size.
SMALL_FILE_LIMIT = 20 * 1024**2

# ---------------------------------------------------------------------------
# Network policy (ADR 0008)
# ---------------------------------------------------------------------------

HF_HOST = "huggingface.co"
HF_ENDPOINT = f"https://{HF_HOST}"

#: Every host the setup phase may contact, by exact name (ADR 0008).
#:
#: ``huggingface.co`` serves the repository API and the ``/resolve/`` URLs. For a large file it
#: answers with a redirect to a short-lived signed URL on one of its download hosts:
#:
#: * ``cdn-lfs.hf.co``, ``cdn-lfs-us-1.hf.co``, ``cdn-lfs-eu-1.hf.co``: Git LFS objects, and the
#:   same three names under ``huggingface.co``, which older objects still redirect to.
#: * ``cas-bridge.xethub.hf.co``: files stored with Xet, served as one plain HTTPS object to
#:   clients that do not speak the Xet protocol, such as this script.
#: * ``us.aws.cdn.hf.co``: where ``huggingface.co`` now redirects files stored with Xet (signed
#:   ``/xet-bridge-us/...`` URLs); observed in November 2026 for every GGUF file and every
#:   large ``hf`` snapshot file in tools/models.yaml (#79). Listed by exact name, not as a
#:   ``*.cdn.hf.co`` suffix: no other name under ``cdn.hf.co`` appeared in a redirect, and a
#:   new one should stop the download and get a review rather than pass silently.
#:
#: Where the names come from: huggingface_hub 2.4.0 (the version in uv.lock) names no download
#: host. It follows any redirect that leaves its Hub origins (``utils/_http.py``,
#: ``_HUB_ORIGINS``) as "a signed CDN url", and hf_xet 1.8.0 receives its CAS server per request
#: in the ``X-Xet-Cas-Url`` header. This list is therefore Hugging Face's own download hosts as
#: published and observed in redirects, and ADR 0008 requires confirming it against the traffic
#: of a real download. Every redirect hop is checked; a redirect to any other host stops the
#: download and names that host. Changing this set needs a security review, and
#: tools/tests/test_download_models.py pins it.
ALLOWED_HOSTS: frozenset[str] = frozenset(
    {
        "huggingface.co",
        "cdn-lfs.hf.co",
        "cdn-lfs-us-1.hf.co",
        "cdn-lfs-eu-1.hf.co",
        "cdn-lfs.huggingface.co",
        "cdn-lfs-us-1.huggingface.co",
        "cdn-lfs-eu-1.huggingface.co",
        "cas-bridge.xethub.hf.co",
        "us.aws.cdn.hf.co",
    }
)

#: HTTP statuses worth another attempt; every other error status ends the download.
TRANSIENT_STATUS = frozenset({408, 425, 429, 500, 502, 503, 504})


class ModelConfigError(ValueError):
    """``models.yaml`` is missing, unparseable, or has an invalid entry."""


class DownloadError(Exception):
    """A download failed, and another attempt now would not help.

    ``code`` names the reason for the setup wizard, which says it in the page language
    (``setup.job.errors.<code>``), and ``params`` the values it names; the message stays the
    English text, the fallback. Without a code, ``code`` is None.
    """

    def __init__(
        self,
        message: str,
        *,
        status: int | None = None,
        code: str | None = None,
        params: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.params: dict[str, Any] = dict(params or {})


class TransientError(DownloadError):
    """A download failed in a way another attempt may fix: a timeout, a reset, 429, or 5xx."""


class StartOver(TransientError):
    """The partial file cannot be continued; the next attempt starts at byte 0 without waiting."""


class TooLarge(DownloadError):
    """A file grew past its expected size; its partial download is deleted."""


class HostRefused(DownloadError):
    """A request or one of its redirects pointed outside the allow-list."""


@dataclass(frozen=True)
class ModelEntry:
    """One model from ``models.yaml``."""

    name: str
    kind: str
    repo_id: str
    license: str
    filename: str = ""
    revision: str | None = None
    target_path: Path | None = None
    sha256: str | None = None
    size: int | None = None
    license_warning: str | None = None
    license_note: str | None = None
    profiles: tuple[str, ...] = ()
    allow_patterns: tuple[str, ...] = ()
    cache_ref: str | None = None
    #: hf only: (repository path, SHA256) for every pinned file of the snapshot.
    files: tuple[tuple[str, str], ...] = ()

    @property
    def restricted(self) -> bool:
        """True when the license needs explicit acceptance before download."""
        return bool(self.license_warning)

    @property
    def model_card(self) -> str:
        if self.kind == "ollama":
            return f"https://ollama.com/library/{self.repo_id}"
        return f"https://{HF_HOST}/{self.repo_id}"

    @property
    def file_pins(self) -> dict[str, str]:
        """hf only: repository path to pinned SHA256 (empty when the snapshot is unpinned)."""
        return dict(self.files)

    def wanted_by(self, profile_id: str) -> bool:
        """Untagged entries belong on every machine; tagged ones where listed."""
        return not profile_id or not self.profiles or profile_id in self.profiles


def _optional_str(value: Any) -> str | None:
    text = "" if value is None else str(value).strip()
    return text or None


#: Device names Windows reserves in every folder, with or without an extension.
WINDOWS_RESERVED = frozenset(
    {"con", "prn", "aux", "nul"}
    | {f"com{digit}" for digit in "123456789"}
    | {f"lpt{digit}" for digit in "123456789"}
)
#: Bidirectional controls that make a name display differently from what it is.
BIDI_CONTROLS = frozenset("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")
CACHE_REF_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def safe_repo_path(path: str) -> str:
    """Return ``path`` when it is a plain relative repository path; raise ValueError otherwise.

    Repository paths become file names in the Hugging Face cache on every OS, so this refuses,
    wherever the path comes from (the inventory, the repository listing, or a model pack):
    ``..`` and empty segments, absolute paths, backslashes, colons (drive letters, NTFS
    streams), control characters (C0, DEL, C1), bidirectional controls, Windows device names
    (``con``, ``nul.txt``, ``com1`` ...), segments that end in a dot or a space (Windows drops
    those), and names not in Unicode NFC (macOS would store them under another name).
    """
    if not path or len(path) > 512 or "\\" in path or ":" in path:
        raise ValueError(f"not a plain repository path: {path!r}")
    if any(ord(char) < 32 or 0x7F <= ord(char) <= 0x9F for char in path):
        raise ValueError(f"control character in repository path: {path!r}")
    if set(path) & BIDI_CONTROLS:
        raise ValueError(f"bidirectional control in repository path: {path!r}")
    if unicodedata.normalize("NFC", path) != path:
        raise ValueError(f"repository path not in Unicode NFC: {path!r}")
    for part in path.split("/"):
        if part in ("", ".", "..") or part.endswith((".", " ")):
            raise ValueError(f"not a plain repository path: {path!r}")
        if part.split(".", 1)[0].rstrip(" ").lower() in WINDOWS_RESERVED:
            raise ValueError(f"Windows device name in repository path: {path!r}")
    return path


def is_plain_pattern(pattern: str) -> bool:
    """A pattern that names one file (no glob characters, not a folder)."""
    return not set(pattern) & GLOB_CHARS and not pattern.endswith("/")


def allowed_by(path: str, patterns: Sequence[str]) -> bool:
    """Whether ``allow_patterns`` select ``path`` (no patterns: every file), as huggingface_hub."""
    if not patterns:
        return True
    return any(
        fnmatch.fnmatchcase(path, pattern + "*" if pattern.endswith("/") else pattern)
        for pattern in patterns
    )


def _parse_files(name: str, raw: Any, patterns: Sequence[str]) -> tuple[tuple[str, str], ...]:
    """``files:`` is a list of ``{path, sha256}`` items.

    Each hash sits under a ``sha256:`` key, as in the GGUF entries, never on the same line as a
    file name: secret scanners read ``tokenizer.json: <hex>`` as a leaked token.
    """
    if not isinstance(raw, list):
        raise ModelConfigError(f"{name}: `files` must be a list of {{path, sha256}} items")
    pins: dict[str, str] = {}
    for item in raw:
        if not isinstance(item, dict) or set(item) != {"path", "sha256"}:
            raise ModelConfigError(
                f"{name}: files: every item needs exactly `path` and `sha256`, not {item!r}"
            )
        try:
            path = safe_repo_path(str(item["path"] or "").strip())
        except ValueError as exc:
            raise ModelConfigError(f"{name}: files: {exc}") from exc
        digest = str(item["sha256"] or "").strip().lower()
        if not SHA256_RE.match(digest):
            raise ModelConfigError(f"{name}: files: {path}: sha256 must be 64 hex characters")
        if not allowed_by(path, patterns):
            raise ModelConfigError(f"{name}: files: {path} is not selected by allow_patterns")
        if path in pins:
            raise ModelConfigError(f"{name}: files: {path} is listed twice")
        pins[path] = digest
    missing = [item for item in patterns if is_plain_pattern(item) and item not in pins]
    if missing:
        raise ModelConfigError(f"{name}: files: no hash for {', '.join(missing)}")
    return tuple(sorted(pins.items()))


def parse_entry(raw: Any, root: Path = REPO_ROOT, models_dir: Path | None = None) -> ModelEntry:
    """Validate one ``models:`` item.

    ``models_dir`` is the relocated models directory (None: the checkout's ``models/``).
    """
    if not isinstance(raw, dict):
        raise ModelConfigError(f"model entry must be a mapping, got {raw!r}")
    name = _optional_str(raw.get("name"))
    if not name:
        raise ModelConfigError(f"model entry without a name: {raw!r}")
    kind = str(raw.get("kind", "gguf")).strip()
    if kind not in KINDS:
        raise ModelConfigError(f"{name}: kind must be one of {', '.join(KINDS)}, not {kind!r}")
    license_id = _optional_str(raw.get("license"))
    if not license_id:
        raise ModelConfigError(f"{name}: `license` is required (SPDX id or 'other')")
    repo_id = _optional_str(raw.get("repo_id"))
    if not repo_id:
        raise ModelConfigError(f"{name}: `repo_id` is required")
    if kind != "ollama" and (not REPO_ID_RE.match(repo_id) or ".." in repo_id):
        raise ModelConfigError(f"{name}: repo_id must look like `namespace/name`, not {repo_id!r}")

    sha256 = _optional_str(raw.get("sha256"))
    if sha256 is not None:
        sha256 = sha256.lower()
        if not SHA256_RE.match(sha256):
            raise ModelConfigError(f"{name}: sha256 must be 64 hex characters or null")

    patterns = raw.get("allow_patterns") or []
    if not isinstance(patterns, list) or not all(
        isinstance(item, str) and item.strip() for item in patterns
    ):
        raise ModelConfigError(f"{name}: allow_patterns must be a list of non-empty strings")
    patterns = [item.strip() for item in patterns]
    for item in patterns:
        if is_plain_pattern(item):
            try:
                safe_repo_path(item)
            except ValueError as exc:
                raise ModelConfigError(f"{name}: allow_patterns: {exc}") from exc
    cache_ref = _optional_str(raw.get("cache_ref"))
    if cache_ref and (not CACHE_REF_RE.match(cache_ref) or ".." in cache_ref):
        raise ModelConfigError(f"{name}: cache_ref must be a plain branch name, not {cache_ref!r}")
    if (patterns or cache_ref) and kind != "hf":
        raise ModelConfigError(f"{name}: allow_patterns and cache_ref apply to hf entries only")
    revision = _optional_str(raw.get("revision"))
    if cache_ref and not revision:
        raise ModelConfigError(f"{name}: cache_ref needs a pinned `revision`")
    if kind == "hf" and (revision is None or not COMMIT_RE.match(revision)):
        raise ModelConfigError(f"{name}: hf entries pin `revision` to a 40-character commit hash")
    files: tuple[tuple[str, str], ...] = ()
    if raw.get("files"):
        if kind != "hf":
            raise ModelConfigError(f"{name}: `files` applies to hf entries only")
        files = _parse_files(name, raw["files"], patterns)

    target: Path | None = None
    filename = _optional_str(raw.get("filename")) or ""
    if kind == "gguf":
        target_raw = _optional_str(raw.get("target_path"))
        if not filename or not target_raw:
            raise ModelConfigError(f"{name}: gguf entries need `filename` and `target_path`")
        try:
            safe_repo_path(filename)
        except ValueError as exc:
            raise ModelConfigError(f"{name}: filename: {exc}") from exc
        target = Path(target_raw).expanduser()
        if not target.is_absolute():
            if models_dir is None:
                target = (root / target).resolve()
            else:
                from polder_sdk.paths import model_path

                target = model_path(str(target), root=root, models=models_dir).resolve()

    return ModelEntry(
        name=name,
        kind=kind,
        repo_id=repo_id,
        license=license_id,
        filename=filename,
        revision=revision,
        target_path=target,
        sha256=sha256,
        size=int(raw["size"]) if raw.get("size") is not None else None,
        license_warning=_optional_str(raw.get("license_warning")),
        license_note=_optional_str(raw.get("license_note")),
        profiles=tuple(str(p) for p in (raw.get("profiles") or [])),
        allow_patterns=tuple(patterns),
        cache_ref=cache_ref,
        files=files,
    )


def load_entries(
    config_path: Path, root: Path = REPO_ROOT, models_dir: Path | None = None
) -> list[ModelEntry]:
    """Parse ``models.yaml``; PyYAML is imported here so ``--help`` works without it."""
    try:
        import yaml
    except ImportError as exc:
        raise ModelConfigError(
            "PyYAML is missing. Run `uv sync --all-packages`, then "
            "`uv run python tools/download-models.py ...`."
        ) from exc
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise ModelConfigError(f"cannot read {config_path}: {exc}") from exc
    if not isinstance(raw, dict) or not isinstance(raw.get("models"), list):
        raise ModelConfigError(f"{config_path}: expected a top-level `models:` list")
    entries = [parse_entry(item, root, models_dir) for item in raw["models"]]
    seen: set[str] = set()
    for entry in entries:
        if entry.name in seen:
            raise ModelConfigError(f"{config_path}: duplicate model name {entry.name!r}")
        seen.add(entry.name)
    return entries


# ---------------------------------------------------------------------------
# Licenses
# ---------------------------------------------------------------------------


def license_lines(entry: ModelEntry) -> list[str]:
    """Human-readable license summary for one entry."""
    lines = [f"{entry.name}: license {entry.license} ({entry.model_card})"]
    if entry.license_warning:
        lines.append(f"  RESTRICTED: {entry.license_warning}")
    if entry.license_note:
        lines.append(f"  note: {entry.license_note}")
    return lines


def license_accepted(entry: ModelEntry, accepted: Iterable[str]) -> bool:
    """Whether a restricted entry was accepted by license id or model name.

    Unrestricted entries are always accepted. ``other`` is not specific enough
    to accept anything; the model must then be named.
    """
    if not entry.restricted:
        return True
    tokens = {token.strip().lower() for token in accepted if token.strip()}
    if entry.name.lower() in tokens:
        return True
    license_id = entry.license.lower()
    return license_id != "other" and license_id in tokens


def refused_by_license(entries: Sequence[ModelEntry], accepted: Iterable[str]) -> list[ModelEntry]:
    """Entries whose restricted license has not been accepted."""
    tokens = list(accepted)
    return [entry for entry in entries if not license_accepted(entry, tokens)]


def license_refusal_message(entry: ModelEntry) -> str:
    token = entry.name if entry.license.lower() == "other" else entry.license
    return (
        f"{entry.name} is under a restricted license ({entry.license}): "
        f"{entry.license_warning} Read the terms at {entry.model_card}; if your use is "
        f"allowed, re-run with --accept-license {token}."
    )


# ---------------------------------------------------------------------------
# Selection and hashing
# ---------------------------------------------------------------------------


def select_entries(
    entries: Sequence[ModelEntry], profile_id: str, only: Sequence[str] = ()
) -> list[ModelEntry]:
    """Filter by ``--only`` (exact names) or by profile."""
    if only:
        known = {entry.name for entry in entries}
        unknown = sorted(set(only) - known)
        if unknown:
            raise ModelConfigError(f"unknown model name(s): {', '.join(unknown)}")
        return [entry for entry in entries if entry.name in only]
    return [entry for entry in entries if entry.wanted_by(profile_id)]


def sha256_of(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def checksum_ok(path: Path, expected: str | None) -> tuple[bool, str]:
    """Return (matches, actual). An unpinned entry never matches."""
    actual = sha256_of(path)
    return expected is not None and actual == expected.lower(), actual


# ---------------------------------------------------------------------------
# Progress
# ---------------------------------------------------------------------------

PROGRESS_MODES = ("human", "json")


class Progress:
    """Reports download events: a progress line for people, or JSON lines for the setup wizard.

    In JSON mode every event is one object on ``stream`` with the keys ``model``, ``file``,
    ``phase``, ``bytes``, ``total``, ``rate`` (bytes per second) and ``eta`` (seconds), plus
    ``message``, ``sha256`` or ``pinned`` where they apply; unknown numbers are null. A
    ``failed`` event also carries ``code`` and ``params`` when the cause has a code the setup
    wizard says in the page language, and :meth:`error` writes the ``{"error", "code",
    "params"}`` line of a failure without a file. The phases are listed in
    docs/operations/model-downloads.md.
    """

    def __init__(
        self,
        mode: str = "human",
        stream: TextIO | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.mode = mode
        self.stream = stream
        self.clock = clock
        self._last_emit = 0.0
        self._last_percent = -100

    @property
    def json(self) -> bool:
        return self.mode == "json"

    def event(
        self,
        phase: str,
        *,
        model: str,
        file: str,
        bytes_done: int = 0,
        total: int | None = None,
        rate: float | None = None,
        eta: float | None = None,
        **extra: Any,
    ) -> None:
        """Report one event; in human mode only retries and restarts print (to stderr)."""
        if self.json:
            record: dict[str, Any] = {
                "model": model,
                "file": file,
                "phase": phase,
                "bytes": bytes_done,
                "total": total,
                "rate": None if rate is None else round(rate),
                "eta": None if eta is None else round(eta),
            }
            record.update({key: value for key, value in extra.items() if value is not None})
            stream = self.stream or sys.stdout
            stream.write(json.dumps(record) + "\n")
            stream.flush()
        elif phase in ("retry", "restart"):
            print(f"[download] {model}: {file}: {extra.get('message', phase)}", file=sys.stderr)

    def error(self, message: str, code: str, **params: Any) -> None:
        """In JSON mode, the step's own ``{"error", "code", "params"}`` line (the cause of a
        failure that has no ``failed`` event); human mode already printed the message."""
        if self.json:
            stream = self.stream or sys.stdout
            stream.write(json.dumps({"error": message, "code": code, "params": params}) + "\n")
            stream.flush()

    def begin_transfer(self) -> None:
        self._last_emit = 0.0
        self._last_percent = -100

    def transfer(
        self, *, model: str, file: str, done: int, total: int | None, started: float, offset: int
    ) -> None:
        """A transfer moved on: every 5 % for people, at most twice a second as JSON."""
        now = self.clock()
        rate = (done - offset) / max(now - started, 1e-6)
        eta = (total - done) / rate if total is not None and rate > 0 else None
        finished = total is not None and done >= total
        if self.json:
            if finished or now - self._last_emit >= 0.5:
                self._last_emit = now
                self.event(
                    "download",
                    model=model,
                    file=file,
                    bytes_done=done,
                    total=total,
                    rate=rate,
                    eta=eta,
                )
            return
        if not total:
            return
        percent = done * 100 // total
        if percent >= self._last_percent + 5 or finished:
            self._last_percent = percent
            end = "\n" if finished else ""
            line = f"\r  {percent:3d}%  {done / 1e9:6.2f} GB  {rate / 1e6:7.1f} MB/s"
            print(line, end=end, flush=True)


# ---------------------------------------------------------------------------
# Network: the allow-list, redirects, retries, and resumable transfers
# ---------------------------------------------------------------------------


def _refused(message: str, host: str) -> HostRefused:
    """A refused address, with the code the setup wizard says in the page language.

    ``host`` is a host name only, never a whole URL: a redirect target may carry a signed query
    string or credentials, and the code's values reach the wizard and its logs.
    """
    return HostRefused(message, code="download_host_refused", params={"host": host})


def _malformed(message: str) -> HostRefused:
    """An address that cannot be read, or has no host name. It names nothing of the URL: what
    cannot be read cannot be told apart from a secret."""
    return HostRefused(message, code="download_url_malformed")


@dataclass(frozen=True)
class NetworkPolicy:
    """Where a download may go: one endpoint, exact host names, HTTPS on its default port.

    The defaults are the production policy. Tests build a policy for a local server; nothing
    else should.
    """

    endpoint: str = HF_ENDPOINT
    hosts: frozenset[str] = ALLOWED_HOSTS
    schemes: frozenset[str] = frozenset({"https"})
    #: The one host that receives ``HF_TOKEN``; never a CDN host.
    token_host: str = HF_HOST
    #: Tests only: a local server listens on a port of its own.
    any_port: bool = False

    def check(self, url: str) -> None:
        """Raise :class:`HostRefused` unless ``url`` may be requested."""
        try:
            parsed = urllib.parse.urlsplit(url)
            host = (parsed.hostname or "").lower()
        except ValueError as exc:  # a malformed URL, such as an unclosed IPv6 bracket
            raise _malformed(f"refusing a malformed URL: {exc}") from None
        if not host:
            raise _malformed("refusing a URL without a host name")
        if parsed.scheme not in self.schemes:
            raise _refused(f"refusing {parsed.scheme or 'a schemeless'} URL to {host!r}", host)
        if host not in self.hosts:
            raise _refused(
                f"refusing to contact {host!r}: not on the download allow-list "
                "(ALLOWED_HOSTS in tools/download-models.py)",
                host,
            )
        if parsed.username or parsed.password:
            raise _refused(f"refusing a URL with credentials for {host}", host)
        try:
            port = parsed.port
        except ValueError:
            raise _refused(f"refusing {host}: invalid port", host) from None
        if port is not None and port != 443 and not self.any_port:
            raise _refused(f"refusing {host}:{port}: only the HTTPS port is allowed", host)

    def sends_token(self, url: str) -> bool:
        """Whether ``HF_TOKEN`` may go to ``url``: an allowed URL on the token host only."""
        try:
            self.check(url)
        except HostRefused:
            return False
        return (urllib.parse.urlsplit(url).hostname or "").lower() == self.token_host


def _add_token(request: urllib.request.Request, policy: NetworkPolicy) -> None:
    token = os.environ.get("HF_TOKEN", "").strip()
    if token and policy.sends_token(request.full_url):
        # Unredirected: a redirect to a CDN host never carries it.
        request.add_unredirected_header("Authorization", f"Bearer {token}")


class _AllowListRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to an allowed host; resend the token only to the token host."""

    max_redirections = 10

    def __init__(self, policy: NetworkPolicy) -> None:
        super().__init__()
        self.policy = policy

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> urllib.request.Request | None:
        try:
            self.policy.check(newurl)
        except HostRefused as exc:
            fp.close()
            raise HostRefused(
                f"redirect refused: {exc}", code=exc.code, params=exc.params
            ) from None
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            _add_token(new, self.policy)
        return new


@dataclass
class Downloader:
    """How downloads run: the network policy, progress reporting, and the retry schedule.

    ``observed`` collects the SHA256 of every file of an unpinned ``hf`` entry, by entry name
    and repository path, for the warning and for ``--write-hashes``.
    """

    policy: NetworkPolicy = field(default_factory=NetworkPolicy)
    progress: Progress = field(default_factory=Progress)
    retries: int = DEFAULT_RETRIES
    backoff: float = 2.0
    max_backoff: float = 60.0
    timeout: float = 60.0
    sleep: Callable[[float], None] = time.sleep
    #: None: the system's proxy settings, as urllib reads them (the ``https_proxy`` family of
    #: environment variables, else the macOS or Windows system settings); {}: no proxy at all
    #: (``--no-proxy``, and the tests).
    proxies: dict[str, str] | None = None
    observed: dict[str, dict[str, str]] = field(default_factory=dict)
    _opener: urllib.request.OpenerDirector | None = field(default=None, init=False, repr=False)

    def open(self, url: str, headers: Mapping[str, str]) -> Any:
        """Send one GET through the allow-list; errors are mapped to :class:`DownloadError`."""
        self.policy.check(url)
        if self._opener is None:
            self._opener = urllib.request.build_opener(
                urllib.request.ProxyHandler(self.proxies), _AllowListRedirects(self.policy)
            )
        try:
            request = urllib.request.Request(
                url,
                headers={
                    "User-Agent": "polder-download-models",
                    # The hash is over the bytes as stored; never let a server compress them.
                    "Accept-Encoding": "identity",
                    **headers,
                },
            )
            _add_token(request, self.policy)
            return self._opener.open(request, timeout=self.timeout)
        except HostRefused:
            raise
        except urllib.error.HTTPError as exc:
            exc.close()
            raise _http_error(exc.code, url) from None
        except http.client.InvalidURL as exc:
            raise _request_error(url, exc) from None
        except (OSError, http.client.HTTPException) as exc:
            raise _network_error(exc) from None
        except ValueError as exc:  # a malformed URL or header, from urllib or http.client
            raise _request_error(url, exc) from None


def _host(url: str) -> str:
    try:
        return urllib.parse.urlsplit(url).hostname or url
    except ValueError:
        return repr(url)


def _request_error(url: str, exc: BaseException) -> DownloadError:
    return DownloadError(
        f"cannot request {_host(url)}: {exc}",
        code="download_request_failed",
        params={"host": _host(url), "reason": str(exc)},
    )


def _http_error(code: int, url: str) -> DownloadError:
    hint = ""
    if code in (401, 403):
        hint = " (a gated repository needs HF_TOKEN, and its terms accepted on the model page)"
    message = f"HTTP {code} from {_host(url)}{hint}"
    error = TransientError if code in TRANSIENT_STATUS else DownloadError
    return error(
        message,
        status=code,
        code="download_gated" if hint else "download_http_error",
        params={"host": _host(url), "status": code},
    )


def _network_error(exc: BaseException) -> DownloadError:
    reason = exc.reason if isinstance(exc, urllib.error.URLError) else exc
    if isinstance(reason, ssl.SSLCertVerificationError):
        return DownloadError(
            f"the TLS certificate check failed: {reason}",
            code="download_tls_failed",
            params={"reason": str(reason)},
        )
    shown = str(reason or type(reason).__name__)
    return TransientError(
        f"network error: {shown}", code="download_network_error", params={"reason": shown}
    )


def with_retries[T](dl: Downloader, model: str, file: str, attempt: Callable[[], T]) -> T:
    """Run ``attempt`` until it succeeds, retrying :class:`TransientError` with backoff.

    A :class:`StartOver` is retried once at once (the partial file is gone, so the next attempt
    starts at byte 0); after that it counts like any transient error.
    """
    failures = 0
    restarted = False
    while True:
        try:
            return attempt()
        except TransientError as exc:
            if isinstance(exc, StartOver) and not restarted:
                restarted = True
                dl.progress.event("restart", model=model, file=file, message=str(exc))
                continue
            failures += 1
            if failures >= dl.retries:
                raise DownloadError(
                    f"gave up after {failures} failed attempt(s); the last error was: {exc}",
                    code=exc.code,
                    # The reason of the last attempt; a text for a transient code names the
                    # attempts it took.
                    params={**exc.params, "attempts": failures} if exc.code else None,
                ) from exc
            delay = min(dl.backoff * 2 ** (failures - 1), dl.max_backoff)
            dl.progress.event(
                "retry",
                model=model,
                file=file,
                message=f"attempt {failures} of {dl.retries} failed ({exc}); "
                f"trying again in {delay:g} s",
            )
            dl.sleep(delay)


@dataclass(frozen=True)
class _PartState:
    """What a run recorded beside a ``.part`` file it created, so a later run may continue it."""

    url: str
    sha256: str | None
    etag: str | None
    last_modified: str | None
    total: int
    dev: int
    ino: int


@dataclass(frozen=True)
class _Resume:
    handle: BinaryIO
    offset: int
    state: _PartState


@dataclass(frozen=True)
class FetchResult:
    """A completed transfer into a ``.part`` file."""

    resumed: bool
    size: int


def state_path(part: Path) -> Path:
    """The record beside ``part`` that makes it resumable."""
    return part.with_name(part.name + ".json")


def discard_part(part: Path) -> None:
    """Remove a partial download and its record (a link is removed, never followed)."""
    part.unlink(missing_ok=True)
    state_path(part).unlink(missing_ok=True)


def open_part_file(dest: Path) -> BinaryIO:
    """Create ``dest`` afresh for writing, never through a link planted in its place.

    A leftover ``.part`` (or a symbolic link with that name) is removed first; the new file is
    created exclusively and, where the OS supports it, without following links.
    """
    dest.unlink(missing_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(dest, flags, 0o644), "wb")


def _write_state(part: Path, state: _PartState) -> None:
    with open_part_file(state_path(part)) as out:
        out.write(json.dumps(asdict(state)).encode("utf-8"))


#: Windows needs its own identity check (see _open_existing); tests switch it on elsewhere.
IS_WINDOWS = sys.platform == "win32"


def _plain_file(info: os.stat_result) -> bool:
    """A regular file that is not a Windows reparse point (link, junction, mount point)."""
    attributes = getattr(info, "st_file_attributes", None) or 0
    return stat.S_ISREG(info.st_mode) and not attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT


def _open_existing(path: Path, flags: int) -> tuple[int, os.stat_result] | None:
    """Open an existing regular file without following a link or blocking, or return None.

    ``lstat`` first: a link, a FIFO (whose open would block), a device, or a Windows reparse
    point is refused before it is opened. The open adds ``O_NOFOLLOW`` and ``O_NONBLOCK`` where
    the OS has them. Then the open file must be the same regular file (device and file id) that
    ``lstat`` saw, so a swap between the two calls is caught:

    * On POSIX, ``fstat`` on the open descriptor is compared.
    * On Windows, ``fstat`` and ``lstat`` may fill the volume and file id from different system
      calls (and a handle may report no id at all), so they cannot be compared with each other.
      ``lstat`` is called again instead, while the file is open: Python opens files there
      without ``FILE_SHARE_DELETE``, so the name cannot be renamed, deleted, or replaced by a
      link while the handle is held, and the second ``lstat`` describes the file that is open.

    A file system that reports no file id (``st_ino`` 0, as some network shares on Windows)
    cannot be told apart this way and is refused, so a download there starts over instead of
    resuming. Returns the descriptor and the ``stat`` result the check used.
    """
    try:
        before = os.lstat(path)
    except OSError:
        return None
    if not _plain_file(before) or before.st_ino == 0:
        return None
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    flags |= getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        after = open_file_identity(path, fd)
    except OSError:
        after = None
    if (
        after is None
        or not _plain_file(after)
        or (after.st_dev, after.st_ino) != (before.st_dev, before.st_ino)
    ):
        os.close(fd)
        return None
    return fd, after


def open_file_identity(path: Path, fd: int) -> os.stat_result:
    """The ``stat`` of the file open as ``fd`` at ``path``, from the source this OS keeps stable.

    POSIX: ``fstat(fd)``. Windows: ``lstat(path)`` while ``fd`` is open (see
    :func:`_open_existing`), the same call that recorded and checks the identity.
    """
    if IS_WINDOWS:
        return os.lstat(path)
    return os.fstat(fd)


def _read_state(path: Path) -> _PartState | None:
    opened = _open_existing(path, os.O_RDONLY)
    if opened is None:
        return None
    fd, info = opened
    try:
        with os.fdopen(fd, "rb") as handle:
            raw = handle.read(64 * 1024 + 1)
        if info.st_size > 64 * 1024 or len(raw) > 64 * 1024:
            return None
        data = json.loads(raw.decode("utf-8"))
        return _PartState(
            url=str(data["url"]),
            sha256=data["sha256"],
            etag=data["etag"],
            last_modified=data["last_modified"],
            total=int(data["total"]),
            dev=int(data["dev"]),
            ino=int(data["ino"]),
        )
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return None


def _owned_by_me(info: os.stat_result) -> bool:
    if sys.platform == "win32":
        return True  # The owner-only data directory guards the folder on Windows.
    return info.st_uid == os.getuid()


def _open_for_resume(part: Path, url: str, pin: str | None) -> _Resume | None:
    """Reopen a partial download this script started for the same URL and pin, or None.

    Resuming appends to an existing file, so it has to be the very file an earlier run created:
    a regular file (never a link, FIFO, or reparse point; see :func:`_open_existing`), with one
    name, owned by this user, whose device and file id match the record written beside it when
    it was created, for the same URL and pin, with a validator to send in ``If-Range``.
    Anything else is deleted, and the download starts at byte 0.
    """
    state = _read_state(state_path(part))
    if state is None or state.url != url or state.sha256 != pin:
        discard_part(part)
        return None
    if not (state.etag or state.last_modified) or state.total <= 0:
        discard_part(part)
        return None
    opened = _open_existing(part, os.O_WRONLY)
    if opened is None:
        discard_part(part)
        return None
    fd, info = opened
    same_file = (info.st_dev, info.st_ino) == (state.dev, state.ino)
    if not (
        stat.S_ISREG(info.st_mode)
        and info.st_nlink == 1
        and _owned_by_me(info)
        and same_file
        and 0 < info.st_size <= state.total
    ):
        os.close(fd)
        discard_part(part)
        return None
    if getattr(os, "O_NONBLOCK", 0):
        # POSIX only: on Windows set_blocking works on pipes alone and fails on a file.
        os.set_blocking(fd, True)
    os.lseek(fd, info.st_size, os.SEEK_SET)
    return _Resume(os.fdopen(fd, "wb"), info.st_size, state)


def _validators(headers: http.client.HTTPMessage) -> tuple[str | None, str | None]:
    """A strong ETag (weak ones cannot be used in If-Range) and Last-Modified, when sent."""
    etag = headers.get("ETag")
    if etag and etag.startswith("W/"):
        etag = None
    return etag or None, headers.get("Last-Modified") or None


def _continues(headers: http.client.HTTPMessage, resume: _Resume) -> bool:
    """Whether a 206 sends exactly the missing bytes of the same object."""
    match = CONTENT_RANGE_RE.match(headers.get("Content-Range", "").strip())
    if not match:
        return False
    start, end, total = (int(group) for group in match.groups())
    if (start, end, total) != (resume.offset, resume.state.total - 1, resume.state.total):
        return False
    etag, last_modified = _validators(headers)
    if resume.state.etag:
        return etag == resume.state.etag
    return last_modified == resume.state.last_modified


def _fetch_once(
    dl: Downloader,
    url: str,
    part: Path,
    *,
    pin: str | None,
    model: str,
    file: str,
    limit: int = MAX_FILE_BYTES,
) -> FetchResult:
    """One attempt: continue ``part`` with a range request when it safely can, else start over."""
    resume = _open_for_resume(part, url, pin)
    with contextlib.ExitStack() as stack:
        headers: dict[str, str] = {}
        if resume is not None:
            stack.enter_context(resume.handle)
            if resume.offset == resume.state.total:
                return FetchResult(resumed=True, size=resume.offset)  # the hash decides
            headers["Range"] = f"bytes={resume.offset}-"
            headers["If-Range"] = resume.state.etag or resume.state.last_modified or ""
        try:
            response = stack.enter_context(dl.open(url, headers))
        except DownloadError as exc:
            if exc.status == 416 and resume is not None:
                resume.handle.close()
                discard_part(part)
                raise StartOver(
                    "the server cannot continue the partial download",
                    code="download_cannot_resume",
                ) from None
            raise
        status = response.status
        etag, last_modified = _validators(response.headers)
        out: BinaryIO
        total: int | None
        if resume is not None and status == 206 and _continues(response.headers, resume):
            out, offset, total, resumed = resume.handle, resume.offset, resume.state.total, True
            dl.progress.event("resume", model=model, file=file, bytes_done=offset, total=total)
        elif status == 200:
            if resume is not None:
                resume.handle.close()
                state_path(part).unlink(missing_ok=True)
            out = stack.enter_context(open_part_file(part))
            length = response.headers.get("Content-Length", "")
            total = int(length) if length.isdigit() else None
            offset, resumed = 0, False
            if total and (etag or last_modified):
                info = open_file_identity(part, out.fileno())
                _write_state(
                    part,
                    _PartState(url, pin, etag, last_modified, total, info.st_dev, info.st_ino),
                )
        else:
            if resume is not None:
                resume.handle.close()
                discard_part(part)
            if status == 206 and resume is not None:
                raise StartOver(
                    "the server's partial response does not continue the file",
                    code="download_cannot_resume",
                )
            raise DownloadError(
                f"unexpected HTTP {status} from {_host(url)}",
                status=status,
                code="download_http_error",
                params={"host": _host(url), "status": status},
            )
        if total is not None and total > limit:
            raise TooLarge(
                f"the server announces {total} bytes, more than the {limit} expected",
                code="download_too_large",
                params={"limit": limit},
            )
        done = _stream(
            dl, response, out, offset=offset, total=total, limit=limit, model=model, file=file
        )
    if total is not None and done < total:
        raise TransientError(
            f"the connection closed after {done} of {total} bytes",
            code="download_connection_lost",
            params={"done": done},
        )
    return FetchResult(resumed=resumed, size=done)


def _stream(
    dl: Downloader,
    response: Any,
    out: BinaryIO,
    *,
    offset: int,
    total: int | None,
    limit: int,
    model: str,
    file: str,
) -> int:
    done = offset
    started = dl.progress.clock()
    dl.progress.begin_transfer()
    while True:
        try:
            chunk = response.read(CHUNK)
        except (OSError, http.client.HTTPException) as exc:
            out.flush()
            raise TransientError(
                f"the connection broke after {done} bytes ({exc!r})",
                code="download_connection_lost",
                params={"done": done},
            ) from None
        if not chunk:
            return done
        out.write(chunk)
        done += len(chunk)
        if total is not None and done > total:
            raise DownloadError(
                f"the server sent more than the {total} bytes it announced",
                code="download_more_than_announced",
                params={"total": total},
            )
        if done > limit:
            raise TooLarge(
                f"the file is larger than the {limit} bytes expected",
                code="download_too_large",
                params={"limit": limit},
            )
        dl.progress.transfer(
            model=model, file=file, done=done, total=total, started=started, offset=offset
        )


def _fail(
    dl: Downloader,
    model: str,
    file: str,
    message: str,
    code: str | None = None,
    params: Mapping[str, Any] | None = None,
) -> None:
    """Report a failed file; ``code`` and ``params`` let the setup wizard say it in the page
    language (a ``failed`` event of a job step carries them next to the English ``message``)."""
    print(f"[download] {model}: {file}: {message}", file=sys.stderr)
    dl.progress.event(
        "failed",
        model=model,
        file=file,
        message=message,
        code=code,
        params=dict(params) if code and params else None,
    )


def fetch_verified(
    dl: Downloader,
    *,
    model: str,
    file: str,
    url: str,
    part: Path,
    pin: str | None,
    limit: int = MAX_FILE_BYTES,
) -> str | None:
    """Download ``url`` into ``part`` (resuming when it safely can) and check its SHA256.

    Returns the SHA256 of the whole file, with ``part`` complete and left for the caller to move
    into place, or None after a failure that was reported. A pinned mismatch deletes the
    partial file; a mismatch after a resume starts over once from byte 0, in case the bytes kept
    from the earlier run were damaged. Any other failure keeps the ``.part`` so the next run can
    continue it. ``limit`` caps the size, with or without a Content-Length.
    """
    part.parent.mkdir(parents=True, exist_ok=True)
    for second_try in (False, True):
        dl.progress.event("start", model=model, file=file)
        try:
            result = with_retries(
                dl,
                model,
                file,
                lambda: _fetch_once(dl, url, part, pin=pin, model=model, file=file, limit=limit),
            )
        except DownloadError as exc:
            if isinstance(exc, TooLarge):
                discard_part(part)
            kept = " The partial download is kept; run the same command again to resume it."
            _fail(
                dl,
                model,
                file,
                f"{exc}.{kept if os.path.lexists(part) else ''}",
                exc.code,
                exc.params,
            )
            return None
        except OSError as exc:
            _fail(
                dl,
                model,
                file,
                f"cannot write {part}: {exc}",
                "download_cannot_write",
                {"path": str(part), "reason": exc.strerror or str(exc)},
            )
            return None
        dl.progress.event(
            "verify", model=model, file=file, bytes_done=result.size, total=result.size
        )
        actual = sha256_of(part)
        if pin is None or actual == pin:
            state_path(part).unlink(missing_ok=True)
            return actual
        discard_part(part)
        if result.resumed and not second_try:
            dl.progress.event(
                "restart",
                model=model,
                file=file,
                message="the resumed file does not match its pin; downloading it from the start",
            )
            continue
        _fail(
            dl,
            model,
            file,
            f"SHA256 MISMATCH (expected {pin}, got {actual}). The download was deleted.",
            "download_sha_mismatch",
            {"expected": pin, "actual": actual},
        )
        return None
    return None


# ---------------------------------------------------------------------------
# GGUF files
# ---------------------------------------------------------------------------


def gguf_url(entry: ModelEntry, endpoint: str = HF_ENDPOINT) -> str:
    revision = urllib.parse.quote(entry.revision or "main", safe="")
    filename = urllib.parse.quote(entry.filename)
    return f"{endpoint}/{entry.repo_id}/resolve/{revision}/{filename}"


def prepare_models_dir(models_dir: Path) -> list[str]:
    """Create a relocated models folder owner-only and mark it; return what looks unsafe.

    With ``POLDER_DATA_DIR`` set the data directory and its folders are created first. The
    ``.polder-models`` marker tells tools/cleanup-models.py that this folder holds Polder's
    downloads, so ``-y`` may delete unreferenced GGUF files in it.
    """
    from polder_sdk.paths import (
        MODELS_MARKER_NAME,
        ensure_data_dir,
        ensure_private_dir,
        private_dir_problems,
    )

    ensure_data_dir()
    ensure_private_dir(models_dir)
    marker = models_dir / MODELS_MARKER_NAME
    if not os.path.lexists(marker):
        with open_part_file(marker) as out:
            out.write(
                b"Models downloaded by tools/download-models.py. tools/cleanup-models.py -y "
                b"deletes GGUF files here that tools/models.yaml no longer names.\n"
            )
    return private_dir_problems(models_dir)


def download_gguf(
    entry: ModelEntry, *, allow_unpinned: bool, downloader: Downloader | None = None
) -> bool:
    """Fetch one GGUF, verify it, and move it into place. Returns success."""
    dl = downloader or Downloader()
    assert entry.target_path is not None
    target = entry.target_path
    if entry.sha256 is None and not allow_unpinned:
        print(
            f"[download] {entry.name}: REFUSED, no sha256 pinned in models.yaml. Pin it from "
            "the repository file listing, or pass --allow-unpinned to fetch it unverified.",
            file=sys.stderr,
        )
        return False
    if target.is_file():
        ok, _ = checksum_ok(target, entry.sha256)
        if ok:
            print(f"[download] {entry.name}: already present and verified")
            size = target.stat().st_size
            dl.progress.event(
                "present",
                model=entry.name,
                file=entry.filename,
                bytes_done=size,
                total=size,
                sha256=entry.sha256,
                pinned=True,
            )
            return True
        if entry.sha256 is not None:
            print(f"[download] {entry.name}: on-disk file does not match the pin; re-downloading")

    url = gguf_url(entry, dl.policy.endpoint)
    partial = target.with_name(target.name + ".part")
    print(f"[download] {entry.name}: {url}")
    actual = fetch_verified(
        dl,
        model=entry.name,
        file=entry.filename,
        url=url,
        part=partial,
        pin=entry.sha256,
        limit=entry.size or MAX_FILE_BYTES,
    )
    if actual is None:
        return False
    if entry.sha256 is None:
        bar = "!" * 78
        print(
            f"{bar}\n!! UNVERIFIED MODEL: {entry.name} has no sha256 pin; --allow-unpinned "
            f"is set.\n!! Computed SHA256: {actual}\n!! Compare it with the repository file "
            f"listing, then pin it in models.yaml.\n{bar}",
            file=sys.stderr,
        )
    os.replace(partial, target)
    print(
        f"[download] {entry.name}: SHA256 {actual} {'verified' if entry.sha256 else '(unpinned)'}"
    )
    size = target.stat().st_size
    dl.progress.event(
        "done",
        model=entry.name,
        file=entry.filename,
        bytes_done=size,
        total=size,
        sha256=actual,
        pinned=entry.sha256 is not None,
    )
    return True


# ---------------------------------------------------------------------------
# Hugging Face snapshots: the cache layout the services read offline
# ---------------------------------------------------------------------------


def models_location() -> Path | None:
    """The relocated models directory (``paths.modelsDir``, else ``<data>/models``), or None.

    None means the checkout's ``models/`` and the user's Hugging Face cache, as always.
    """
    try:
        from polder_sdk.platform_config import configured_models_dir
    except ImportError as exc:
        raise ModelConfigError(
            "polder-sdk is missing. Run `uv sync --all-packages`, then "
            "`uv run python tools/download-models.py ...`."
        ) from exc
    try:
        return configured_models_dir()
    except ValueError as exc:  # PlatformConfigError, an unset ${VAR} in polder.yaml
        raise ModelConfigError(str(exc)) from exc


def use_models_location(models_dir: Path | None) -> None:
    """Point ``HF_HOME`` at ``<models>/huggingface`` unless the environment already names one."""
    if models_dir is not None:
        os.environ.setdefault("HF_HOME", str(models_dir / "huggingface"))


def hf_cache_dir() -> Path:
    """The Hugging Face hub cache, resolved like huggingface_hub does."""
    if os.environ.get("HF_HUB_CACHE"):
        return Path(os.environ["HF_HUB_CACHE"])
    if os.environ.get("HF_HOME"):
        return Path(os.environ["HF_HOME"]) / "hub"
    return Path.home() / ".cache" / "huggingface" / "hub"


def _hf_repo_dir(entry: ModelEntry) -> Path:
    return hf_cache_dir() / ("models--" + entry.repo_id.replace("/", "--"))


def hf_snapshot_dir(entry: ModelEntry) -> Path:
    """``snapshots/<revision>`` of an hf entry (parse_entry guarantees a commit hash)."""
    if not entry.revision:
        raise ModelConfigError(f"{entry.name}: hf entries need a pinned revision")
    return _hf_repo_dir(entry) / "snapshots" / entry.revision


def hf_part_path(entry: ModelEntry, path: str) -> Path:
    """Where a snapshot file is downloaded before it is verified (beside the blobs)."""
    key = hashlib.sha256(f"{entry.revision}/{path}".encode()).hexdigest()[:32]
    return _hf_repo_dir(entry) / "blobs" / f"{key}.part"


def hf_file_url(entry: ModelEntry, path: str, endpoint: str = HF_ENDPOINT) -> str:
    revision = urllib.parse.quote(entry.revision or "", safe="")
    return f"{endpoint}/{entry.repo_id}/resolve/{revision}/{urllib.parse.quote(path)}"


def install_hf_file(entry: ModelEntry, path: str, source: Path, sha256: str) -> Path:
    """Move a verified file into the cache as huggingface_hub lays it out; return its path.

    The content goes to ``blobs/<sha256>`` and ``snapshots/<revision>/<path>`` links to it with a
    relative link. Where links cannot be created (Windows without the right to), the file is
    moved into the snapshot itself, as huggingface_hub does. ``source`` must be on the same
    volume (a ``.part`` in ``blobs/``).
    """
    blob = _hf_repo_dir(entry) / "blobs" / sha256
    blob.parent.mkdir(parents=True, exist_ok=True)
    os.replace(source, blob)
    link = hf_snapshot_dir(entry) / safe_repo_path(path)
    link.parent.mkdir(parents=True, exist_ok=True)
    temp = link.with_name(link.name + ".polder-link")
    temp.unlink(missing_ok=True)
    try:
        os.symlink(os.path.relpath(blob, link.parent), temp)
    except (OSError, NotImplementedError):
        os.replace(blob, link)
        return link
    os.replace(temp, link)
    return link


def record_cache_ref(entry: ModelEntry) -> None:
    """Point ``refs/<cache_ref>`` of the Hugging Face cache at the pinned revision.

    A download by commit hash leaves no branch record, and an offline load by model
    name (no revision, so ``main``) can only resolve a branch through that record.
    """
    if not entry.cache_ref or not entry.revision:
        return
    ref_path = _hf_repo_dir(entry) / "refs" / entry.cache_ref
    ref_path.parent.mkdir(parents=True, exist_ok=True)
    if not ref_path.is_file() or ref_path.read_text(encoding="utf-8").strip() != entry.revision:
        ref_path.write_text(entry.revision, encoding="utf-8")


def hf_snapshot_present(entry: ModelEntry) -> bool:
    """Whether the pinned snapshot is cached, with every file it names (patterns and pins)."""
    snapshots = _hf_repo_dir(entry) / "snapshots"
    if entry.revision:
        snapshot = snapshots / entry.revision
        if not snapshot.is_dir():
            return False
        # Plain file names can be checked; glob patterns cannot be told apart from a miss.
        named = [item for item in entry.allow_patterns if is_plain_pattern(item)]
        named += [path for path, _ in entry.files]
        if not all((snapshot / item).exists() for item in named):
            return False
        if entry.cache_ref:
            ref_path = _hf_repo_dir(entry) / "refs" / entry.cache_ref
            return ref_path.is_file() and ref_path.read_text(encoding="utf-8").strip() == (
                entry.revision
            )
        return True
    return snapshots.is_dir() and any(snapshots.iterdir())


@dataclass(frozen=True)
class RepoFile:
    """One file of the repository listing."""

    path: str
    size: int | None
    #: The SHA256 Hugging Face records for a file stored with Git LFS or Xet (None: in Git).
    lfs_sha256: str | None


def _listing_error(message: str) -> DownloadError:
    """A repository file listing the download cannot use; the wizard says it in its language."""
    return DownloadError(message, code="download_listing_unusable", params={"detail": message})


def list_repo_files(dl: Downloader, entry: ModelEntry) -> dict[str, RepoFile]:
    """The repository's files at the pinned revision, with sizes and LFS hashes (Hub API).

    Only names that :func:`allowed_by` selects are kept, and each of those must pass
    :func:`safe_repo_path`; other files of the repository are ignored.
    """
    url = f"{dl.policy.endpoint}/api/models/{entry.repo_id}/revision/{entry.revision}?blobs=true"

    def attempt() -> bytes:
        with dl.open(url, {}) as response:
            try:
                body: bytes = response.read(LISTING_LIMIT + 1)
            except (OSError, http.client.HTTPException) as exc:
                raise TransientError(
                    f"the file listing broke off ({exc!r})", code="download_listing_broken"
                ) from None
        if len(body) > LISTING_LIMIT:
            raise _listing_error("the repository file listing is larger than expected")
        return body

    body = with_retries(dl, entry.name, "(file list)", attempt)
    try:
        data = json.loads(body)
        siblings = list(data["siblings"])
        listed_revision = data.get("sha")
    except (ValueError, KeyError, TypeError, RecursionError) as exc:
        raise _listing_error(f"cannot read the repository file listing: {exc}") from None
    if listed_revision != entry.revision:
        raise _listing_error(f"the file listing is for revision {listed_revision!r}")
    files: dict[str, RepoFile] = {}
    for item in siblings:
        if not isinstance(item, dict) or not isinstance(item.get("rfilename"), str):
            raise _listing_error("cannot read the repository file listing: a file without a name")
        path = item["rfilename"]
        if not allowed_by(path, entry.allow_patterns):
            continue
        try:
            safe_repo_path(path)
        except ValueError as exc:
            raise _listing_error(f"refusing the repository file listing: {exc}") from None
        size = item.get("size")
        lfs = item.get("lfs")
        digest = str(lfs.get("sha256") or "").lower() if isinstance(lfs, dict) else ""
        files[path] = RepoFile(
            path=path,
            size=size if isinstance(size, int) and size >= 0 else None,
            lfs_sha256=digest if SHA256_RE.match(digest) else None,
        )
    return files


def hf_files(dl: Downloader, entry: ModelEntry) -> list[str]:
    """The files an hf entry fetches: its pins, else its plain patterns, else a listing."""
    if entry.files:
        return [path for path, _ in entry.files]
    if entry.allow_patterns and all(is_plain_pattern(p) for p in entry.allow_patterns):
        return list(entry.allow_patterns)
    return sorted(list_repo_files(dl, entry))


def cached_file(entry: ModelEntry, path: str) -> Path | None:
    """``snapshots/<revision>/<path>`` when it is a file inside this repository's cache folder.

    A link that leads out of ``models--<org>--<name>`` (to another folder or file on the
    machine) is not treated as the model's file: nothing hashes, packs, or trusts it.
    """
    candidate = hf_snapshot_dir(entry) / path
    try:
        if not candidate.is_file():
            return None
        inside = candidate.resolve().is_relative_to(_hf_repo_dir(entry).resolve())
    except (OSError, RuntimeError):  # a dangling or looping link
        return None
    return candidate if inside else None


def local_hf_files(entry: ModelEntry) -> list[str]:
    """The files of an hf entry as they are in the local cache (no network)."""
    if entry.files:
        return [path for path, _ in entry.files]
    if entry.allow_patterns and all(is_plain_pattern(p) for p in entry.allow_patterns):
        return list(entry.allow_patterns)
    snapshot = hf_snapshot_dir(entry)
    if not snapshot.is_dir():
        return []
    found = (item.relative_to(snapshot).as_posix() for item in sorted(snapshot.rglob("*")))
    return [
        path
        for path in found
        if allowed_by(path, entry.allow_patterns) and cached_file(entry, path) is not None
    ]


def _download_hf_file(dl: Downloader, entry: ModelEntry, path: str, pin: str | None) -> bool:
    present = cached_file(entry, path)
    if present is not None:
        actual = sha256_of(present)
        if pin is None or actual == pin:
            if pin is None:
                dl.observed.setdefault(entry.name, {})[path] = actual
            size = present.stat().st_size
            dl.progress.event(
                "present",
                model=entry.name,
                file=path,
                bytes_done=size,
                total=size,
                sha256=actual,
                pinned=pin is not None,
            )
            return True
        print(f"[download] {entry.name}: {path} does not match its pin; downloading it again")
    part = hf_part_path(entry, path)
    url = hf_file_url(entry, path, dl.policy.endpoint)
    fetched = fetch_verified(dl, model=entry.name, file=path, url=url, part=part, pin=pin)
    if fetched is None:
        return False
    installed = install_hf_file(entry, path, part, fetched)
    if pin is None:
        dl.observed.setdefault(entry.name, {})[path] = fetched
    size = installed.stat().st_size
    dl.progress.event(
        "done",
        model=entry.name,
        file=path,
        bytes_done=size,
        total=size,
        sha256=fetched,
        pinned=pin is not None,
    )
    return True


def download_hf(
    entry: ModelEntry, *, allow_unpinned: bool = False, downloader: Downloader | None = None
) -> bool:
    """Fetch the files of a pinned repository snapshot into the Hugging Face cache.

    Fails closed like a GGUF entry: a snapshot without ``files:`` pins is refused unless
    ``allow_unpinned`` is set.
    """
    dl = downloader or Downloader()
    if not entry.files and not allow_unpinned:
        print(
            f"[download] {entry.name}: REFUSED, no `files:` hashes pinned in models.yaml. Pin "
            "them (`download-models.py pin`), or pass --allow-unpinned to fetch the snapshot "
            "verified by its revision only.",
            file=sys.stderr,
        )
        return False
    scope = f" ({len(entry.allow_patterns)} patterns)" if entry.allow_patterns else ""
    print(f"[download] {entry.name}: snapshot {entry.repo_id}@{entry.revision}{scope}")
    try:
        paths = hf_files(dl, entry)
    except DownloadError as exc:
        _fail(dl, entry.name, "(file list)", str(exc), exc.code, exc.params)
        return False
    if not paths:
        _fail(
            dl,
            entry.name,
            "(file list)",
            "allow_patterns select no file of the repository",
            "download_no_files_selected",
        )
        return False
    pins = entry.file_pins
    ok = True
    for path in paths:
        ok = _download_hf_file(dl, entry, path, pins.get(path)) and ok
    if ok:
        record_cache_ref(entry)
    return ok


# ---------------------------------------------------------------------------
# Pinning snapshot files (maintainers)
# ---------------------------------------------------------------------------


def pin_from_listing(
    dl: Downloader, entry: ModelEntry, scratch: Path, *, small_limit: int = SMALL_FILE_LIMIT
) -> dict[str, str]:
    """The SHA256 of every file an hf entry selects, without downloading large files.

    Files stored with Git LFS or Xet take the SHA256 Hugging Face lists for them
    (``?blobs=true``). A file stored in Git has no SHA256 in the listing; it is downloaded into
    ``scratch`` (never into the cache) and hashed, which is only allowed below
    ``small_limit`` bytes.
    """
    listing = list_repo_files(dl, entry)
    if entry.allow_patterns and all(is_plain_pattern(p) for p in entry.allow_patterns):
        missing = sorted(set(entry.allow_patterns) - set(listing))
        if missing:
            raise DownloadError(f"not in the repository at this revision: {', '.join(missing)}")
        listing = {path: listing[path] for path in entry.allow_patterns}
    if not listing:
        raise DownloadError("allow_patterns select no file of the repository")
    pins: dict[str, str] = {}
    for path, info in sorted(listing.items()):
        if info.lfs_sha256:
            pins[path] = info.lfs_sha256
            continue
        if info.size is None or info.size > small_limit:
            raise DownloadError(
                f"{path} is stored in Git, not LFS, and is larger than {small_limit} bytes; "
                "pin it by hand after a download"
            )
        part = scratch / hashlib.sha256(path.encode()).hexdigest()[:32]
        url = hf_file_url(entry, path, dl.policy.endpoint)
        digest = fetch_verified(
            dl, model=entry.name, file=path, url=url, part=part, pin=None, limit=small_limit
        )
        discard_part(part)
        if digest is None:
            raise DownloadError(f"{path}: the small-file download failed")
        pins[path] = digest
    return pins


def confirm_with_listing(
    dl: Downloader, entries: Sequence[ModelEntry], observed: Mapping[str, Mapping[str, str]]
) -> list[str]:
    """Compare observed hashes with the SHA256 the repository lists for LFS files.

    Returns the disagreements; an empty list means every LFS file matched (files stored in
    Git have no listed SHA256 and keep the observed one).
    """
    problems: list[str] = []
    for entry in entries:
        if entry.name not in observed:
            continue
        try:
            listing = list_repo_files(dl, entry)
        except DownloadError as exc:
            problems.append(f"{entry.name}: cannot read the repository listing: {exc}")
            continue
        for path, digest in observed[entry.name].items():
            listed = listing.get(path)
            if listed is not None and listed.lfs_sha256 and listed.lfs_sha256 != digest:
                problems.append(
                    f"{entry.name}: {path}: downloaded {digest}, the repository lists "
                    f"{listed.lfs_sha256}"
                )
    return problems


# ---------------------------------------------------------------------------
# Hashes of unpinned snapshots
# ---------------------------------------------------------------------------


def report_unpinned(observed: Mapping[str, Mapping[str, str]]) -> None:
    """Warn that snapshots were accepted on their revision only, and print what arrived."""
    if not observed:
        return
    bar = "!" * 78
    lines = [
        bar,
        "!! UNPINNED SNAPSHOT FILES: tools/models.yaml lists no `files:` hashes for these",
        "!! entries, so their content is pinned by revision only. Observed SHA256:",
    ]
    for name, files in sorted(observed.items()):
        lines.append(f"!!   {name}:")
        lines.extend(f"!!     {path}: {digest}" for path, digest in sorted(files.items()))
    lines += [
        "!! Pin them from the repository listing: `download-models.py pin --only <name>",
        "!! --write-hashes <copy.yaml>`, review the copy, and commit it as tools/models.yaml.",
        bar,
    ]
    print("\n".join(lines), file=sys.stderr)


def _with_file_pins(lines: list[str], name: str, files: Mapping[str, str]) -> list[str]:
    """Insert (or replace) the ``files:`` list of one entry, keeping every other line."""
    item_re = re.compile(rf"^(?P<indent> *)-\s+name:\s*['\"]?{re.escape(name)}['\"]?\s*(#.*)?$")
    start = indent = -1
    for number, line in enumerate(lines):
        match = item_re.match(line.rstrip("\r\n"))
        if match:
            start, indent = number, len(match.group("indent"))
            break
    if start < 0:
        raise ModelConfigError(f"{name}: no `- name: {name}` line to add the hashes to")

    def lead(line: str) -> int:
        return len(line) - len(line.lstrip(" "))

    end = len(lines)
    for number in range(start + 1, len(lines)):
        if lines[number].strip() and lead(lines[number]) <= indent:
            end = number
            break
    while end > start + 1 and (not lines[end - 1].strip() or lines[end - 1].lstrip()[0] == "#"):
        end -= 1

    field_indent = indent + 2
    block: list[str] = []
    skipping = False
    for line in lines[start:end]:
        if skipping and (not line.strip() or lead(line) > field_indent):
            continue
        skipping = False
        if lead(line) == field_indent and line.strip().startswith("files:"):
            skipping = True
            continue
        block.append(line)
    insert_at = len(block)
    for number, line in enumerate(block):
        if lead(line) == field_indent and line.strip().startswith("sha256:"):
            insert_at = number + 1
    newline = "\r\n" if lines[start].endswith("\r\n") else "\n"
    pad = " " * field_indent
    pins = [f"{pad}files:{newline}"]
    for path, digest in sorted(files.items()):
        pins += [
            f"{pad}  - path: {json.dumps(path)}{newline}",
            f'{pad}    sha256: "{digest}"{newline}',
        ]
    block[insert_at:insert_at] = pins
    return lines[:start] + block + lines[end:]


def write_hashes_copy(
    config_path: Path, observed: Mapping[str, Mapping[str, str]], out: Path
) -> None:
    """Write a copy of ``models.yaml`` with ``files:`` hashes for the observed entries.

    Comments and every other line stay as they are. The copy is parsed back before it is
    written, so a maintainer only has to review and commit it.
    """
    if out.resolve() == config_path.resolve():
        raise ModelConfigError("--write-hashes writes a copy; name a file other than models.yaml")
    lines = config_path.read_text(encoding="utf-8").splitlines(keepends=True)
    for name, files in sorted(observed.items()):
        lines = _with_file_pins(lines, name, files)
    text = "".join(lines)

    import yaml

    items = (yaml.safe_load(text) or {}).get("models") or []
    written = {entry.name: entry for entry in (parse_entry(item) for item in items)}
    for name, files in observed.items():
        if name not in written or written[name].file_pins != dict(files):
            raise ModelConfigError(f"{name}: the hashes did not round-trip; nothing was written")
    partial = out.with_name(out.name + ".part")
    with open_part_file(partial) as handle:
        handle.write(text.encode("utf-8"))
    os.replace(partial, out)
    print(f"[models] wrote the hashes of {', '.join(sorted(observed))} to {out}")


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_list(entries: Sequence[ModelEntry]) -> int:
    for entry in entries:
        if entry.kind == "hf":
            pin = f"{len(entry.files)} files pinned" if entry.files else "files not pinned"
        else:
            pin = entry.sha256 or ("not pinned" if entry.kind == "gguf" else "n/a")
        where = ", ".join(entry.profiles) or "every profile"
        print(f"{entry.name}  [{entry.kind}] {entry.repo_id}  sha256: {pin}  profiles: {where}")
        print(f"  license {entry.license} ({entry.model_card})")
        for line in license_lines(entry)[1:]:
            print(line)
    return 0


def _existing_folder(path: Path) -> Path:
    """The nearest folder of ``path`` that exists, for the free-space figure of its volume."""
    for candidate in path.parents:
        if candidate.is_dir():
            return candidate
    return Path(path.anchor or ".")


def _shortfall_line(anchor: Path, total: int, free: int) -> str:
    """One volume of :func:`space_shortfalls` as English text."""
    return f"{anchor}: the models need {total / 1e9:.1f} GB, {free / 1e9:.1f} GB is free"


def space_problems(
    entries: Sequence[ModelEntry],
    downloader: Downloader | None = None,
    *,
    allow_unpinned: bool = True,
) -> list[str]:
    """Volumes that lack room for the files the download still has to write (#279, #405), as
    text; :func:`space_shortfalls` has the same volumes as figures.
    """
    return [
        _shortfall_line(*shortfall)
        for shortfall in space_shortfalls(entries, downloader, allow_unpinned=allow_unpinned)
    ]


def _part_bytes(part: Path, size: int) -> int:
    """Bytes a ``.part`` file already holds of a file of ``size`` bytes; 0 when there is none."""
    with contextlib.suppress(OSError):
        if part.is_file():
            return min(part.stat().st_size, size)
    return 0


def _gguf_bytes_to_write(entry: ModelEntry) -> tuple[Path, int] | None:
    """``(target, bytes the download will write)`` for a GGUF entry; None when it writes none.

    Nothing is written for a pinned file that is on disk and passes its hash: the same check
    :func:`download_gguf` makes. A file of the right size with another hash (or an unpinned
    entry's file) is downloaded again in full, because the existing file stays until the new
    one verifies. What a ``.part`` file holds is not written twice.
    """
    target = entry.target_path
    if entry.kind != "gguf" or not entry.size or target is None:
        return None
    with contextlib.suppress(OSError):
        # A file of another size cannot have the pinned hash: do not read it for the check.
        if (
            entry.sha256
            and target.is_file()
            and target.stat().st_size == entry.size
            and checksum_ok(target, entry.sha256)[0]
        ):
            return None
    kept = _part_bytes(target.with_name(target.name + ".part"), entry.size)
    return target.with_name(target.name + ".part"), entry.size - kept


def _hf_bytes_to_write(
    entry: ModelEntry, dl: Downloader, *, allow_unpinned: bool
) -> list[tuple[Path, int]]:
    """``(a path on the volume, bytes)`` of every file of an hf entry the download will write.

    Sizes come from the repository listing (the Hub API, as :func:`download_hf` reads it): the
    ``models.yaml`` entry has none. A file that is in the cache and passes its pin is not
    written again; one that fails it (or an unpinned file with another pin) is, in full. A
    listing that cannot be read counts nothing: the download then fails with its own reason.
    A file the listing gives no size for cannot be counted.
    """
    if not entry.files and not allow_unpinned:
        return []  # download_hf refuses this entry and writes nothing
    try:
        listing = list_repo_files(dl, entry)
    except DownloadError:
        return []
    if entry.files:
        paths = [path for path, _ in entry.files]
    elif entry.allow_patterns and all(is_plain_pattern(p) for p in entry.allow_patterns):
        paths = list(entry.allow_patterns)
    else:
        paths = sorted(listing)
    pins = entry.file_pins
    written: list[tuple[Path, int]] = []
    for path in paths:
        listed = listing.get(path)
        size = listed.size if listed is not None else None
        pin = pins.get(path)
        present = cached_file(entry, path)
        with contextlib.suppress(OSError):
            if present is not None and (
                pin is None
                or (
                    (size is None or present.stat().st_size == size)
                    and checksum_ok(present, pin)[0]
                )
            ):
                continue
        if size is None:
            continue
        part = hf_part_path(entry, path)
        written.append((part, size - _part_bytes(part, size)))
    return written


def space_shortfalls(
    entries: Sequence[ModelEntry],
    downloader: Downloader | None = None,
    *,
    allow_unpinned: bool = True,
) -> list[tuple[Path, int, int]]:
    """Volumes that lack room for the files the download will write (#279, #405), as
    ``(a folder on the volume, bytes needed, bytes free)``.

    Counts every file the download will fetch: each ``kind: gguf`` entry with a ``size``, and
    each file of a ``kind: hf`` snapshot (sizes from the repository listing, one Hub API
    request per snapshot through ``downloader``). A file that is already there counts only when
    it is not what the download wants: a pinned file that passes its hash is present and counts
    nothing (it is hashed here, as the download hashes it); a file of the right size with another
    hash, or a file of an unpinned entry, is downloaded again in full. An existing file is never
    subtracted: the download keeps it until the new one verifies. The bytes a ``.part`` file
    holds are not counted twice. With ``allow_unpinned`` False an entry the download refuses
    for lack of a pin is not counted. No margin: this checks that the download fits, nothing
    more. Checked before anything downloads.
    """
    writes: list[tuple[Path, int]] = []
    dl = downloader
    for entry in entries:
        if entry.kind == "gguf":
            if entry.sha256 is None and not allow_unpinned:
                continue  # download_gguf refuses it
            gguf = _gguf_bytes_to_write(entry)
            if gguf is not None:
                writes.append(gguf)
        elif entry.kind == "hf":
            dl = dl or Downloader()
            writes.extend(_hf_bytes_to_write(entry, dl, allow_unpinned=allow_unpinned))
    needed: dict[int, tuple[Path, int]] = {}
    for path, size in writes:
        folder = _existing_folder(path)
        try:
            device = folder.stat().st_dev
        except OSError:
            continue
        anchor, total = needed.get(device, (folder, 0))
        needed[device] = (anchor, total + size)
    shortfalls = []
    for anchor, total in needed.values():
        try:
            free = shutil.disk_usage(anchor).free
        except OSError:
            continue
        if total > free:
            shortfalls.append((anchor, total, free))
    return shortfalls


def cmd_download(
    entries: Sequence[ModelEntry],
    *,
    accepted: Sequence[str],
    allow_unpinned: bool,
    downloader: Downloader | None = None,
) -> int:
    dl = downloader or Downloader()
    for entry in entries:
        for line in license_lines(entry):
            print(f"[license] {line}")
    refused = refused_by_license(entries, accepted)
    if refused:
        for entry in refused:
            print(f"[license] REFUSED: {license_refusal_message(entry)}", file=sys.stderr)
        print("[download] nothing was downloaded.", file=sys.stderr)
        names = ", ".join(entry.name for entry in refused)
        dl.progress.error(
            f"restricted license not accepted: {names}", "download_license_refused", models=names
        )
        return 2
    shortfalls = space_shortfalls(entries, dl, allow_unpinned=allow_unpinned)
    if shortfalls:
        for shortfall in shortfalls:
            line = _shortfall_line(*shortfall)
            print(f"[download] REFUSED, not enough free disk space: {line}", file=sys.stderr)
        print(
            "[download] nothing was downloaded. Free up space, or move the models folder "
            "(paths.modelsDir in polder.yaml) to a disk with more room.",
            file=sys.stderr,
        )
        anchor, needed, free = shortfalls[0]
        dl.progress.error(
            f"not enough free disk space: {_shortfall_line(anchor, needed, free)}",
            "download_no_space",
            path=str(anchor),
            needed_gb=round(needed / 1e9, 1),
            free_gb=round(free / 1e9, 1),
        )
        return 2

    rc = 0
    for entry in entries:
        if entry.kind == "gguf":
            ok = download_gguf(entry, allow_unpinned=allow_unpinned, downloader=dl)
        elif entry.kind == "hf":
            ok = download_hf(entry, allow_unpinned=allow_unpinned, downloader=dl)
        else:
            print(
                f"[download] {entry.name}: Ollama tag {entry.repo_id}; pull it with "
                "`uv run python tools/setup-ollama.py`"
            )
            ok = True
        rc = rc or (0 if ok else 1)
    report_unpinned(dl.observed)
    return rc


def cmd_verify(entries: Sequence[ModelEntry]) -> int:
    rc = 0
    for entry in entries:
        if entry.kind == "ollama":
            print(f"[verify] {entry.name}: Ollama tag, verified by Ollama itself")
            continue
        if entry.kind == "hf":
            rc = _verify_hf(entry) or rc
            continue
        assert entry.target_path is not None
        if not entry.target_path.is_file():
            print(f"[verify] {entry.name}: MISSING ({entry.target_path})", file=sys.stderr)
            rc = 1
            continue
        if entry.sha256 is None:
            print(f"[verify] {entry.name}: FAILED, no sha256 pinned", file=sys.stderr)
            rc = 1
            continue
        ok, actual = checksum_ok(entry.target_path, entry.sha256)
        if ok:
            print(f"[verify] {entry.name}: OK")
        else:
            print(
                f"[verify] {entry.name}: SHA256 MISMATCH (expected {entry.sha256}, got {actual})",
                file=sys.stderr,
            )
            rc = 1
    return rc


def _verify_hf(entry: ModelEntry) -> int:
    if not hf_snapshot_present(entry):
        print(f"[verify] {entry.name}: snapshot MISSING")
        return 1
    if not entry.files:
        print(
            f"[verify] {entry.name}: FAILED, no `files:` hashes pinned in models.yaml",
            file=sys.stderr,
        )
        return 1
    bad = []
    for path, pin in entry.files:
        present = cached_file(entry, path)
        if present is None or sha256_of(present) != pin:
            bad.append(path)
    if bad:
        print(f"[verify] {entry.name}: SHA256 MISMATCH in {', '.join(bad)}", file=sys.stderr)
        return 1
    print(f"[verify] {entry.name}: snapshot present, {len(entry.files)} files OK")
    return 0


def cmd_compute(entries: Sequence[ModelEntry], observed: dict[str, dict[str, str]]) -> int:
    """Print the SHA256 of local files; hf files land in ``observed`` for --write-hashes."""
    for entry in entries:
        if entry.kind == "hf":
            for path in local_hf_files(entry):
                present = cached_file(entry, path)
                if present is None:
                    where = hf_snapshot_dir(entry) / path
                    print(f"{entry.name}: {path}: MISSING ({where})", file=sys.stderr)
                    continue
                digest = sha256_of(present)
                observed.setdefault(entry.name, {})[path] = digest
                print(f"{entry.name}: {path}: {digest}")
            continue
        if entry.kind != "gguf" or entry.target_path is None:
            continue
        if not entry.target_path.is_file():
            print(f"{entry.name}: MISSING ({entry.target_path})", file=sys.stderr)
            continue
        print(f"{entry.name}: {sha256_of(entry.target_path)}  # {entry.target_path}")
    return 0


def cmd_pin(entries: Sequence[ModelEntry], dl: Downloader) -> int:
    """Hashes for every selected hf entry from the repository listing (see pin_from_listing)."""
    rc = 0
    with tempfile.TemporaryDirectory(prefix="polder-pin-") as scratch:
        for entry in entries:
            if entry.kind != "hf":
                continue
            try:
                pins = pin_from_listing(dl, entry, Path(scratch))
            except DownloadError as exc:
                print(f"[pin] {entry.name}: {exc}", file=sys.stderr)
                rc = 1
                continue
            dl.observed[entry.name] = pins
            changed = "" if pins == entry.file_pins else "  (differs from models.yaml)"
            print(f"[pin] {entry.name} @ {entry.revision}{changed}")
            for path, digest in sorted(pins.items()):
                print(f"  {path}: {digest}")
    return rc


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download and verify the models listed in tools/models.yaml.",
    )
    parser.add_argument("command", choices=("list", "download", "verify", "compute", "pin"))
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="path to models.yaml")
    parser.add_argument(
        "--profile",
        default="",
        help="only the models this system profile needs (default: POLDER_PROFILE)",
    )
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="NAME",
        help="only this model entry (repeatable); overrides --profile",
    )
    parser.add_argument(
        "--accept-license",
        action="append",
        default=[],
        metavar="ID",
        help="accept a restricted license by SPDX id or model name (repeatable)",
    )
    parser.add_argument(
        "--allow-unpinned",
        action="store_true",
        help="download gguf entries without sha256 and hf entries without files:, "
        "verified by revision only, with a loud warning",
    )
    parser.add_argument(
        "--no-proxy",
        action="store_true",
        help="connect directly, ignoring proxy environment variables and system proxy settings",
    )
    parser.add_argument(
        "--progress",
        choices=PROGRESS_MODES,
        default="human",
        help="json: one JSON object per event on stdout, other messages on stderr",
    )
    parser.add_argument(
        "--retries",
        type=int,
        default=DEFAULT_RETRIES,
        metavar="N",
        help=f"attempts per file before giving up (default {DEFAULT_RETRIES})",
    )
    parser.add_argument(
        "--write-hashes",
        default="",
        metavar="COPY",
        help="pin/download/compute: write a copy of models.yaml with the hf file hashes",
    )
    args = parser.parse_args(argv)
    if args.retries < 1:
        parser.error("--retries must be at least 1")

    json_out = sys.stdout
    try:
        if args.progress == "json":
            # Standard output carries only the events; every message goes to standard error.
            with contextlib.redirect_stdout(sys.stderr):
                return _run(args, Progress("json", json_out))
        return _run(args, Progress("human"))
    except KeyboardInterrupt:
        # Ctrl-C: the .part and its .part.json record stay, so the next run resumes them.
        # Human mode may have a progress line open (\r, no newline); end it first.
        lead = "" if args.progress == "json" else "\n"
        print(
            f"{lead}[download] interrupted; run the same command again to resume.", file=sys.stderr
        )
        return 130


def _run(args: argparse.Namespace, progress: Progress) -> int:
    profile_id = (args.profile or os.environ.get("POLDER_PROFILE", "")).strip()
    config_path = Path(args.config)
    try:
        models_dir = models_location()
        entries = select_entries(
            load_entries(config_path, models_dir=models_dir), profile_id, args.only
        )
    except ModelConfigError as exc:
        print(f"[models] ERROR: {exc}", file=sys.stderr)
        progress.error(str(exc), "models_config_error", detail=str(exc)[:500])
        return 1
    use_models_location(models_dir)
    if models_dir is not None:
        print(f"[models] models directory: {models_dir} (HF_HOME={os.environ['HF_HOME']})")
        if args.command == "download":
            for problem in prepare_models_dir(models_dir):
                print(f"[models] WARNING: {problem}", file=sys.stderr)
    if profile_id and not args.only:
        print(f"[models] profile: {profile_id}")
    if not entries:
        print("[models] no models selected; nothing to do")
        return 0

    if args.command == "list":
        return cmd_list(entries)
    if args.command == "verify":
        return cmd_verify(entries)
    dl = Downloader(progress=progress, retries=args.retries, proxies={} if args.no_proxy else None)
    if args.command == "download":
        rc = cmd_download(
            entries,
            accepted=args.accept_license,
            allow_unpinned=args.allow_unpinned,
            downloader=dl,
        )
        if args.write_hashes and dl.observed:
            # LFS and Xet files: the repository's own SHA256 must agree with what arrived.
            problems = confirm_with_listing(dl, entries, dl.observed)
            for problem in problems:
                print(f"[models] ERROR: --write-hashes: {problem}", file=sys.stderr)
            if problems:
                return 1
    elif args.command == "pin":
        rc = cmd_pin(entries, dl)
    else:
        rc = cmd_compute(entries, dl.observed)
        if args.write_hashes and dl.observed:
            print(
                "[models] WARNING: compute hashes the local files only; `pin` takes the SHA256 "
                "of large files from the repository listing instead",
                file=sys.stderr,
            )
    if args.write_hashes and dl.observed:
        try:
            write_hashes_copy(config_path, dl.observed, Path(args.write_hashes))
        except (ModelConfigError, OSError) as exc:
            print(f"[models] ERROR: --write-hashes: {exc}", file=sys.stderr)
            return rc or 1
    elif args.write_hashes:
        print("[models] --write-hashes: every selected snapshot is pinned already; no copy")
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
