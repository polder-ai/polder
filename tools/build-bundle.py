#!/usr/bin/env python3
"""Build a per-OS Polder bundle: one ZIP that runs without uv, pnpm, Python, or Node.js.

A bundle (ADR 0006) carries its own runtimes and the built apps; the layout and the
``bundle.json`` marker are the contract in ``polder_sdk.bundle``::

    Polder.cmd | Polder.command   start Polder (deploy/bundle/), the file a user opens
    polder.ico                    (Windows) the Start menu shortcut's icon (deploy/bundle/)
    Polder.app/                   macOS only: opens Polder.command, so Spotlight and Apps
                                  (Launchpad before macOS 26) find Polder
    bundle.json                   the marker: runtimes and node apps, relative paths
    runtime/python/               python-build-standalone (install_only) with every Polder
                                  package installed into it from uv.lock, with hashes;
                                  licenses/ holds the texts of the libraries CPython links
                                  (from deploy/bundle/licenses/cpython/)
    runtime/node/                 the official Node.js binary and its LICENSE
    runtime/llama.cpp/            llama.cpp from tools/llama.yaml, laid out as setup-llama.py
                                  lays it out (active.json names the default backend)
    runtime/tesseract/            Tesseract, compiled by this build, which reads scans; tessdata/
                                  holds the English and Dutch language data, licenses/ the texts
    runtime/sources.json          where each runtime came from (URL, SHA-256, license), the
                                  libraries CPython links, and the commit it was built from
    apps/api/                     the built gateway with its production node_modules
    apps/web/dist/web/browser/    the built web app, served by the gateway, with a ``.br`` and
                                  a ``.gz`` file next to each compressible file
    tools/                        run-all and what it, setup, and the launcher import or read
    profiles/, polder.example.yaml, examples/corpus/
    agents/<id>/  each agent's agent.yaml manifest (the gateway reads it at startup) and its
                                  *.example.yaml files
    LICENSE, NOTICE, THIRD-PARTY-LICENSES.md

Never in a bundle: models, data, databases, indices, secrets, ``.env``, ``.git``, caches, or
development dependencies. Polder's own files ship only when git tracks them, and the build
checks the finished tree against an exclude list and fails when anything matches.

It needs CMake and a C++ compiler for Tesseract: Visual Studio's C++ build tools on Windows,
Xcode's command line tools on macOS, and GCC or Clang on Linux.

Run it on the operating system you build for, from a synced checkout (``uv sync
--all-packages``) without local changes: a bundle is built from a commit, which
``runtime/sources.json`` records. ``--allow-dirty`` builds anyway, for local experiments, and
names the result ``...-dirty``::

    uv run --no-sync python tools/build-bundle.py                    # this machine's target
    uv run --no-sync python tools/build-bundle.py --release 0.1.0b1  # a release (release.yml)
    uv run --no-sync python tools/build-bundle.py --list             # targets and pins
    uv run --no-sync python tools/build-bundle.py --fetch-only       # download and verify only
    uv run --no-sync python tools/build-bundle.py --allow-dirty      # a local experiment

Without ``--release`` the release name is the SDK version plus the short commit
(``0.1.0b1+4fee473``), so a local build is never mistaken for a published release.

Output, under ``--out`` (default ``build/bundle``, gitignored):``downloads/`` (the verified
archives, reused by the next build), ``polder-<release>-<target>/`` (the bundle as a folder),
``polder-<release>-<target>.zip``, and ``polder-<release>-<target>.zip.sha256``.

The build reaches the network: it downloads the archives pinned in ``tools/bundle.yaml`` and
``tools/llama.yaml`` (checked against their SHA-256, or SHA-512 for the pnpm tarball, before
anything is unpacked; a mismatch stops the build), the Python wheels of ``uv.lock`` (``uv pip
install --require-hashes --no-build``: wheels only), the build backend of the workspace packages
(hatchling, pinned with hashes in ``tools/bundle-build-constraints.txt``), and whatever pnpm
needs that is not in its store (``pnpm install`` and ``pnpm deploy`` run with
``--frozen-lockfile``). A bundle itself never downloads anything.

Why each step is the way it is:

- The Python packages are installed into the bundled interpreter itself, not into a virtual
  environment: a venv records the absolute path of its base interpreter, and a bundle must
  run from any folder. Console-script launchers record that path too, so they are removed;
  run-all starts services with ``python -I -m polder_sdk.bundle run <command>``.
- Bytecode is compiled last, with ``compileall --invalidation-mode unchecked-hash`` and the
  path prefix rewritten to ``runtime/python``: timestamp-checked bytecode would be stale
  after unzipping, and an install's bytecode records the build machine's folder (a user name
  under a home folder). A final scan reads every file up to 16 MiB, bytecode and binaries
  included, and fails on the checkout, the output folder, or the home folder of the build
  machine. The compressed web files are covered through their originals: the scan reads raw
  bytes, and ``apps/web/scripts/precompress.mjs --check`` (run on the copied folder, with the
  build's Node.js) fails the build unless every ``.br`` and ``.gz`` file decodes to exactly
  its scanned original, so none holds anything the scan did not see. The script does not ship.
- The gateway is deployed with ``pnpm deploy --prod`` from the lockfile into a flat
  (hoisted) ``node_modules``, with install scripts off: ``better-sqlite3`` ships prebuilt
  Node-API binaries, so no C toolchain is needed, here or on the user's machine. pnpm runs
  under the bundled Node.js, so whatever it builds matches the Node.js the bundle runs. It is
  the npm tarball pinned in ``tools/bundle.yaml`` (its version is ``packageManager`` of
  package.json), not Corepack, which Node.js 25 and later no longer ship; it is unpacked in
  the work folder and never ships. It runs with ``pm-on-fail=error`` and no update check, so
  it never downloads another pnpm. Packages that nothing in production needs (an optional peer
  such as ``ts-node``) are removed afterwards.
- Files that nothing reads at run time are pruned (``prune`` in ``tools/bundle.yaml``, issue
  #305): C and C++ headers of ``torch`` and ``numpy``, the CPython test suite, the ``test`` and
  ``tests`` folders and the ``.pyi`` stubs of the installed packages, and in the gateway's
  ``node_modules`` the type declarations, source maps, TypeScript sources, Markdown, and test
  and documentation folders. A bundle holds tens of thousands of small files, and every one of
  them costs time on a Windows computer that scans each new file when the ZIP is extracted.
  License and notice files always stay, ``*.dist-info`` folders and Polder's own packages are
  never touched, and the build then imports the packages ``prune.smoke_imports`` lists and loads
  every production dependency of the gateway, and refuses a ``node_modules`` file that refers
  into a removed folder.
- Tesseract is compiled from pinned source (``ocr`` in ``tools/bundle.yaml``, ADR 0029), because
  its project publishes no programs: zlib, libpng, and Leptonica as static libraries, then the
  program with them linked in, so nothing has to be installed next to it. The build then checks
  that it reports exactly the pinned versions and no other library, that it needs only libraries
  of the operating system, and, once the bundle is complete, that the bundled Python reads an
  English and a Dutch scan with it, each with only its own language data.
- ``@polder-ai/shared-types`` is published as TypeScript source in the workspace; Node.js
  does not strip types below ``node_modules``, so the bundle gets its compiled JavaScript.
- The ZIP is deterministic: sorted entries, one timestamp (``SOURCE_DATE_EPOCH``, else the
  time of the last commit), and fixed modes (``0o755`` for executables, ``Polder.command``
  and the program of ``Polder.app`` included, ``0o644`` for the rest). Only another version of the
  C++ compiler gives another Tesseract; ``runtime/sources.json`` names the one that was used.

Standard library plus PyYAML (from the workspace environment); uv and pnpm run as
subprocesses.
"""

from __future__ import annotations

import argparse
import ast
import base64
import binascii
import contextlib
import datetime as dt
import fnmatch
import hashlib
import importlib.util
import json
import os
import platform
import plistlib
import re
import shutil
import stat
import struct
import subprocess
import sys
import tomllib
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from types import ModuleType
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
TOOLS_DIR = REPO_ROOT / "tools"
DEFAULT_CONFIG = TOOLS_DIR / "bundle.yaml"
LLAMA_CONFIG = TOOLS_DIR / "llama.yaml"
#: The build backend of the workspace packages, pinned with hashes for `uv build`.
BUILD_CONSTRAINTS = TOOLS_DIR / "bundle-build-constraints.txt"
#: License texts of the libraries python-build-standalone links into CPython, per target.
CPYTHON_LICENSES = REPO_ROOT / "deploy" / "bundle" / "licenses" / "cpython" / "manifest.yaml"
DEFAULT_OUT = Path("build") / "bundle"
DOWNLOADS_DIR = "downloads"
CHUNK = 1024 * 1024
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
#: npm's ``dist.integrity`` (Subresource Integrity): ``sha512-`` and the base64 digest.
SRI_SHA512_RE = re.compile(r"^sha512-[A-Za-z0-9+/]+={0,2}$")

#: The schema of bundle.json this tool writes (``polder_sdk.bundle.SCHEMA_VERSION``).
MARKER_NAME = "bundle.json"
MARKER_SCHEMA = 1
SOURCES_FILE = "runtime/sources.json"
LICENSES_FILE = "THIRD-PARTY-LICENSES.md"

#: Where each runtime goes inside the bundle (bundle.json names the same paths).
PYTHON_DIR = "runtime/python"
#: Where the texts of CPython's linked libraries go (python-build-standalone's own layout).
CPYTHON_LICENSES_DIR = "runtime/python/licenses"
NODE_DIR = "runtime/node"
LLAMA_DIR = "runtime/llama.cpp"
TESSERACT_DIR = "runtime/tesseract"
API_PACKAGE = "@polder-ai/api"
API_DIR = "apps/api"
API_MAIN = "dist/main.js"
WEB_PACKAGE = "@polder-ai/web"
WEB_BUILD = "apps/web/dist/web/browser"
#: Writes the .br/.gz variants during the web build; ``--check`` verifies them (never shipped).
WEB_PRECOMPRESS_SCRIPT = "apps/web/scripts/precompress.mjs"
SHARED_TYPES_PACKAGE = "@polder-ai/shared-types"
SHARED_TYPES_DIR = "packages/shared-types"

#: The tools/ scripts a bundle runs: run-all (the supervisor), setup (the launcher loads it to
#: prepare the data directory), admin-url (the launcher's sign-in link), and diagnostics
#: (``polder diagnostics`` and the status icon's "Collect diagnostics" load it). Their sibling
#: imports, and the tools/ scripts they name, come along (:func:`tools_closure`).
TOOLS_ENTRIES = ("run-all.py", "setup.py", "admin-url.py", "diagnostics.py")
#: What those scripts read from tools/ at runtime.
TOOLS_DATA = ("run-all.yaml", "llama.yaml", "models.yaml", "diagnostics.yaml")
TOOLS_DATA_GLOBS = ("run-all.*.yaml",)
#: Project files and folders copied as they are (relative to the repository root).
PROJECT_FILES = ("LICENSE", "NOTICE", "polder.example.yaml")
PROJECT_TREES = ("profiles", "examples/corpus")
#: What a bundle ships of each agent folder: its manifest, which the gateway reads at startup
#: (ADR 0025), and the example files its config names (config.yaml is created from
#: config.example.yaml, which reads domains.example.yaml).
AGENT_EXAMPLE_SUFFIX = ".example.yaml"
AGENT_MANIFEST_NAME = "agent.yaml"
LAUNCHERS = {"win32": "deploy/bundle/Polder.cmd"}
#: The Start menu shortcut's icon at the top of a Windows bundle (``polder_launcher.shortcut``,
#: #234): the brand mark as PNG images in an ICO header, generated once and committed.
WINDOWS_ICON = "deploy/bundle/polder.ico"
POSIX_LAUNCHER = "deploy/bundle/Polder.command"
#: macOS only: the app that lets Spotlight and Apps (Launchpad before macOS 26) find Polder. It
#: opens the Polder.command next to it.
MACOS_APP = "deploy/bundle/Polder.app"
MACOS_APP_EXECUTABLE = "Contents/MacOS/Polder"
MACOS_APP_PLIST = "Contents/Info.plist"
MACOS_APP_FILES = (MACOS_APP_PLIST, MACOS_APP_EXECUTABLE, "Contents/Resources/Polder.icns")

#: The archives of the ``ocr`` block, in build order: each one needs the ones before it.
OCR_SOURCES = ("zlib", "libpng", "leptonica", "tesseract")
GIT_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
CMAKE_OPTION_RE = re.compile(r"^[A-Za-z0-9_]+=[A-Za-z0-9_./-]+$")

#: Windows: a path may hold 259 characters. This many are left for the folder the user unpacks
#: into (%USERPROFILE%/Downloads/polder-<release>-windows-x86_64/ and some slack), so no path
#: inside a Windows bundle may be longer than the rest.
WINDOWS_MAX_PATH = 260
WINDOWS_EXTRACT_PREFIX = 100
WINDOWS_MAX_RELATIVE = WINDOWS_MAX_PATH - 1 - WINDOWS_EXTRACT_PREFIX

#: The oldest time a ZIP entry can carry.
ZIP_EPOCH_MIN = 315532800  # 1980-01-01T00:00:00Z

# ---------------------------------------------------------------------------
# What never goes into a bundle
# ---------------------------------------------------------------------------

#: Folders that are never shipped, wherever they are.
FORBIDDEN_DIRS = frozenset(
    {
        ".git", ".hg", ".svn", ".venv", ".pnpm-store", ".mypy_cache", ".ruff_cache",
        ".pytest_cache", ".angular", ".claude", ".idea", ".vscode", ".cache", ".turbo",
    }
)  # fmt: skip
#: Top-level folders of a checkout that hold private data, models, or build state.
FORBIDDEN_TOP_DIRS = frozenset({"data", "models", "exports", "logs", "node_modules", "build"})
#: Agent folders with private data.
FORBIDDEN_AGENT_DIRS = frozenset({"data", "exports", "sample-data"})
#: Files that hold secrets or local configuration (lower case: compared without regard to case).
FORBIDDEN_NAMES = frozenset(
    {
        ".env", "admin-token", "token", ".npmrc", ".pypirc", ".netrc", ".git-credentials",
        "polder.yaml", "state.json", ".ds_store", "thumbs.db",
    }
)  # fmt: skip
#: Model weights, indices, databases, logs.
FORBIDDEN_SUFFIXES = (
    ".gguf", ".safetensors", ".faiss", ".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3",
    ".log", ".tsbuildinfo",
)  # fmt: skip
#: Forbidden outside the runtimes only: keys and certificates (certifi ships a CA bundle as
#: .pem) and pickles (an export of Polder's; joblib and numpy ship pickles as test data).
FORBIDDEN_PROJECT_SUFFIXES = (".pem", ".key", ".crt", ".p12", ".pfx", ".local.yaml", ".pkl")
#: Where third-party code lives in a bundle; the rest is Polder's own files.
THIRD_PARTY_ROOTS = (("runtime",), ("apps", "api", "node_modules"))


class BuildError(RuntimeError):
    """The bundle cannot be built; the message says why."""


class ChecksumMismatchError(BuildError):
    """A download's digest or size differs from its pin, or the pin lacks exactly one digest."""


def info(message: str) -> None:
    print(f"[build-bundle] {message}", flush=True)


def warn(message: str) -> None:
    print(f"[build-bundle] WARNING: {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Configuration (tools/bundle.yaml)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Pin:
    """One downloadable archive, pinned by size and SHA-256, or by SHA-512 (``sha512``, hex).

    When ``sha512`` is set it is the digest that counts (an npm tarball, pinned by the
    registry's ``dist.integrity``); a pin with neither or both digests is refused.
    """

    name: str
    url: str
    sha256: str
    size: int | None = None
    sha512: str = ""


@dataclass(frozen=True)
class RuntimeSpec:
    """A runtime that every target bundles: its version, license, and archive per target."""

    version: str
    license: str
    homepage: str
    license_files: tuple[str, ...]
    assets: Mapping[str, Pin]
    release: str = ""


@dataclass(frozen=True)
class Target:
    """One bundle: an operating system and CPU architecture."""

    key: str
    os: str
    arch: str
    llama_backends: tuple[str, ...]
    python_extras: tuple[str, ...]

    @property
    def is_windows(self) -> bool:
        return self.os == "win32"

    @property
    def llama_os(self) -> str:
        """The operating system in the vocabulary of tools/llama.yaml."""
        return {"win32": "windows", "darwin": "macos"}.get(self.os, self.os)


@dataclass(frozen=True)
class LlamaLicense:
    """llama.cpp's license, and the pinned LICENSE file the bundle adds to each build."""

    license: str
    homepage: str
    license_files: tuple[str, ...]
    #: Upstream's LICENSE at the tag of tools/llama.yaml (``version``), when pinned.
    license_pin: Pin | None = None
    license_version: str = ""


@dataclass(frozen=True)
class PnpmSpec:
    """The pnpm release that builds the apps (build only; it never ships in a bundle)."""

    #: Must equal ``packageManager`` in package.json (:func:`package_manager_pnpm`).
    version: str
    license: str
    homepage: str
    #: The npm tarball, pinned by its SHA-512 (``Pin.sha512``).
    pin: Pin


@dataclass(frozen=True)
class OcrSource:
    """One source archive the build compiles for Tesseract (``ocr.sources`` in bundle.yaml)."""

    name: str
    version: str
    license: str
    homepage: str
    #: The license text in the archive, relative to its top folder.
    license_file: str
    #: ``NAME=VALUE`` settings for CMake, the same on every target.
    options: tuple[str, ...]
    pin: Pin


@dataclass(frozen=True)
class OcrSpec:
    """Tesseract, the libraries linked into it, and its language data (ADR 0029)."""

    #: In build order (:data:`OCR_SOURCES`); Tesseract is the last one.
    sources: tuple[OcrSource, ...]
    macos_deployment_target: str
    data_version: str
    data_license: str
    data_homepage: str
    #: ``<language>.traineddata`` per language.
    languages: Mapping[str, Pin]

    @property
    def pins(self) -> list[Pin]:
        return [*(source.pin for source in self.sources), *self.languages.values()]


@dataclass(frozen=True)
class PruneScope:
    """What the build removes below one folder of the bundle (``prune`` in bundle.yaml).

    Every pattern is matched without regard to case. A folder that matches loses every file in
    it except the ones the ``keep`` patterns of :class:`PruneRules` name.
    """

    #: Folders by path relative to the scope's root; ``*`` stands for part of one path
    #: component, ``**`` for any number of components.
    dirs: tuple[str, ...] = ()
    #: Folders by name, at any depth.
    dir_names: tuple[str, ...] = ()
    #: File names (``fnmatch`` patterns), at any depth.
    files: tuple[str, ...] = ()

    def is_empty(self) -> bool:
        return not (self.dirs or self.dir_names or self.files)


@dataclass(frozen=True)
class PruneRules:
    """The ``prune`` block: files no bundle reads at run time, per folder of the bundle."""

    #: File names (``fnmatch`` patterns) that no rule removes: license and notice texts.
    keep: tuple[str, ...] = ()
    #: Below ``runtime/python`` (explicit folders of the standard library and the install).
    python: PruneScope = field(default_factory=PruneScope)
    #: Below the bundled Python's ``site-packages``.
    site_packages: PruneScope = field(default_factory=PruneScope)
    #: Below the gateway's ``node_modules``.
    node_modules: PruneScope = field(default_factory=PruneScope)
    #: Modules the build imports from the pruned Python (those that are installed).
    smoke_imports: tuple[str, ...] = ()
    #: ``node_modules`` files (path patterns) that may refer into a pruned folder: their own
    #: test helpers, which nothing loads at run time.
    ignore_references: tuple[str, ...] = ()


@dataclass(frozen=True)
class BundleConfig:
    """The parsed ``tools/bundle.yaml``."""

    allowed_hosts: frozenset[str]
    python: RuntimeSpec
    node: RuntimeSpec
    llama: LlamaLicense
    targets: Mapping[str, Target]
    pnpm: PnpmSpec
    ocr: OcrSpec
    prune: PruneRules = field(default_factory=PruneRules)


def _sha256(raw: object, where: str) -> str:
    value = str(raw or "").strip().lower()
    if not SHA256_RE.match(value):
        raise BuildError(
            f"{where}: sha256 must be 64 hex characters, not {raw!r}. A bundle takes no "
            "unpinned download: read the digest from the official release first."
        )
    return value


def _mapping(raw: object, where: str) -> Mapping[str, Any]:
    if not isinstance(raw, Mapping):
        raise BuildError(f"{where} must be a mapping")
    return raw


def _strings(raw: object, where: str) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or not all(isinstance(item, str) and item for item in raw):
        raise BuildError(f"{where} must be a list of strings")
    return tuple(raw)


def check_url(url: str, allowed_hosts: Iterable[str]) -> None:
    """Refuse anything but HTTPS to an allowed host."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in set(allowed_hosts):
        hosts = ", ".join(sorted(allowed_hosts))
        raise BuildError(f"refusing to download {url}: only https from {hosts} is allowed")


def _plain_name(entry: Mapping[str, Any], where: str) -> str:
    name = str(entry.get("name") or "").strip()
    if not name or "/" in name or "\\" in name or name in (".", ".."):
        raise BuildError(f"{where}: `name` must be a plain file name")
    return name


def _size(entry: Mapping[str, Any], where: str) -> int | None:
    size = entry.get("size")
    if size is not None and (isinstance(size, bool) or not isinstance(size, int) or size < 1):
        raise BuildError(f"{where}: `size` must be a positive integer")
    return size


def _pin_of(
    entry: Mapping[str, Any], name: str, url: str, where: str, allowed: frozenset[str]
) -> Pin:
    check_url(url, allowed)
    size = _size(entry, where)
    return Pin(name=name, url=url, sha256=_sha256(entry.get("sha256"), where), size=size)


def _sha512_integrity(raw: object, where: str) -> str:
    """The hex SHA-512 of npm's ``dist.integrity`` (``sha512-<base64>``); refuses anything else."""
    value = str(raw or "").strip()
    problem = f"{where}: `integrity` must be npm's sha512-<base64> dist.integrity, not {raw!r}"
    if not SRI_SHA512_RE.match(value):
        raise BuildError(
            f"{problem}. A bundle takes no unpinned download: read it from the registry first."
        )
    try:
        digest = base64.b64decode(value.removeprefix("sha512-"), validate=True)
    except binascii.Error as exc:
        raise BuildError(f"{problem} ({exc})") from exc
    if len(digest) != hashlib.sha512().digest_size:
        raise BuildError(f"{problem} (it decodes to {len(digest)} bytes, not 64)")
    return digest.hex()


def _pnpm(raw: object, where: str, allowed: frozenset[str]) -> PnpmSpec:
    if raw is None:
        raise BuildError(
            f"{where}: the block is required: the build runs that pinned pnpm with the bundled "
            "Node.js"
        )
    block = _mapping(raw, where)
    version = str(block.get("version") or "").strip()
    template = str(block.get("url_template") or "").strip()
    if not version or not template:
        raise BuildError(f"{where}: `version` and `url_template` are required")
    name = _plain_name(block, where)
    if name != f"pnpm-{version}.tgz":
        raise BuildError(
            f"{where}: `name` must be pnpm-{version}.tgz (the tarball of `version`), not {name!r}"
        )
    try:
        url = template.format(version=version, name=urllib.parse.quote(name, safe=""))
    except (KeyError, IndexError, ValueError) as exc:
        raise BuildError(f"{where}: `url_template` may use only {{version}} and {{name}}") from exc
    check_url(url, allowed)
    pin = Pin(
        name=name,
        url=url,
        sha256="",
        size=_size(block, where),
        sha512=_sha512_integrity(block.get("integrity"), where),
    )
    return PnpmSpec(
        version=version,
        license=str(block.get("license") or "").strip(),
        homepage=str(block.get("homepage") or "").strip(),
        pin=pin,
    )


def _llama_license(raw: object, where: str, allowed: frozenset[str]) -> LlamaLicense:
    block = _mapping(raw or {}, where)
    pin, version = None, ""
    if block.get("license_file") is not None:
        entry = _mapping(block["license_file"], f"{where}.license_file")
        version = str(entry.get("version") or "").strip()
        url = str(entry.get("url") or "").strip()
        if not version or not url:
            raise BuildError(f"{where}.license_file: `version` and `url` are required")
        name = _plain_name(entry, f"{where}.license_file")
        pin = _pin_of(entry, name, url, f"{where}.license_file", allowed)
    return LlamaLicense(
        license=str(block.get("license") or "").strip(),
        homepage=str(block.get("homepage") or "").strip(),
        license_files=_strings(block.get("license_files"), f"{where}.license_files"),
        license_pin=pin,
        license_version=version,
    )


def _runtime(raw: object, where: str, allowed: frozenset[str]) -> RuntimeSpec:
    block = _mapping(raw, where)
    version = str(block.get("version") or "").strip()
    template = str(block.get("url_template") or "").strip()
    if not version or not template:
        raise BuildError(f"{where}: `version` and `url_template` are required")
    release = str(block.get("release") or "").strip()
    assets: dict[str, Pin] = {}
    for key, item in _mapping(block.get("assets"), f"{where}.assets").items():
        entry = _mapping(item, f"{where}.assets.{key}")
        name = _plain_name(entry, f"{where}.assets.{key}")
        url = template.format(
            version=version, release=release, name=urllib.parse.quote(name, safe="")
        )
        assets[str(key)] = _pin_of(entry, name, url, f"{where}.assets.{key}", allowed)
    return RuntimeSpec(
        version=version,
        license=str(block.get("license") or "").strip(),
        homepage=str(block.get("homepage") or "").strip(),
        license_files=_strings(block.get("license_files"), f"{where}.license_files"),
        assets=assets,
        release=release,
    )


def _commit_url(block: Mapping[str, Any], template: object, where: str, name: str = "") -> str:
    """A download URL at a commit: a branch or a tag can move, so neither is accepted."""
    repository = str(block.get("repository") or "").strip()
    commit = str(block.get("commit") or "").strip()
    if not re.fullmatch(r"[\w.-]+/[\w.-]+", repository):
        raise BuildError(f"{where}: `repository` must be <owner>/<name>, not {repository!r}")
    if not GIT_COMMIT_RE.match(commit):
        raise BuildError(f"{where}: `commit` must be a full commit id (40 hex), not {commit!r}")
    text = str(template or "").strip()
    if "{commit}" not in text:
        raise BuildError(f"{where}: the URL template must contain {{commit}}")
    try:
        return text.format(repository=repository, commit=commit, name=name)
    except (KeyError, IndexError, ValueError) as exc:
        raise BuildError(f"{where}: the URL template has an unknown field") from exc


def _required_text(block: Mapping[str, Any], where: str, *keys: str) -> dict[str, str]:
    found = {key: str(block.get(key) or "").strip() for key in keys}
    missing = [f"`{key}`" for key, value in found.items() if not value]
    if missing:
        raise BuildError(f"{where}: {', '.join(missing)} required")
    return found


def _ocr(raw: object, where: str, allowed: frozenset[str]) -> OcrSpec:
    if raw is None:
        raise BuildError(f"{where}: the block is required: every bundle reads scans (ADR 0029)")
    block = _mapping(raw, where)
    entries = _mapping(block.get("sources"), f"{where}.sources")
    if tuple(entries) != OCR_SOURCES:
        raise BuildError(f"{where}.sources must list {', '.join(OCR_SOURCES)}, in that order")
    sources = []
    for name, item in entries.items():
        at = f"{where}.sources.{name}"
        entry = _mapping(item, at)
        text = _required_text(entry, at, "version", "license", "homepage", "license_file")
        options = _strings(entry.get("options"), f"{at}.options")
        bad = [option for option in options if not CMAKE_OPTION_RE.match(option)]
        if bad:
            raise BuildError(f"{at}.options: {bad[0]!r} is not NAME=VALUE")
        url = _commit_url(entry, block.get("archive_url_template"), at)
        pin = _pin_of(entry, f"{name}-{text['version']}.tar.gz", url, at, allowed)
        sources.append(OcrSource(name=name, options=options, pin=pin, **text))
    at = f"{where}.language_data"
    data = _mapping(block.get("language_data"), at)
    text = _required_text(data, at, "version", "license", "homepage")
    languages = {}
    for language, item in _mapping(data.get("files"), f"{at}.files").items():
        if not re.fullmatch(r"[a-z]{3}(?:_[a-z]+)*", str(language)):
            raise BuildError(f"{at}.files: {language!r} is not a Tesseract language code")
        name = f"{language}.traineddata"
        entry = _mapping(item, f"{at}.files.{language}")
        url = _commit_url(data, data.get("url_template"), at, name)
        pin_name = f"tessdata-{text['version']}-{name}"
        languages[str(language)] = _pin_of(entry, pin_name, url, f"{at}.files.{language}", allowed)
    if not languages:
        raise BuildError(f"{at}.files: list at least one language")
    macos = _required_text(block, where, "macos_deployment_target")["macos_deployment_target"]
    if not re.fullmatch(r"\d+\.\d+", macos):
        raise BuildError(f'{where}: `macos_deployment_target` must be quoted, such as "13.3"')
    return OcrSpec(
        sources=tuple(sources),
        macos_deployment_target=macos,
        data_version=text["version"],
        data_license=text["license"],
        data_homepage=text["homepage"],
        languages=languages,
    )


def _patterns(raw: object, where: str, *, paths: bool = False) -> tuple[str, ...]:
    """A list of ``fnmatch`` patterns; ``paths`` allows ``/`` (a folder path, ``**`` included)."""
    patterns = _strings(raw, where)
    for pattern in patterns:
        parts = pattern.split("/")
        if "\\" in pattern:
            problem = "uses a backslash"
        elif len(parts) > 1 and not paths:
            problem = "is a name, not a path"
        elif not all(parts) or {".", ".."} & set(parts):
            problem = "is not a relative path"
        elif any("**" in part and part != "**" for part in parts):
            problem = "uses `**` inside a path component"
        else:
            continue
        raise BuildError(f"{where}: {pattern!r} {problem}")
    return patterns


def _prune_scope(raw: object, where: str) -> PruneScope:
    block = _mapping(raw or {}, where)
    unknown = sorted(set(block) - {"dirs", "dir_names", "files"})
    if unknown:
        raise BuildError(f"{where}: unknown keys {', '.join(map(str, unknown))}")
    return PruneScope(
        dirs=_patterns(block.get("dirs"), f"{where}.dirs", paths=True),
        dir_names=_patterns(block.get("dir_names"), f"{where}.dir_names"),
        files=_patterns(block.get("files"), f"{where}.files"),
    )


def _prune_rules(raw: object, where: str) -> PruneRules:
    block = _mapping(raw or {}, where)
    unknown = sorted(
        set(block)
        - {"keep", "python", "site_packages", "node_modules", "smoke_imports", "ignore_references"}
    )
    if unknown:
        raise BuildError(f"{where}: unknown keys {', '.join(map(str, unknown))}")
    rules = PruneRules(
        keep=_patterns(block.get("keep"), f"{where}.keep"),
        python=_prune_scope(block.get("python"), f"{where}.python"),
        site_packages=_prune_scope(block.get("site_packages"), f"{where}.site_packages"),
        node_modules=_prune_scope(block.get("node_modules"), f"{where}.node_modules"),
        smoke_imports=_strings(block.get("smoke_imports"), f"{where}.smoke_imports"),
        ignore_references=_patterns(
            block.get("ignore_references"), f"{where}.ignore_references", paths=True
        ),
    )
    scopes = (rules.python, rules.site_packages, rules.node_modules)
    if any(not scope.is_empty() for scope in scopes) and not rules.keep:
        raise BuildError(f"{where}: `keep` must name the license files that pruning never removes")
    return rules


def parse_config(raw: object, where: str = "bundle.yaml") -> BundleConfig:
    """Validate the contents of ``bundle.yaml``; raises :class:`BuildError`."""
    top = _mapping(raw, where)
    allowed = frozenset(_strings(top.get("allowed_hosts"), f"{where}: allowed_hosts"))
    if not allowed:
        raise BuildError(f"{where}: `allowed_hosts` must name at least one host")
    python = _runtime(top.get("python"), f"{where}: python", allowed)
    node = _runtime(top.get("node"), f"{where}: node", allowed)
    llama = _llama_license(top.get("llama_cpp"), f"{where}: llama_cpp", allowed)
    pnpm = _pnpm(top.get("pnpm"), f"{where}: pnpm", allowed)
    ocr = _ocr(top.get("ocr"), f"{where}: ocr", allowed)
    targets: dict[str, Target] = {}
    for key, item in _mapping(top.get("targets"), f"{where}: targets").items():
        entry = _mapping(item, f"{where}: targets.{key}")
        target = Target(
            key=str(key),
            os=str(entry.get("os") or "").strip(),
            arch=str(entry.get("arch") or "").strip(),
            llama_backends=_strings(entry.get("llama_backends"), f"targets.{key}.llama_backends"),
            python_extras=_strings(entry.get("python_extras"), f"targets.{key}.python_extras"),
        )
        if target.os not in ("win32", "darwin", "linux") or target.arch not in ("x86_64", "arm64"):
            raise BuildError(f"{where}: targets.{key}: unknown os {target.os!r} or arch")
        if not target.llama_backends:
            raise BuildError(f"{where}: targets.{key}: name at least one llama backend")
        agpl = [extra for extra in target.python_extras if extra.endswith("-agpl")]
        if agpl:
            raise BuildError(
                f"{where}: targets.{key}: {', '.join(agpl)} would make the bundle AGPL; "
                "a bundle never installs an -agpl extra"
            )
        for runtime_name, runtime in (("python", python), ("node", node)):
            if key not in runtime.assets:
                raise BuildError(f"{where}: {runtime_name} has no asset for target {key}")
        targets[str(key)] = target
    if not targets:
        raise BuildError(f"{where}: no `targets` listed")
    prune = _prune_rules(top.get("prune"), f"{where}: prune")
    return BundleConfig(allowed, python, node, llama, targets, pnpm, ocr, prune)


def load_config(path: Path = DEFAULT_CONFIG) -> BundleConfig:
    """Read and validate ``bundle.yaml``."""
    import yaml

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise BuildError(f"cannot read {path}: {exc}") from exc
    return parse_config(raw, path.name)


def host_target() -> str:
    """This machine's target key (``windows-x86_64``, ``macos-arm64``, ...)."""
    system = {"win32": "windows", "darwin": "macos"}.get(sys.platform, sys.platform)
    if system.startswith("linux"):
        system = "linux"
    machine = platform.machine().lower()
    arch = {"amd64": "x86_64", "x64": "x86_64", "aarch64": "arm64"}.get(machine, machine)
    return f"{system}-{arch}"


# ---------------------------------------------------------------------------
# Downloads, verified before use
# ---------------------------------------------------------------------------


def _hash_file(path: Path, algorithm: str) -> str:
    digest = hashlib.new(algorithm)
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def sha256_file(path: Path) -> str:
    return _hash_file(path, "sha256")


def sha512_file(path: Path) -> str:
    return _hash_file(path, "sha512")


def pin_algorithm(pin: Pin) -> str:
    """The digest a pin is checked by, as it reads in a message (``SHA-512`` or ``SHA-256``)."""
    return "SHA-512" if pin.sha512 else "SHA-256"


def check_pin_digest(pin: Pin) -> None:
    """Refuse a pin without a digest, or with both a SHA-256 and a SHA-512 (fail closed)."""
    if not pin.sha256 and not pin.sha512:
        raise ChecksumMismatchError(
            f"{pin.name} has no SHA-256 or SHA-512 pin: refusing to use an unpinned file"
        )
    if pin.sha256 and pin.sha512:
        raise ChecksumMismatchError(
            f"{pin.name} is pinned by both a SHA-256 and a SHA-512: pin exactly one digest"
        )


def verify_file(path: Path, pin: Pin) -> str:
    """Check ``path`` against ``pin``; returns the digest. Raises on any difference.

    A pin carries exactly one digest, SHA-256 or SHA-512 (:func:`check_pin_digest`).
    """
    check_pin_digest(pin)
    size = path.stat().st_size
    if pin.size is not None and size != pin.size:
        raise ChecksumMismatchError(
            f"{path.name} is {size} bytes, the pin says {pin.size}: refusing to use it"
        )
    if pin.sha512:
        expected, actual = pin.sha512, sha512_file(path)
    else:
        expected, actual = pin.sha256, sha256_file(path)
    if actual != expected:
        raise ChecksumMismatchError(
            f"{pin_algorithm(pin)} mismatch for {path.name}: expected {expected}, got {actual}. "
            "Refusing to use a tampered or different file."
        )
    return actual


def download(url: str, dest: Path, allowed_hosts: Iterable[str]) -> None:
    """Stream ``url`` to ``dest`` (through ``dest.part``, so a broken download leaves no file)."""
    check_url(url, allowed_hosts)
    dest.parent.mkdir(parents=True, exist_ok=True)
    partial = dest.with_name(dest.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": "polder-build-bundle"})
    try:
        with urllib.request.urlopen(request, timeout=60) as response, partial.open("wb") as out:
            for chunk in iter(lambda: response.read(CHUNK), b""):
                out.write(chunk)
        partial.replace(dest)
    finally:
        partial.unlink(missing_ok=True)


Downloader = Callable[[str, Path, Iterable[str]], None]


def fetch(
    pin: Pin,
    cache: Path,
    allowed_hosts: Iterable[str],
    downloader: Downloader = download,
) -> Path:
    """The verified archive for ``pin``: from ``cache`` when it matches, else downloaded.

    A cached file that does not match is removed and downloaded again; a fresh download that
    does not match is removed and the build stops (fail closed). A pin without exactly one
    digest is refused before the cache or the network is touched.
    """
    check_pin_digest(pin)
    path = cache / pin.name
    algorithm = pin_algorithm(pin)
    if path.is_file():
        try:
            verify_file(path, pin)
            info(f"{pin.name}: cached, {algorithm} verified")
            return path
        except ChecksumMismatchError as exc:
            warn(f"{exc}; downloading it again")
            path.unlink()
    info(f"downloading {pin.url}")
    downloader(pin.url, path, allowed_hosts)
    try:
        digest = verify_file(path, pin)
    except ChecksumMismatchError:
        path.unlink(missing_ok=True)
        raise
    info(f"{pin.name}: {algorithm} verified against the pin ({digest})")
    return path


# ---------------------------------------------------------------------------
# tools/: what run-all, setup, and the launcher need
# ---------------------------------------------------------------------------

_TOOL_SCRIPT = re.compile(r"^[A-Za-z0-9_-]+\.py$")


def _references(source: str) -> set[str]:
    """Module names a script imports, and ``*.py`` file names it names in string literals."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found.update(alias.name.split(".")[0] + ".py" for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            found.add(node.module.split(".")[0] + ".py")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and _TOOL_SCRIPT.match(node.value)
        ):
            found.add(node.value)
    return found


def tools_closure(tools_dir: Path, entries: Sequence[str] = TOOLS_ENTRIES) -> list[str]:
    """The entry scripts plus every sibling script they import or load by file name.

    A sibling counts when ``tools/<name>.py`` exists: an ``import log_sink`` brings
    ``log_sink.py``, and a string such as ``"setup-llama.py"`` (a script loaded by path or
    run as a subprocess) brings that file. Followed transitively; sorted.
    """
    seen: set[str] = set()
    queue = list(entries)
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        path = tools_dir / name
        if not path.is_file():
            raise BuildError(f"tools/{name} is missing")
        seen.add(name)
        for ref in _references(path.read_text(encoding="utf-8")):
            if ref not in seen and (tools_dir / ref).is_file():
                queue.append(ref)
    return sorted(seen)


# ---------------------------------------------------------------------------
# The exclude list
# ---------------------------------------------------------------------------


def _third_party(parts: Sequence[str]) -> bool:
    return any(tuple(parts[: len(root)]) == root for root in THIRD_PARTY_ROOTS)


def _own_python_package(parts: Sequence[str]) -> bool:
    """A file of Polder's own packages inside the bundled Python (``site-packages/polder_*``)."""
    lowered = [part.lower() for part in parts]
    if "site-packages" not in lowered:
        return False
    index = lowered.index("site-packages")
    return index + 1 < len(parts) - 1 and lowered[index + 1].startswith(("polder_", "polder-"))


def forbidden_reason(relative: str) -> str | None:
    """Why the file at bundle-relative ``relative`` (``/``-separated) must not ship, or None.

    Names are compared without regard to case (Windows and macOS file systems ignore it).
    Third-party code (the runtimes, the gateway's node_modules) may ship certificates and
    pickles as package data; Polder's own files may not, its packages inside the bundled
    Python included.
    """
    parts = PurePosixPath(relative).parts
    if not parts:
        return None
    lowered_parts = [part.lower() for part in parts]
    lowered = lowered_parts[-1]
    own_package = _own_python_package(parts)
    third_party = _third_party(lowered_parts) and not own_package
    for part, low in zip(parts[:-1], lowered_parts[:-1], strict=True):
        if low in FORBIDDEN_DIRS:
            return f"inside a {part} folder"
    if len(parts) > 1 and lowered_parts[0] in FORBIDDEN_TOP_DIRS:
        return f"inside the top-level {parts[0]}/ folder (data, models, or build state)"
    if len(parts) > 3 and lowered_parts[0] == "agents" and lowered_parts[2] in FORBIDDEN_AGENT_DIRS:
        return f"inside agents/{parts[1]}/{parts[2]}/ (agent data)"
    if lowered in FORBIDDEN_NAMES or (lowered.startswith(".env.") and lowered != ".env.example"):
        return "a secret or local configuration file"
    if lowered.endswith(FORBIDDEN_SUFFIXES):
        return "model weights, an index, a database, or a log"
    if not third_party:
        # The bytecode the build compiles for Polder's packages is wanted; anywhere else a
        # .pyc is a cache of the build machine.
        pyc = "__pycache__" in lowered_parts[:-1] or lowered.endswith((".pyc", ".pyo"))
        if pyc and not own_package:
            return "a Python cache of the build machine"
        if lowered.endswith(FORBIDDEN_PROJECT_SUFFIXES):
            return "a key, certificate, pickle, or local configuration"
        shipped = len(parts) == 3 and (
            lowered.endswith(AGENT_EXAMPLE_SUFFIX) or lowered == AGENT_MANIFEST_NAME
        )
        if lowered_parts[0] == "agents" and not shipped:
            return "agent files other than its agent.yaml and *.example.yaml (local configuration)"
    return None


def walk_tree(root: Path) -> Iterator[tuple[str, Path]]:
    """Every file and symlink under ``root`` as (``/``-separated relative path, path); sorted."""
    found: list[tuple[str, Path]] = []
    for directory, dirs, files in os.walk(root):
        base = Path(directory)
        keep = []
        for name in dirs:
            path = base / name
            if path.is_symlink():
                files.append(name)  # a link to a folder ships as a link
            else:
                keep.append(name)
        dirs[:] = sorted(keep)
        for name in files:
            path = base / name
            found.append((path.relative_to(root).as_posix(), path))
    yield from sorted(found)


def verify_tree(root: Path) -> list[str]:
    """Everything in the bundle folder the exclude list forbids, as ``path: reason`` lines."""
    problems = []
    for relative, _path in walk_tree(root):
        reason = forbidden_reason(relative)
        if reason:
            problems.append(f"{relative}: {reason}")
    return problems


def long_paths(root: Path, limit: int = WINDOWS_MAX_RELATIVE) -> list[str]:
    """Paths in the bundle longer than ``limit`` characters (``/`` and ``\\`` count the same)."""
    return [relative for relative, _path in walk_tree(root) if len(relative) > limit]


# ---------------------------------------------------------------------------
# Copying files into the bundle
# ---------------------------------------------------------------------------


def _remove_readonly(func: Callable[..., Any], path: str, _exc: BaseException) -> None:
    os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
    func(path)


def remove_tree(path: Path) -> None:
    """``shutil.rmtree`` that also removes read-only files (Windows)."""
    if path.is_symlink() or path.is_file():
        path.unlink()
    elif path.exists():
        shutil.rmtree(path, onexc=_remove_readonly)


def copy_file(src: Path, dest: Path, *, keep_mtime: bool = False) -> None:
    """Copy a file's bytes (never a hard link into a package store) and its exec bits.

    ``keep_mtime`` also gives the copy the source's modification time (symlinks excepted).
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    if src.is_symlink():
        dest.symlink_to(os.readlink(src))
        return
    shutil.copyfile(src, dest)
    if os.name != "nt":
        mode = src.stat().st_mode
        dest.chmod(0o755 if mode & 0o111 else 0o644)
    if keep_mtime:
        stat_result = src.stat()
        os.utime(dest, ns=(stat_result.st_atime_ns, stat_result.st_mtime_ns))


def copy_tree(
    src: Path,
    dest: Path,
    *,
    skip: Callable[[str], bool] = lambda _relative: False,
    keep_mtime: bool = False,
) -> int:
    """Copy every file under ``src`` whose relative path ``skip`` does not reject."""
    count = 0
    for relative, path in walk_tree(src):
        if skip(relative):
            continue
        copy_file(path, dest / relative, keep_mtime=keep_mtime)
        count += 1
    return count


# ---------------------------------------------------------------------------
# Pruning: fewer, needed files (issue #305)
# ---------------------------------------------------------------------------


def path_matches(relative: str, pattern: str) -> bool:
    """Whether the ``/``-separated ``relative`` path matches ``pattern`` (case-insensitive).

    ``*`` and ``?`` stay inside one path component, a component ``**`` stands for any number of
    components (none included), and the pattern must cover the whole path.
    """

    def walk(parts: Sequence[str], patterns: Sequence[str]) -> bool:
        if not patterns:
            return not parts
        if patterns[0] == "**":
            return any(walk(parts[start:], patterns[1:]) for start in range(len(parts) + 1))
        return (
            bool(parts)
            and fnmatch.fnmatchcase(parts[0], patterns[0])
            and walk(parts[1:], patterns[1:])
        )

    return walk(relative.lower().split("/"), pattern.lower().split("/"))


def _name_matches(name: str, patterns: Iterable[str]) -> bool:
    lowered = name.lower()
    return any(fnmatch.fnmatchcase(lowered, pattern.lower()) for pattern in patterns)


@dataclass
class PruneReport:
    """What one :func:`prune_tree` call removed."""

    files: int = 0
    size: int = 0
    #: The folders a rule matched, relative to the pruned root (license files may remain in them).
    folders: list[str] = field(default_factory=list)

    def add(self, other: PruneReport) -> None:
        self.files += other.files
        self.size += other.size
        self.folders.extend(other.folders)

    def describe(self) -> str:
        return f"{self.files} files, {self.size / 1_000_000:.1f} MB"


def _unlink(path: Path) -> int:
    """Remove a file or link (read-only ones too, as on Windows); returns its size in bytes."""
    size = 0 if path.is_symlink() else path.stat().st_size
    try:
        path.unlink()
    except PermissionError:
        os.chmod(path, stat.S_IWRITE | stat.S_IREAD)
        path.unlink()
    return size


def prune_tree(
    root: Path,
    scope: PruneScope,
    keep: Sequence[str],
    *,
    protect: Callable[[str], bool] = lambda _relative: False,
) -> PruneReport:
    """Remove from ``root`` what ``scope`` names, except files whose name matches ``keep``.

    A matching folder is emptied of everything but the files ``keep`` names (license and
    notice texts must stay, wherever they are), and removed when nothing is left. Symbolic
    links are removed, never followed. ``protect`` takes the path of a folder relative to
    ``root`` and returns True for one that is left alone completely (package metadata, Polder's
    own packages).
    """
    report = PruneReport()
    if not root.is_dir() or scope.is_empty():
        return report

    def drop(directory: Path) -> None:
        for current, dirs, files in os.walk(directory, topdown=False):
            base = Path(current)
            linked = [name for name in dirs if (base / name).is_symlink()]
            for name in [*files, *linked]:
                if not _name_matches(name, keep):
                    report.size += _unlink(base / name)
                    report.files += 1
            for name in dirs:
                with contextlib.suppress(OSError):
                    (base / name).rmdir()  # only when nothing is left in it
        with contextlib.suppress(OSError):
            directory.rmdir()

    for current, dirs, files in os.walk(root):
        base = Path(current)
        here = base.relative_to(root).as_posix()
        descend = []
        for name in sorted(dirs):
            path = base / name
            relative = name if here == "." else f"{here}/{name}"
            if path.is_symlink() or protect(relative):
                continue
            if _name_matches(name, scope.dir_names) or any(
                path_matches(relative, pattern) for pattern in scope.dirs
            ):
                report.folders.append(relative)
                drop(path)
            else:
                descend.append(name)
        dirs[:] = descend
        for name in files:
            if _name_matches(name, scope.files) and not _name_matches(name, keep):
                report.size += _unlink(base / name)
                report.files += 1
    return report


def site_packages_protected(relative: str) -> bool:
    """Folders of ``site-packages`` that pruning never enters: metadata and Polder's packages.

    ``importlib.metadata`` (and so THIRD-PARTY-LICENSES.md) reads ``*.dist-info``, and every
    license text a wheel ships sits in it.
    """
    parts = relative.lower().split("/")
    return parts[-1].endswith((".dist-info", ".egg-info")) or (
        len(parts) == 1 and parts[0].startswith(("polder_", "polder-"))
    )


def node_modules_protected(relative: str) -> bool:
    """Folders of ``node_modules`` that pruning never enters: Polder's own ``@polder-ai`` scope."""
    return relative.lower().split("/")[0] == SHARED_TYPES_PACKAGE.split("/")[0]


#: Relative module references in JavaScript: ``require("./x")``, ``import "./x"``,
#: ``from "../x"``, ``import("./x")``.
_JS_RELATIVE = re.compile(
    r"""(?:require\s*\(|\bimport\s*\(?|\bfrom)\s*(['"])(\.{1,2}/[^'"\n]*)\1"""
)
_JS_SUFFIXES = (".js", ".cjs", ".mjs")


def pruned_references(root: Path, folders: Iterable[str], ignore: Sequence[str] = ()) -> list[str]:
    """JavaScript files below ``root`` that refer, by a relative path, into a pruned folder.

    ``folders`` are paths relative to ``root`` (:attr:`PruneReport.folders`). A bundle that
    kept such a file would fail when Node.js reaches the reference, so the build refuses it.
    Files that match a pattern of ``ignore`` (paths relative to ``root``) are not checked.
    Returns ``file -> reference`` lines.
    """
    gone = [Path(os.path.normpath(root / folder)).as_posix().lower() for folder in folders]
    if not gone:
        return []
    found = []
    for relative, path in walk_tree(root):
        if not relative.lower().endswith(_JS_SUFFIXES) or path.is_symlink():
            continue
        if any(path_matches(relative, pattern) for pattern in ignore):
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for match in _JS_RELATIVE.finditer(text):
            target = Path(os.path.normpath(path.parent / match.group(2))).as_posix().lower()
            if any(target == folder or target.startswith(folder + "/") for folder in gone):
                found.append(f"{relative} -> {match.group(2)}")
    return found


@dataclass(frozen=True)
class ManifestEntry:
    """One project file: where it comes from and where it goes in the bundle."""

    source: Path
    dest: str


def launcher_for(target: Target) -> str:
    """The double-click starter of a target (repository-relative)."""
    return LAUNCHERS.get(target.os, POSIX_LAUNCHER)


def executables_for(target: Target) -> tuple[str, ...]:
    """Files the build itself adds that must be executable in a target's bundle (bundle-relative):
    Polder's own, and the Tesseract it compiled."""
    if target.is_windows:
        return ()
    files = (PurePosixPath(launcher_for(target)).name, f"{TESSERACT_DIR}/tesseract")
    if target.os != "darwin":
        return files
    return (*files, f"{PurePosixPath(MACOS_APP).name}/{MACOS_APP_EXECUTABLE}")


_APP_VERSION_RE = re.compile(r"\d+(?:\.\d+){0,2}")
#: What may follow the numeric version: a pre-release (``b4``, ``-beta.4``, ``.rc1``, ``a2``,
#: ``.dev3``; PEP 440 and SemVer spellings), optionally with a ``+local`` part.
_APP_PRERELEASE_RE = re.compile(
    r"[-._]?(?P<stage>dev|alpha|a|beta|b|preview|pre|rc|c)[-._]?(?P<number>\d*)", re.IGNORECASE
)
#: Pre-release stage to its place in the build number: ``dev < alpha < beta < rc < final``.
_APP_STAGE_RANK = {"dev": 0, "alpha": 1, "beta": 2, "rc": 3}
_APP_STAGE_ALIASES = {"a": "alpha", "b": "beta", "preview": "rc", "pre": "rc", "c": "rc"}
_APP_FINAL_RANK = 9
#: The build number of one patch level holds this many numbers, in steps of ``_APP_STAGE_STEP``
#: per stage, so a stage numbers its pre-releases 0 to 99.
_APP_PATCH_STEP = 1000
_APP_STAGE_STEP = 100


def _app_version_parts(release: str) -> tuple[list[int], str]:
    """The ``[major, minor, patch]`` of a release name, and what follows them."""
    match = _APP_VERSION_RE.match(release)
    if match is None:
        raise BuildError(f"the release name {release!r} does not start with a numeric version")
    numbers = [int(part) for part in match.group().split(".")]
    return numbers + [0] * (3 - len(numbers)), release[match.end() :].split("+", 1)[0]


def app_version(release: str) -> str:
    """The numeric dotted version Apple requires of a bundle, from a release name.

    ``0.1.0-beta.4``, ``0.1.0b4``, and ``0.1.0b4+4fee473`` all give ``0.1.0``; a name with fewer
    components is padded (``2`` gives ``2.0.0``). The pre-release part is dropped: Apple's
    version keys take digits and dots only. It is the ``CFBundleShortVersionString``; the
    betas of one release are told apart by ``app_build``.
    """
    return ".".join(str(part) for part in _app_version_parts(release)[0])


def app_build(release: str) -> str:
    """The ``CFBundleVersion`` of a release: a build number that rises with every release.

    Apple allows one to three period-separated non-negative integers, so the pre-release cannot
    be written into it. The build keeps ``major.minor`` and puts the rest into the last integer,
    ``patch * 1000 + stage * 100 + n``, with the stages ``dev`` 0, ``alpha`` 1, ``beta`` 2,
    ``rc`` 3, and a final release 9. Compared integer by integer, as Apple does, every dev build
    sorts before an alpha, an alpha before a beta, a beta before a release candidate, and a
    release candidate before the release, and the pre-releases of the next patch level sort after
    the release::

        0.1.0a2 -> 0.1.102    0.1.0b4 -> 0.1.204    0.1.0rc1 -> 0.1.301
        0.1.0   -> 0.1.900    0.1.1b1 -> 0.1.1201

    ``n`` is the number after the stage (0 when absent) and must be below 100. A ``+local`` part
    is ignored, and so is a ``.post`` or further numeric part of a final release.
    """
    (major, minor, patch), rest = _app_version_parts(release)
    if not rest or re.fullmatch(r"(?:\.(?:post)?\d+)+", rest, re.IGNORECASE):
        rank, number = _APP_FINAL_RANK, 0
    else:
        match = _APP_PRERELEASE_RE.fullmatch(rest)
        if match is None:
            raise BuildError(f"the release name {release!r} has an unknown pre-release part")
        stage = match["stage"].lower()
        rank = _APP_STAGE_RANK[_APP_STAGE_ALIASES.get(stage, stage)]
        number = int(match["number"] or 0)
        if number >= _APP_STAGE_STEP:
            raise BuildError(f"the pre-release number of {release!r} must be below 100")
    return f"{major}.{minor}.{patch * _APP_PATCH_STEP + rank * _APP_STAGE_STEP + number}"


def stamp_app_version(plist: Path, release: str) -> None:
    """Set ``CFBundleShortVersionString`` and ``CFBundleVersion`` of an Info.plist copy."""
    data = plistlib.loads(plist.read_bytes())
    data["CFBundleShortVersionString"] = app_version(release)
    data["CFBundleVersion"] = app_build(release)
    plist.write_bytes(plistlib.dumps(data))


def launcher_allowlist(script: str) -> frozenset[str]:
    """The names ``only_bundle_files`` in Polder.command accepts at the top of its folder.

    That is the ``case $name in`` whose patterns start on the next line; the one-line ``case``
    statements before it handle Finder and AppleDouble files.
    """
    parts = script.split("only_bundle_files() {\n", 1)
    if len(parts) != 2:
        raise BuildError("Polder.command has no only_bundle_files function")
    body = parts[1].split("\n}\n", 1)[0]
    match = re.search(r"case \$name in\n(.*?)\)\s*;;", body, re.S)
    if match is None:
        raise BuildError("no `case $name in` list in only_bundle_files of Polder.command")
    names = frozenset(n.strip() for n in match.group(1).replace("\\\n", " ").split("|"))
    # Plain file names only: no pattern, and nothing of another arm the lazy match ran into.
    if not all(re.fullmatch(r"[A-Za-z0-9._-]+", n) for n in names):
        raise BuildError(f"only_bundle_files must list plain names: {sorted(names)}")
    return names


def git_tracked(root: Path) -> set[str] | None:
    """The files git tracks in ``root`` (``/``-separated), or None outside a git checkout."""
    git = shutil.which("git")
    if git is None or not (root / ".git").exists():
        return None
    result = subprocess.run([git, "ls-files", "-z"], cwd=root, capture_output=True, check=False)
    if result.returncode != 0:
        return None
    return {name for name in result.stdout.decode("utf-8").split("\0") if name}


#: ``project_manifest`` asks git which files are tracked unless told otherwise.
_ASK_GIT: Any = object()


def project_manifest(
    root: Path, target: Target, tracked: set[str] | None = _ASK_GIT
) -> list[ManifestEntry]:
    """Polder's own files in a bundle: launcher (and on macOS Polder.app), tools, profiles,
    examples, configs, licenses.

    Sorted by destination. Only files git tracks ship (``tracked``, default: asked from git),
    so nothing a developer left in ``examples/corpus/`` or ``profiles/`` can end up in a
    bundle; outside a git checkout every file counts, with a warning. A file the exclude list
    forbids is left out too (an agent's local ``config.yaml``). A required file that is
    missing or untracked is an error.
    """
    if tracked is _ASK_GIT:
        tracked = git_tracked(root)
        if tracked is None:
            warn(f"{root} is not a git checkout: every file in the copied folders ships")
    entries: dict[str, Path] = {}

    def add(source: Path, dest: str, *, required: bool = True) -> None:
        relative = source.relative_to(root).as_posix()
        if not source.is_file():
            raise BuildError(f"{relative} is missing")
        if tracked is not None and relative not in tracked:
            if required:
                raise BuildError(f"{relative} is not tracked by git; a bundle ships only those")
            return
        if forbidden_reason(dest) is None:
            entries[dest] = source

    launcher = root / launcher_for(target)
    add(launcher, launcher.name)
    if target.is_windows:
        add(root / WINDOWS_ICON, Path(WINDOWS_ICON).name)
    if target.os == "darwin":
        for name in MACOS_APP_FILES:
            add(root / MACOS_APP / name, f"{PurePosixPath(MACOS_APP).name}/{name}")
    for name in PROJECT_FILES:
        add(root / name, name)
    tools = root / "tools"
    for name in tools_closure(tools):
        add(tools / name, f"tools/{name}")
    for name in TOOLS_DATA:
        add(tools / name, f"tools/{name}")
    for pattern in TOOLS_DATA_GLOBS:
        for path in sorted(tools.glob(pattern)):
            add(path, f"tools/{path.name}", required=False)
    for tree in PROJECT_TREES:
        base = root / tree
        if not base.is_dir():
            raise BuildError(f"{tree}/ is missing")
        for relative, path in walk_tree(base):
            add(path, f"{tree}/{relative}", required=False)
    agent_files = [
        *(root / "agents").glob(f"*/*{AGENT_EXAMPLE_SUFFIX}"),
        *(root / "agents").glob(f"*/{AGENT_MANIFEST_NAME}"),
    ]
    for agent_file in sorted(set(agent_files)):
        add(agent_file, f"agents/{agent_file.parent.name}/{agent_file.name}", required=False)
    return [ManifestEntry(source, dest) for dest, source in sorted(entries.items())]


# ---------------------------------------------------------------------------
# License texts of the libraries CPython links (deploy/bundle/licenses/cpython/)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LibraryLicense:
    """A library python-build-standalone links into CPython, and its license text in the repo."""

    name: str
    version: str
    license: str
    targets: tuple[str, ...]
    #: ``<library>-<version>/LICENSE``, relative to the manifest's folder.
    file: str
    source: str
    sha256: str


@dataclass(frozen=True)
class CPythonLicenses:
    """The parsed ``deploy/bundle/licenses/cpython/manifest.yaml``."""

    pbs_release: str
    cpython: str
    targets: tuple[str, ...]
    libraries: tuple[LibraryLicense, ...]

    def for_target(self, key: str) -> list[LibraryLicense]:
        return [library for library in self.libraries if key in library.targets]


def parse_cpython_licenses(raw: object, where: str = "manifest.yaml") -> CPythonLicenses:
    """Validate the license manifest; raises :class:`BuildError`."""
    top = _mapping(raw, where)
    targets = _strings(top.get("targets"), f"{where}: targets")
    libraries = []
    for index, item in enumerate(top.get("libraries") or []):
        at = f"{where}: libraries[{index}]"
        entry = _mapping(item, at)
        file = str(entry.get("file") or "").strip()
        parts = PurePosixPath(file).parts
        if len(parts) != 2 or parts[1] != "LICENSE" or parts[0] in (".", "..") or "\\" in file:
            raise BuildError(f"{at}: `file` must be <library>-<version>/LICENSE, not {file!r}")
        library = LibraryLicense(
            name=str(entry.get("name") or "").strip(),
            version=str(entry.get("version") or "").strip(),
            license=str(entry.get("license") or "").strip(),
            targets=_strings(entry.get("targets"), f"{at}.targets"),
            file=file,
            source=str(entry.get("source") or "").strip(),
            sha256=_sha256(entry.get("sha256"), at),
        )
        if not (library.name and library.version and library.license and library.source):
            raise BuildError(f"{at}: `name`, `version`, `license`, and `source` are required")
        unknown = [key for key in library.targets if key not in targets]
        if not library.targets or unknown:
            raise BuildError(f"{at}: `targets` must name targets of the manifest, not {unknown}")
        libraries.append(library)
    for key in targets:
        if not any(key in library.targets for library in libraries):
            raise BuildError(f"{where}: no library is listed for target {key}")
    return CPythonLicenses(
        pbs_release=str(top.get("pbs_release") or "").strip(),
        cpython=str(top.get("cpython") or "").strip(),
        targets=targets,
        libraries=tuple(libraries),
    )


def load_cpython_licenses(path: Path = CPYTHON_LICENSES) -> CPythonLicenses:
    """Read and validate the license manifest."""
    import yaml

    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise BuildError(f"cannot read {path}: {exc}") from exc
    return parse_cpython_licenses(raw, path.name)


def cpython_license_problems(licenses: CPythonLicenses, base: Path) -> list[str]:
    """Texts of the manifest that are missing in ``base`` or differ from their ``sha256``."""
    problems = []
    for library in licenses.libraries:
        path = base / library.file
        if not path.is_file():
            problems.append(f"{library.file}: missing ({library.name} {library.version})")
        elif sha256_file(path) != library.sha256:
            problems.append(f"{library.file}: differs from its sha256 in the manifest")
    return problems


def checked_cpython_licenses(
    config: BundleConfig, target: Target, path: Path = CPYTHON_LICENSES
) -> list[LibraryLicense]:
    """The library licenses a target's bundle carries; refuses an incomplete or stale set."""
    licenses = load_cpython_licenses(path)
    if (licenses.pbs_release, licenses.cpython) != (config.python.release, config.python.version):
        raise BuildError(
            f"{path.name} covers python-build-standalone {licenses.pbs_release} with CPython "
            f"{licenses.cpython}, and bundle.yaml pins {config.python.release} with "
            f"{config.python.version}: collect the license texts for the new pin first"
        )
    if target.key not in licenses.targets:
        raise BuildError(
            f"{path.name} lists no license texts of CPython's libraries for {target.key}; "
            "collect them before building that target"
        )
    problems = cpython_license_problems(licenses, path.parent)
    if problems:
        raise BuildError(f"{path.name}: " + "; ".join(problems))
    return licenses.for_target(target.key)


# ---------------------------------------------------------------------------
# bundle.json and runtime/sources.json
# ---------------------------------------------------------------------------


def bundle_marker(release: str, target: Target) -> dict[str, Any]:
    """The ``bundle.json`` of a target (schema in ``polder_sdk.bundle``)."""
    return {
        "version": MARKER_SCHEMA,
        "release": release,
        "os": target.os,
        "arch": target.arch,
        "runtime": {
            "python": PYTHON_DIR,
            "node": NODE_DIR,
            "llama_cpp": LLAMA_DIR,
            "tesseract": TESSERACT_DIR,
        },
        "node_apps": {API_PACKAGE: {"dir": API_DIR, "main": API_MAIN}},
    }


def write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8", newline="\n")


def _present(bundle: Path, base: str, candidates: Iterable[str]) -> list[str]:
    return [f"{base}/{name}" for name in candidates if (bundle / base / name).exists()]


def ocr_components(bundle: Path, ocr: OcrSpec, compiler: str = "") -> list[dict[str, Any]]:
    """Tesseract, the libraries in it, and its language data, for ``runtime/sources.json``.

    ``compiler`` is what compiled them (``GNU 13.3.0``): unlike the other runtimes, the program is
    not a download with a published digest, so this is part of where it came from.
    """
    components = []
    for source in reversed(ocr.sources):  # the program first, then what is linked into it
        program = source.name == "tesseract"
        component: dict[str, Any] = {
            "name": "Tesseract" if program else f"{source.name} (linked into Tesseract)",
            "version": source.version,
            "license": source.license,
            "homepage": source.homepage,
            "path": TESSERACT_DIR,
            "license_files": _present(bundle, TESSERACT_DIR, [ocr_license_path(source)]),
            "source": source.pin.url,
            "sha256": source.pin.sha256,
        }
        if compiler:
            component["compiled_with"] = compiler
        components.append(component)
    # tessdata_fast has the same license text as Tesseract, byte for byte.
    text = _present(bundle, TESSERACT_DIR, [ocr_license_path(ocr.sources[-1])])
    for language, pin in ocr.languages.items():
        components.append(
            {
                "name": f"Tesseract language data ({language})",
                "version": ocr.data_version,
                "license": ocr.data_license,
                "homepage": ocr.data_homepage,
                "path": f"{TESSERACT_DIR}/tessdata/{language}.traineddata",
                "license_files": text,
                "source": pin.url,
                "sha256": pin.sha256,
            }
        )
    return components


def runtime_sources(
    bundle: Path,
    config: BundleConfig,
    target: Target,
    llama: Sequence[tuple[str, str, Pin]],
    libraries: Sequence[LibraryLicense] = (),
    build: Mapping[str, Any] | None = None,
    ocr_compiler: str = "",
) -> dict[str, Any]:
    """``runtime/sources.json``: where each bundled runtime came from, for the license file.

    ``llama`` holds (backend, install folder, pin) per bundled llama.cpp build, ``libraries``
    the libraries linked into CPython (their texts are in ``runtime/python/licenses/``),
    ``build`` what the bundle was built from (``commit``, ``dirty``), and ``ocr_compiler`` what
    compiled Tesseract.
    """
    python_pin = config.python.assets[target.key]
    node_pin = config.node.assets[target.key]
    components = [
        {
            "name": "CPython (python-build-standalone)",
            "version": f"{config.python.version} ({config.python.release})",
            "license": config.python.license,
            "homepage": config.python.homepage,
            "path": PYTHON_DIR,
            "license_files": _present(bundle, PYTHON_DIR, config.python.license_files),
            "source": python_pin.url,
            "sha256": python_pin.sha256,
        },
        {
            "name": "Node.js",
            "version": config.node.version,
            "license": config.node.license,
            "homepage": config.node.homepage,
            "path": NODE_DIR,
            "license_files": _present(bundle, NODE_DIR, config.node.license_files),
            "source": node_pin.url,
            "sha256": node_pin.sha256,
        },
    ]
    for backend, folder, pin in llama:
        base = f"{LLAMA_DIR}/{folder}"
        components.append(
            {
                "name": f"llama.cpp ({backend})",
                "version": folder.split("-", 1)[0],
                "license": config.llama.license,
                "homepage": config.llama.homepage,
                "path": base,
                "license_files": _present(bundle, base, config.llama.license_files),
                "source": pin.url,
                "sha256": pin.sha256,
            }
        )
    components.extend(ocr_components(bundle, config.ocr, ocr_compiler))
    linked = [
        {
            "name": library.name,
            "version": library.version,
            "license": library.license,
            "license_file": f"{CPYTHON_LICENSES_DIR}/{library.file}",
            "source": library.source,
        }
        for library in libraries
    ]
    sources: dict[str, Any] = {"version": 1, "target": target.key}
    if build is not None:
        sources["build"] = dict(build)
    sources["components"] = components
    sources["cpython_libraries"] = linked
    return sources


# ---------------------------------------------------------------------------
# The ZIP
# ---------------------------------------------------------------------------


def zip_timestamp(epoch: int) -> tuple[int, int, int, int, int, int]:
    """A ZIP date for ``epoch`` (UTC), never before 1980 (the oldest a ZIP can hold)."""
    moment = dt.datetime.fromtimestamp(max(epoch, ZIP_EPOCH_MIN), tz=dt.UTC)
    return (moment.year, moment.month, moment.day, moment.hour, moment.minute, moment.second)


def entry_mode(path: Path, relative: str, executables: Iterable[str] = ()) -> int:
    """``0o755`` for executables (on POSIX by their mode bits, else by ``executables``)."""
    if relative in set(executables):
        return 0o755
    if os.name != "nt" and path.stat().st_mode & 0o111:
        return 0o755
    return 0o644


def _inside(root: Path, link: Path, target: str) -> bool:
    if os.path.isabs(target):
        return False
    resolved = os.path.normpath(os.path.join(os.path.dirname(str(link)), target))
    return os.path.commonpath([str(root), resolved]) == str(root)


def write_zip(
    source: Path,
    archive: Path,
    *,
    epoch: int,
    executables: Iterable[str] = (),
) -> int:
    """Write ``source`` (its contents, not the folder) to ``archive``; returns the entry count.

    Deterministic: entries in byte order of their paths, one timestamp, fixed modes, no
    folder entries, Unix attributes (so ``unzip`` and macOS Archive Utility keep ``0o755``).
    Symlinks are stored as links (macOS) and must stay inside the bundle.
    """
    stamp = zip_timestamp(epoch)
    forced = set(executables)
    partial = archive.with_name(archive.name + ".part")
    archive.parent.mkdir(parents=True, exist_ok=True)
    count = 0
    root = source.resolve()
    try:
        with zipfile.ZipFile(partial, "w", zipfile.ZIP_DEFLATED, allowZip64=True) as zf:
            for relative, path in sorted(walk_tree(source), key=lambda e: e[0].encode()):
                info_ = zipfile.ZipInfo(relative, stamp)
                info_.create_system = 3  # Unix: external_attr carries the mode
                info_.compress_type = zipfile.ZIP_DEFLATED
                if path.is_symlink():
                    target = os.readlink(path)
                    if not _inside(root, root / relative, target):
                        raise BuildError(f"{relative} links outside the bundle ({target})")
                    info_.external_attr = (stat.S_IFLNK | 0o777) << 16
                    zf.writestr(info_, target.replace(os.sep, "/"))
                else:
                    mode = entry_mode(path, relative, forced)
                    info_.external_attr = (stat.S_IFREG | mode) << 16
                    size = path.stat().st_size
                    info_.file_size = size
                    with path.open("rb") as src, zf.open(info_, "w", force_zip64=True) as out:
                        shutil.copyfileobj(src, out, CHUNK)
                count += 1
        partial.replace(archive)
    finally:
        partial.unlink(missing_ok=True)
    return count


def write_checksum(archive: Path) -> Path:
    """``<archive>.sha256`` in ``sha256sum`` format (``<digest>  <name>``)."""
    digest = sha256_file(archive)
    checksum = archive.with_name(archive.name + ".sha256")
    checksum.write_text(f"{digest}  {archive.name}\n", encoding="utf-8", newline="\n")
    return checksum


def source_date_epoch(root: Path) -> int:
    """``SOURCE_DATE_EPOCH``, else the commit time of HEAD, else 1980."""
    configured = os.environ.get("SOURCE_DATE_EPOCH", "").strip()
    if configured:
        try:
            return int(configured)
        except ValueError as exc:
            raise BuildError(f"SOURCE_DATE_EPOCH must be an integer, not {configured!r}") from exc
    git = shutil.which("git")
    if git:
        result = subprocess.run(
            [git, "log", "-1", "--format=%ct"], cwd=root, capture_output=True, text=True
        )
        if result.returncode == 0 and result.stdout.strip().isdigit():
            return int(result.stdout.strip())
    return ZIP_EPOCH_MIN


# ---------------------------------------------------------------------------
# node_modules: only what production needs
# ---------------------------------------------------------------------------


def _read_manifest(directory: Path) -> dict[str, Any]:
    try:
        data = json.loads((directory / "package.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise BuildError(f"cannot read {directory / 'package.json'}: {exc}") from exc
    return data if isinstance(data, dict) else {}


def _resolve_package(base: Path, name: str, top: Path) -> Path | None:
    """Node's lookup: ``node_modules/<name>`` in ``base`` and each parent up to ``top``."""
    current = base
    while True:
        candidate = current / "node_modules" / Path(*name.split("/"))
        if (candidate / "package.json").is_file():
            return candidate
        if current == top or top not in current.parents:
            return None
        current = current.parent


def _wanted(manifest: Mapping[str, Any]) -> Iterator[tuple[str, bool]]:
    """(dependency, may be absent) pairs: dependencies, optional ones, and required peers.

    Optional peers are left out: a package that wants one finds it only when someone else
    installs it, and the app's own dependencies already do that for what it uses.
    """
    for name in manifest.get("dependencies") or {}:
        yield name, False
    for name in manifest.get("optionalDependencies") or {}:
        yield name, True
    peer_meta = manifest.get("peerDependenciesMeta") or {}
    for name in manifest.get("peerDependencies") or {}:
        if not (peer_meta.get(name) or {}).get("optional"):
            yield name, True


def production_packages(app: Path) -> set[Path]:
    """Every package folder under ``app/node_modules`` that the app needs at runtime.

    Starts at the app's ``dependencies`` and follows ``dependencies``,
    ``optionalDependencies``, and required peers with Node's lookup. Optional peers are not
    followed: they are there for tools (``typeorm`` and ``ts-node``), not for the app.

    Raises:
        BuildError: a required package is not installed.
    """
    keep: set[Path] = set()
    queue: list[tuple[Path, str, bool]] = [
        (app, name, optional) for name, optional in _wanted(_read_manifest(app))
    ]
    while queue:
        base, name, optional = queue.pop()
        found = _resolve_package(base, name, app)
        if found is None:
            if optional:
                continue
            raise BuildError(f"{name} (needed by {base.name}) is not in {app / 'node_modules'}")
        if found in keep:
            continue
        keep.add(found)
        queue.extend((found, dep, opt) for dep, opt in _wanted(_read_manifest(found)))
    return keep


def _package_dirs(node_modules: Path) -> Iterator[Path]:
    """Package folders directly in ``node_modules`` (``@scope/name`` included)."""
    if not node_modules.is_dir():
        return
    for entry in sorted(node_modules.iterdir()):
        if entry.name.startswith("."):
            continue
        if entry.name.startswith("@") and entry.is_dir():
            yield from sorted(child for child in entry.iterdir() if child.is_dir())
        elif entry.is_dir():
            yield entry


def prune_node_modules(app: Path) -> list[str]:
    """Remove what production does not need from ``app/node_modules``; returns what went.

    Also removes pnpm's state files and ``.bin`` folders (shims with paths of the build
    machine), and empty scope folders.
    """
    keep = production_packages(app)
    removed: list[str] = []

    def sweep(node_modules: Path) -> None:
        for entry in sorted(node_modules.iterdir()) if node_modules.is_dir() else []:
            if entry.name.startswith("."):
                remove_tree(entry)  # .bin, .pnpm, .modules.yaml, pnpm's state files
        for package in list(_package_dirs(node_modules)):
            if package in keep:
                sweep(package / "node_modules")
            elif not any(package in kept.parents for kept in keep):
                removed.append(package.relative_to(app).as_posix())
                remove_tree(package)
        for scope in sorted(node_modules.glob("@*")) if node_modules.is_dir() else []:
            if scope.is_dir() and not any(scope.iterdir()):
                scope.rmdir()

    sweep(app / "node_modules")
    return removed


def dev_only_dependencies(app: Path, manifest: Mapping[str, Any] | None = None) -> list[str]:
    """``devDependencies`` of the app that are no production dependency and still installed.

    ``manifest`` is the app's full ``package.json`` (default: the one in ``app``).
    """
    manifest = _read_manifest(app) if manifest is None else manifest
    production = set(manifest.get("dependencies") or {})
    return sorted(
        name
        for name in manifest.get("devDependencies") or {}
        if name not in production
        and (app / "node_modules" / Path(*name.split("/")) / "package.json").is_file()
    )


def compiled_shared_types(
    manifest: Mapping[str, Any], main: str = "dist/index.js"
) -> dict[str, Any]:
    """The shared-types ``package.json`` for a bundle: compiled JavaScript, no build tooling."""
    kept = {
        key: value
        for key, value in manifest.items()
        if key not in ("main", "types", "scripts", "devDependencies", "exports", "module")
    }
    return {**kept, "main": main}


#: What a bundled app keeps of its package.json: Node.js reads `type` and `main`; the rest
#: says what it is. Scripts and development dependencies belong to the checkout.
APP_MANIFEST_KEYS = ("name", "version", "private", "description", "license", "type", "main")


def bundled_app_manifest(manifest: Mapping[str, Any], app: Path) -> dict[str, Any]:
    """The ``package.json`` of a deployed app for a bundle.

    ``pnpm deploy`` writes a workspace dependency as ``file:`` plus the absolute path of the
    build machine's checkout; the bundle names the installed version instead.
    """
    kept: dict[str, Any] = {key: manifest[key] for key in APP_MANIFEST_KEYS if key in manifest}
    dependencies: dict[str, str] = {}
    for name, spec in (manifest.get("dependencies") or {}).items():
        text = str(spec)
        if text.startswith(("workspace:", "link:")) or "file:" in text:
            installed = app / "node_modules" / Path(*name.split("/"))
            text = str(_read_manifest(installed).get("version") or "*")
        dependencies[name] = text
    if dependencies:
        kept["dependencies"] = dependencies
    return kept


# ---------------------------------------------------------------------------
# Running the build tools
# ---------------------------------------------------------------------------


def run(
    command: Sequence[str],
    *,
    cwd: Path = REPO_ROOT,
    env: Mapping[str, str] | None = None,
    capture: bool = False,
) -> str:
    """Run a command (a ``.cmd`` shim through the shell on Windows); raise when it fails."""
    shell = os.name == "nt" and str(command[0]).lower().endswith((".cmd", ".bat"))
    info("$ " + " ".join(str(part) for part in command))
    result = subprocess.run(
        list(command),
        cwd=cwd,
        env=None if env is None else dict(env),
        shell=shell,
        stdout=subprocess.PIPE if capture else None,
    )
    if result.returncode != 0:
        raise BuildError(f"`{' '.join(str(p) for p in command)}` failed ({result.returncode})")
    return result.stdout.decode("utf-8") if capture else ""


def _uv() -> list[str]:
    configured = os.environ.get("POLDER_UV_BIN", "").strip()
    found = configured or shutil.which("uv")
    if not found:
        raise BuildError("uv is not on PATH (or POLDER_UV_BIN): install uv on the build machine")
    return [found]


def _cmake() -> str:
    found = shutil.which("cmake")
    if not found:
        raise BuildError("cmake is not on PATH: the build compiles Tesseract with it (ADR 0029)")
    return found


def python_executable(python_dir: Path, target: Target) -> Path:
    if target.is_windows:
        return python_dir / "python.exe"
    return python_dir / "bin" / "python3"


def python_scripts_dir(python_dir: Path, target: Target) -> Path:
    """Where an install into a python-build-standalone folder puts console-script launchers.

    The interpreter's sysconfig ``scripts`` path: ``Scripts`` next to ``python.exe`` on
    Windows, ``bin`` (the interpreter's own folder) elsewhere.
    """
    if target.is_windows:
        return python_dir / "Scripts"
    return python_dir / "bin"


def node_executable(node_dir: Path, target: Target) -> Path:
    if target.is_windows:
        return node_dir / "node.exe"
    return node_dir / "bin" / "node"


def package_manager_pnpm(root: Path) -> str:
    """The pnpm version ``packageManager`` of ``root/package.json`` names (``pnpm@<version>``).

    A ``+sha512.<hex>`` suffix (Corepack's hash) is dropped.
    """
    value = str(_read_manifest(root).get("packageManager") or "").strip()
    version = value.removeprefix("pnpm@").split("+", 1)[0].strip()
    if not value.startswith("pnpm@") or not version:
        raise BuildError(
            f"{root / 'package.json'}: `packageManager` must be pnpm@<version>, not {value!r}"
        )
    return version


#: What the build tells pnpm (pnpm 11 reads ``pnpm_config_<key>``, not ``npm_config_<key>``):
#: refuse a ``packageManager`` that names another pnpm instead of downloading and switching to
#: it (``pm-on-fail``), and do not ask the registry for a newer pnpm (``update-notifier``).
PNPM_BUILD_ENV = {"pnpm_config_pm_on_fail": "error", "pnpm_config_update_notifier": "false"}


def check_pnpm_package(package_dir: Path, version: str) -> None:
    """Refuse an unpacked tarball whose package.json is not pnpm ``version``.

    The tarball's bytes are verified against the pin; this makes sure the pin is the release
    bundle.yaml says it is, not a stale `integrity` left next to a bumped `version`.
    """
    manifest = _read_manifest(package_dir)
    found = (manifest.get("name"), manifest.get("version"))
    if found != ("pnpm", version):
        raise BuildError(
            f"the pinned pnpm tarball holds {found[0]!r} {found[1]!r}, not pnpm {version}: "
            "update `integrity` and `size` of `pnpm` in bundle.yaml for that version"
        )


def pnpm_script(package_dir: Path) -> Path:
    """pnpm's entry script in an unpacked pnpm tarball (``package/``), run with node.

    Read from the ``bin`` field of its package.json (a string, or the ``pnpm`` key of a
    mapping), never assumed; refused when it leaves ``package_dir`` or is not a file.
    """
    manifest_path = package_dir / "package.json"
    bins = _read_manifest(package_dir).get("bin")
    entry = bins.get("pnpm") if isinstance(bins, Mapping) else bins
    if not isinstance(entry, str) or not entry.strip():
        raise BuildError(f"{manifest_path} names no `bin` for pnpm")
    base = package_dir.resolve()
    script = (base / entry.strip()).resolve()
    if not script.is_relative_to(base):
        raise BuildError(f"{manifest_path}: `bin` {entry!r} leaves the package folder")
    if not script.is_file():
        raise BuildError(f"{manifest_path}: `bin` {entry!r} is not a file in the package")
    return script


def node_runtime_files(target: Target) -> tuple[str, ...]:
    """What a bundle keeps of the Node.js archive: the binary and its license (no npm)."""
    binary = "node.exe" if target.is_windows else "bin/node"
    return (binary, "LICENSE")


def site_packages(python_dir: Path) -> Path:
    """``site-packages`` of a python-build-standalone install."""
    windows = python_dir / "Lib" / "site-packages"
    if windows.is_dir():
        return windows
    found = sorted(python_dir.glob("lib/python3.*/site-packages"))
    if not found:
        raise BuildError(f"no site-packages under {python_dir}")
    return found[-1]


def _single_child(directory: Path) -> Path:
    children = [child for child in directory.iterdir() if not child.name.startswith(".")]
    if len(children) != 1 or not children[0].is_dir():
        raise BuildError(f"expected one folder in the unpacked {directory.name}, found {children}")
    return children[0]


def _load_tool(filename: str, module_name: str) -> ModuleType:
    spec = importlib.util.spec_from_file_location(module_name, TOOLS_DIR / filename)
    if spec is None or spec.loader is None:
        raise BuildError(f"cannot load tools/{filename}")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(module_name, module)
    spec.loader.exec_module(module)
    return module


def uv_commands(root: Path) -> list[str]:
    """The console scripts run-all starts in a bundle (``type: uv`` and index pipelines)."""
    import yaml

    raw = yaml.safe_load((root / "tools" / "run-all.yaml").read_text(encoding="utf-8")) or {}
    names: set[str] = set()
    for spec in (raw.get("services") or {}).values():
        if isinstance(spec, dict) and spec.get("type") == "uv" and spec.get("command"):
            names.add(str(spec["command"]))
            pipeline = (spec.get("index") or {}).get("pipeline")
            if pipeline:
                names.add(str(pipeline))
    return sorted(names)


# ---------------------------------------------------------------------------
# Tesseract (the `ocr` block, ADR 0029)
# ---------------------------------------------------------------------------

#: What a build machine may set that would change the compiler flags or let CMake find another
#: copy of a library. (On Windows, `CL`, `LINK`, `INCLUDE`, and `LIB` do that for MSVC.)
OCR_BUILD_ENV_DROPPED = frozenset(
    {
        "CC", "CXX", "CFLAGS", "CXXFLAGS", "CPPFLAGS", "LDFLAGS", "CPATH", "C_INCLUDE_PATH",
        "CPLUS_INCLUDE_PATH", "LIBRARY_PATH", "PKG_CONFIG_PATH", "HOMEBREW_PREFIX", "CL", "_CL_",
        "LINK", "_LINK_", "INCLUDE", "LIB", "TESSDATA_PREFIX", "MACOSX_DEPLOYMENT_TARGET",
    }
)  # fmt: skip

#: Other libraries `tesseract --version` would name: the build must not have picked one up.
OCR_UNWANTED = re.compile(
    r"libcurl|libarchive|openmp|libjpeg|libtiff|libwebp|libopenjp2|libgif|libicu|pango",
    re.IGNORECASE,
)

#: Shared libraries the program may need, per ``Target.os``: part of the operating system, or, on
#: Linux, what the llama.cpp build in the same bundle needs too.
OCR_SYSTEM_LIBRARIES = {
    "win32": re.compile(
        r"(?:kernel32|advapi32|user32|gdi32|ws2_32|shell32|ole32|shlwapi|dbghelp|ntdll"
        r"|bcrypt(?:primitives)?)\.dll"
        r"|(?:api|ext)-ms-win-(?!crt)[\w-]+\.dll",
        re.IGNORECASE,
    ),
    "darwin": re.compile(r"/usr/lib/.+|/System/Library/.+"),
    "linux": re.compile(r"(?:lib(?:c|m|pthread|dl|rt|stdc\+\+|gcc_s)|ld-linux[\w-]*)\.so\.\d+"),
}

#: The sentence of each generated scan, with a word only that language has.
OCR_SENTENCES = {
    "eng": "The invoice for the delivery of wheat must be paid within thirty days",
    "nld": "De factuur voor de levering van tarwe moet binnen dertig dagen worden betaald",
}

#: Run by the bundled Python: draw a page, save it as a PDF without text, and read it as indexing
#: does. Only the language given is configured, so data that is missing cannot stay unnoticed.
OCR_CHECK = """
import sys, tempfile
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from polder_agent_filesystem.config import OcrConfig, ParserExtensionConfig, ParsersConfig
from polder_agent_filesystem.processor.ocr import get_ocr_engine
from polder_agent_filesystem.processor.parser_registry import extract_document
from polder_sdk.bundle import current_bundle

language, sentence = sys.argv[1:]
bundle = current_bundle()
if bundle is None or bundle.tesseract is None:
    raise SystemExit("this Python does not find the Tesseract of its bundle")
words = sentence.split()
page = Image.new("L", (1240, 1754), 255)
font = ImageFont.load_default(40)
lines = [" ".join(words[i : i + 5]) for i in range(0, len(words), 5)]
ImageDraw.Draw(page).multiline_text((130, 200), "\\n".join(lines), fill=20, font=font, spacing=24)
page = page.rotate(0.5, fillcolor=255)
config = ParsersConfig(
    extensions={"pdf": ParserExtensionConfig()},
    ocr=OcrConfig(enabled=True, languages=[language]),
)
with tempfile.TemporaryDirectory() as folder:
    scan = Path(folder) / "scan.pdf"
    page.save(scan, resolution=150)
    text = extract_document(str(scan), "pdf", config).text
if get_ocr_engine(config.ocr)._command() != str(bundle.tesseract):
    raise SystemExit("the scan was not read with the Tesseract of the bundle")
found = text.casefold().split()
missing = [word for word in words if word.casefold() not in found]
if missing:
    raise SystemExit(f"{language}: the scan was read without {missing}: {text!r}")
print("read a scan:", language, "with", bundle.tesseract.name)
"""


def ocr_license_path(source: OcrSource) -> str:
    """Where a source's license text goes, relative to ``runtime/tesseract``."""
    return f"licenses/{source.name}-{source.version}/LICENSE"


def ocr_build_env(target: Target, work: Path, prefix: Path) -> dict[str, str]:
    """The environment CMake configures with: this build's compiler flags and nobody else's.

    CMake adds ``CFLAGS`` and so on to its own flags; ``-DCMAKE_CXX_FLAGS`` would replace them
    (with MSVC, ``/EHsc`` among them). The flags keep ``work`` out of the program, which names its
    source files in assertions; :func:`build_path_leaks` checks that. They also drop unused code,
    and, on Windows, the time of the build, so that one compiler gives one program.
    """
    env = {k: v for k, v in os.environ.items() if k.upper() not in OCR_BUILD_ENV_DROPPED}
    for name in [name for name in env if name.upper().startswith("CMAKE_")]:
        del env[name]
    if target.is_windows:
        trim = f"/d1trimfile:{work}\\"
        if " " in trim:
            trim = f'"{trim}\\"'  # the backslash before a quote is written twice
        compile_flags = f"{trim} /Brepro /Gy"
        link_flags = "/Brepro /OPT:REF /OPT:ICF"
    else:
        compile_flags = f'"-ffile-prefix-map={work}=ocr" -ffunction-sections -fdata-sections'
        link_flags = "-Wl,--gc-sections -Wl,-s"
        if target.os == "darwin":
            # ld signs the program (ad hoc) as it writes it: strip here, not afterwards.
            link_flags = "-Wl,-dead_strip -Wl,-x -Wl,-S"
    # pkg-config looks only here: the libraries of this build.
    env.update(
        CFLAGS=compile_flags,
        CXXFLAGS=compile_flags,
        LDFLAGS=link_flags,
        PKG_CONFIG_LIBDIR=str(prefix / "lib" / "pkgconfig"),
    )
    return env


def ocr_cmake_options(target: Target, ocr: OcrSpec, prefix: Path) -> list[str]:
    """The CMake settings every source of the ``ocr`` block gets on a target."""
    options = [
        "CMAKE_BUILD_TYPE=Release",
        "BUILD_SHARED_LIBS=OFF",
        f"CMAKE_INSTALL_PREFIX={prefix.as_posix()}",
        "CMAKE_INSTALL_LIBDIR=lib",
        # Where CMake looks first. It would go on to the folders of PATH, where a Windows runner
        # has another zlib and libpng (Strawberry Perl): ocr_library_options() names those two,
        # `options` in bundle.yaml switch every other library off, and check_tesseract() checks.
        f"CMAKE_PREFIX_PATH={prefix.as_posix()}",
    ]
    if target.is_windows:
        # The C++ runtime goes into the program: the computer may not have it.
        options += ["CMAKE_POLICY_DEFAULT_CMP0091=NEW", "CMAKE_MSVC_RUNTIME_LIBRARY=MultiThreaded"]
    if target.os == "darwin":
        options += [
            f"CMAKE_OSX_DEPLOYMENT_TARGET={ocr.macos_deployment_target}",
            f"CMAKE_OSX_ARCHITECTURES={target.arch}",
            "CMAKE_IGNORE_PREFIX_PATH=/opt/homebrew;/usr/local",
        ]
    return options


#: libpng takes the ``pnglibconf.h`` that comes with it, and generates none, when AWK is empty.
#: With an AWK (a Windows runner has one), it writes the compiler flags of :func:`ocr_build_env`
#: into a CMake script without quotes; there CMake 4 reads the backslash of a Windows path as
#: an invalid escape and stops. Set here and not in ``bundle.yaml``: an option there needs a value.
LIBPNG_WITHOUT_AWK = "AWK="


def ocr_library_options(prefix: Path) -> list[str]:
    """zlib and libpng by path (those that are built already), for libpng and Leptonica.

    Their static libraries have another name on Windows (``libzs.lib``, ``libpng16_static.lib``),
    which CMake's own search does not know in every version.
    """
    options = []
    for package, pattern, include in (
        ("ZLIB", "libz*", "ZLIB_INCLUDE_DIR"),
        ("PNG", "libpng16*", "PNG_PNG_INCLUDE_DIR"),
    ):
        found = [
            path
            for path in sorted((prefix / "lib").glob(pattern))
            if path.suffix in (".a", ".lib") and not path.is_symlink()
        ]
        if len(found) > 1:
            raise BuildError(f"several {package} libraries in {prefix / 'lib'}: {found}")
        for path in found:
            options.append(f"{package}_LIBRARY={path.as_posix()}")
            options.append(f"{include}={(prefix / 'include').as_posix()}")
    return options


def cmake_compiler(build: Path) -> str:
    """The C++ compiler of a CMake build folder, such as ``GNU 13.3.0``."""
    found = sorted(build.glob("CMakeFiles/*/CMakeCXXCompiler.cmake"))
    if not found:
        raise BuildError(f"{build.name}: CMake recorded no C++ compiler")
    text = found[-1].read_text(encoding="utf-8")
    values = [
        re.search(rf'^set\(CMAKE_CXX_COMPILER_{key} "([^"]+)"\)', text, re.M)
        for key in ("ID", "VERSION")
    ]
    return " ".join(match.group(1) for match in values if match)


def pe_imports(program: Path) -> list[str]:
    """The DLLs a 64-bit Windows program loads at its start (its import table)."""
    data = program.read_bytes()
    try:
        header = struct.unpack_from("<I", data, 0x3C)[0]
        if data[:2] != b"MZ" or data[header : header + 4] != b"PE\0\0":
            raise BuildError(f"{program.name} is not a Windows program")
        sections, optional_size = struct.unpack_from("<H12xH", data, header + 6)
        optional = header + 24
        if struct.unpack_from("<H", data, optional)[0] != 0x20B:
            raise BuildError(f"{program.name} is not a 64-bit program")
        table = struct.unpack_from("<I", data, optional + 120)[0]  # data directory 1

        def offset(address: int) -> int:
            for index in range(sections):
                size, start, raw_size, raw = struct.unpack_from(
                    "<4I", data, optional + optional_size + 40 * index + 8
                )
                if start <= address < start + max(size, raw_size):
                    return int(address - start + raw)
            raise BuildError(f"{program.name}: an import lies outside its sections")

        names: list[str] = []
        entry = offset(table) if table else 0
        while table:
            name = struct.unpack_from("<12xI", data, entry)[0]
            if not name:
                break
            begin = offset(name)
            names.append(data[begin : data.index(b"\0", begin)].decode("ascii"))
            entry += 20
    except (struct.error, ValueError) as exc:
        raise BuildError(f"cannot read the imports of {program.name}: {exc}") from exc
    return names


def shared_libraries(program: Path, target: Target) -> list[str]:
    """The shared libraries a program names: import table, ``otool -L``, or ``readelf -d``."""
    if target.is_windows:
        return pe_imports(program)
    if target.os == "darwin":
        lines = run(["otool", "-L", str(program)], capture=True).splitlines()[1:]
        return [line.strip().split(" (", 1)[0] for line in lines if line.strip()]
    text = run(["readelf", "-d", str(program)], capture=True, env={**os.environ, "LC_ALL": "C"})
    return re.findall(r"\(NEEDED\)\s+Shared library: \[([^\]]+)\]", text)


def foreign_libraries(names: Iterable[str], target: Target) -> list[str]:
    """The names that are no part of the operating system (:data:`OCR_SYSTEM_LIBRARIES`)."""
    known = OCR_SYSTEM_LIBRARIES[target.os]
    return [name for name in names if not known.fullmatch(name)]


def ocr_version_problems(output: str, ocr: OcrSpec) -> list[str]:
    """What ``tesseract --version`` says that differs from the pins.

    Another copy of a library that CMake found on the build machine shows up here: with another
    version, or as a library that has no pin.
    """
    versions = {source.name: re.escape(source.version) for source in ocr.sources}
    problems = [
        f"it does not report {name} {version}".replace("\\", "")
        for name, version in versions.items()
        if not re.search(rf"(?<![\w.]){name}[- ]v?{version}(?![\w.])", output)
    ]
    problems += [f"it reports {name}" for name in sorted(set(OCR_UNWANTED.findall(output)))]
    return problems


# ---------------------------------------------------------------------------
# The build
# ---------------------------------------------------------------------------


@dataclass
class Build:
    """One bundle build; the steps run in :meth:`run` order."""

    root: Path
    config: BundleConfig
    target: Target
    release: str
    out: Path
    keep_work: bool = False
    #: The commit the bundle is built from, and whether the checkout had local changes
    #: (``--allow-dirty``); a dirty bundle says so in its name and in runtime/sources.json.
    commit: str = ""
    dirty: bool = False
    llama_installed: list[tuple[str, str, Pin]] = field(default_factory=list)
    cpython_libraries: list[LibraryLicense] = field(default_factory=list)
    #: The C++ compiler Tesseract was compiled with (:func:`cmake_compiler`).
    ocr_compiler: str = ""

    @property
    def name(self) -> str:
        suffix = "-dirty" if self.dirty else ""
        return f"polder-{self.release}-{self.target.key}{suffix}"

    @property
    def bundle(self) -> Path:
        return self.out / self.name

    @property
    def work(self) -> Path:
        return self.out / f"work-{self.target.key}"

    @property
    def downloads(self) -> Path:
        return self.out / DOWNLOADS_DIR

    @property
    def archive(self) -> Path:
        return self.out / f"{self.name}.zip"

    # -- downloads ----------------------------------------------------------------------------

    def llama_pins(self) -> list[tuple[str, str, Pin]]:
        """(backend, install folder, pin) per llama.cpp build, the default backend first."""
        setup_llama = _load_tool("setup-llama.py", "setup_llama_for_bundle")
        llama = setup_llama.load_config(LLAMA_CONFIG, self.root)
        pins = []
        for backend in self.target.llama_backends:
            asset = setup_llama.select_asset(llama, self.target.llama_os, self.target.arch, backend)
            if asset.sha256 is None:
                raise BuildError(f"tools/llama.yaml: {asset.name} has no sha256; pin it first")
            url = llama.url_for(asset)
            check_url(url, self.config.allowed_hosts)
            pin = Pin(name=asset.name, url=url, sha256=asset.sha256, size=asset.size)
            pins.append((backend, setup_llama.install_dir_name(llama, asset), pin))
        return pins

    def llama_license_pin(self) -> Pin | None:
        """The pinned upstream LICENSE; refused when it is for another llama.cpp version."""
        pin = self.config.llama.license_pin
        if pin is None:
            return None
        setup_llama = _load_tool("setup-llama.py", "setup_llama_for_bundle")
        version = setup_llama.load_config(LLAMA_CONFIG, self.root).version
        if self.config.llama.license_version != version:
            raise BuildError(
                f"bundle.yaml pins the llama.cpp LICENSE of {self.config.llama.license_version}, "
                f"and tools/llama.yaml installs {version}: update llama_cpp.license_file"
            )
        return pin

    def pnpm_pin(self) -> Pin:
        """The pinned pnpm tarball; refused when it is not the pnpm package.json names.

        The build runs pnpm with ``pm-on-fail=error``, so pnpm would refuse another
        ``packageManager`` version anyway; this says so before anything is downloaded.
        """
        wanted = package_manager_pnpm(self.root)
        if self.config.pnpm.version != wanted:
            raise BuildError(
                f"bundle.yaml pins pnpm {self.config.pnpm.version}, and `packageManager` in "
                f"package.json names pnpm {wanted}: update `pnpm` in bundle.yaml"
            )
        return self.config.pnpm.pin

    def fetch_all(self) -> dict[str, Path]:
        pins = [
            self.config.python.assets[self.target.key],
            self.config.node.assets[self.target.key],
            self.pnpm_pin(),
            *(pin for _backend, _folder, pin in self.llama_pins()),
            *self.config.ocr.pins,
        ]
        license_pin = self.llama_license_pin()
        if license_pin is not None:
            pins.append(license_pin)
        return {pin.name: fetch(pin, self.downloads, self.config.allowed_hosts) for pin in pins}

    # -- runtimes -----------------------------------------------------------------------------

    def unpack(self, archive: Path, name: str) -> Path:
        """Unpack ``archive`` (verified) into the work folder; returns its one top folder."""
        setup_llama = _load_tool("setup-llama.py", "setup_llama_for_bundle")
        staging = self.work / f"unpack-{name}"
        remove_tree(staging)
        try:
            setup_llama.safe_extract(archive, staging)
        except setup_llama.LlamaSetupError as exc:
            raise BuildError(str(exc)) from exc
        return _single_child(staging)

    def add_python(self, archives: Mapping[str, Path]) -> Path:
        pin = self.config.python.assets[self.target.key]
        unpacked = self.unpack(archives[pin.name], "python")
        dest = self.bundle / PYTHON_DIR
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(unpacked), str(dest))
        python = python_executable(dest, self.target)
        if not python.is_file():
            raise BuildError(f"{pin.name} has no {python.relative_to(dest)}")
        return python

    def build_node(self, archives: Mapping[str, Path]) -> Path:
        """The full Node.js archive in the work folder (the build runs pnpm with it)."""
        pin = self.config.node.assets[self.target.key]
        unpacked = self.unpack(archives[pin.name], "node")
        for relative in node_runtime_files(self.target):
            copy_file(unpacked / relative, self.bundle / NODE_DIR / relative)
        node = node_executable(self.bundle / NODE_DIR, self.target)
        if not self.target.is_windows:
            node.chmod(0o755)
        return unpacked

    def unpack_pnpm(self, archives: Mapping[str, Path]) -> Path:
        """The pinned pnpm tarball unpacked in the work folder (its ``package/``); build only."""
        pin = self.config.pnpm.pin
        package = self.unpack(archives[pin.name], "pnpm")
        check_pnpm_package(package, self.config.pnpm.version)
        return package

    def add_llama(self, archives: Mapping[str, Path]) -> None:
        """Install each llama.cpp build as setup-llama.py does; the default one last (active)."""
        setup_llama = _load_tool("setup-llama.py", "setup_llama_for_bundle")
        llama = setup_llama.load_config(LLAMA_CONFIG, self.root)
        install_root = self.bundle / LLAMA_DIR
        pins = self.llama_pins()
        for backend, _folder, pin in reversed(pins):
            asset = setup_llama.select_asset(llama, self.target.llama_os, self.target.arch, backend)
            try:
                setup_llama.install(
                    llama, asset, install_root=install_root, archive=archives[pin.name]
                )
            except setup_llama.LlamaSetupError as exc:
                raise BuildError(str(exc)) from exc
        # The `current` symlink is for systemd units on a checkout; run-all reads active.json.
        current = install_root / "current"
        if current.is_symlink() or current.exists():
            remove_tree(current)
        active = json.loads((install_root / "active.json").read_text(encoding="utf-8"))
        default_backend, default_folder, _pin = pins[0]
        if active.get("backend") != default_backend or active.get("dir") != default_folder:
            raise BuildError(f"active.json names {active}, not the default {default_backend}")
        license_pin = self.llama_license_pin()
        if license_pin is not None:
            for _backend, folder, _pin in pins:
                target = install_root / folder / "LICENSE"
                if not target.exists():
                    copy_file(archives[license_pin.name], target)
        self.llama_installed = pins

    def build_tesseract(self, archives: Mapping[str, Path]) -> None:
        """Compile Tesseract with its libraries linked in; the bundle gets the program, the
        language data, and the license texts, and nothing else of the build."""
        ocr = self.config.ocr
        cmake = _cmake()
        base = self.work / "ocr"
        prefix = base / "prefix"
        remove_tree(base)
        dest = self.bundle / TESSERACT_DIR
        program = "tesseract.exe" if self.target.is_windows else "tesseract"
        env = ocr_build_env(self.target, self.work, prefix)
        common = ocr_cmake_options(self.target, ocr, prefix)
        jobs = str(os.cpu_count() or 1)
        for source in ocr.sources:
            info(f"compiling {source.name} {source.version}")
            tree = self.unpack(archives[source.pin.name], source.name)
            build = base / source.name
            options = [*common, *source.options]
            if source.name in ("libpng", "leptonica"):
                options += ocr_library_options(prefix)
            if source.name == "libpng":
                options.append(LIBPNG_WITHOUT_AWK)
            configure = [cmake, "-S", str(tree), "-B", str(build)]
            run([*configure, *(f"-D{option}" for option in options)], env=env)
            compile_ = [cmake, "--build", str(build), "--config", "Release", "--parallel", jobs]
            if source.name == "tesseract":
                run([*compile_, "--target", "tesseract"], env=env)
                # Visual Studio builds into a folder per configuration.
                built = [build / "bin" / "Release" / program, build / "bin" / program]
                found = next((path for path in built if path.is_file()), None)
                if found is None:
                    raise BuildError(f"the Tesseract build left no {program} in {build / 'bin'}")
                copy_file(found, dest / program)
                # pytesseract names this configuration file on every call.
                copy_file(tree / "tessdata/configs/txt", dest / "tessdata/configs/txt")
                self.ocr_compiler = cmake_compiler(build)
            else:
                run(compile_, env=env)
                run([cmake, "--install", str(build), "--config", "Release"], env=env)
            copy_file(tree / source.license_file, dest / ocr_license_path(source))
        for language, pin in ocr.languages.items():
            copy_file(archives[pin.name], dest / "tessdata" / f"{language}.traineddata")
        self.check_tesseract(dest / program)

    def check_tesseract(self, program: Path) -> None:
        """Refuse a Tesseract that is not what the pins say, or needs more than the system has."""
        foreign = foreign_libraries(shared_libraries(program, self.target), self.target)
        if foreign:
            raise BuildError(f"{program.name} needs libraries a bundle lacks: {', '.join(foreign)}")
        output = run([str(program), "--version"], capture=True)
        problems = ocr_version_problems(output, self.config.ocr)
        if problems:
            raise BuildError(f"{program.name}: {'; '.join(problems)}. It says:\n{output}")
        info(f"Tesseract works; compiled with {self.ocr_compiler}")

    # -- Python packages ----------------------------------------------------------------------

    def install_python_packages(self, python: Path) -> None:
        uv = _uv()
        # Without UV_COMPILE_BYTECODE: uv refuses --no-compile-bytecode next to that variable,
        # whatever its value (also "0"), so a build machine that sets it would stop the install.
        env = {k: v for k, v in os.environ.items() if k.upper() != "UV_COMPILE_BYTECODE"}
        env["UV_PYTHON_DOWNLOADS"] = "never"
        requirements = self.work / "requirements.txt"
        extras = [arg for extra in self.target.python_extras for arg in ("--extra", extra)]
        export = [
            *uv, "export", "--locked", "--no-dev", "--no-editable", "--all-packages",
            "--no-emit-workspace", "--no-header", "--format", "requirements.txt",
            *extras, "--output-file", str(requirements),
        ]  # fmt: skip
        run(export, env=env)
        wheels = self.work / "wheels"
        remove_tree(wheels)
        # The build backend comes from the hash-pinned constraints, never unpinned from PyPI.
        build = [
            *uv, "build", "--all-packages", "--wheel", "--out-dir", str(wheels),
            "--build-constraints", str(BUILD_CONSTRAINTS), "--require-hashes",
        ]  # fmt: skip
        run(build, env=env)
        python_dir = self.bundle / PYTHON_DIR
        scripts = python_scripts_dir(python_dir, self.target)
        before = {path.name for path in scripts.iterdir()} if scripts.is_dir() else set()
        # Wheels only (--no-build), every one checked against a hash (--require-hashes). No
        # bytecode here: it would record this folder; compile_bytecode() runs at the end.
        # That holds even when the build machine sets UV_COMPILE_BYTECODE or a uv config
        # `compile-bytecode`: the flag wins over a uv config, and the variable is not passed on
        # (see the env above).
        common = [
            "--python", str(python), "--break-system-packages", "--link-mode", "copy",
            "--no-deps", "--no-build", "--require-hashes", "--no-compile-bytecode",
        ]  # fmt: skip
        run([*uv, "pip", "install", *common, "-r", str(requirements)], env=env)
        built = sorted(wheels.glob("*.whl"))
        if not built:
            raise BuildError("uv build produced no wheels")
        workspace = self.work / "workspace-wheels.txt"
        workspace.write_text(wheel_requirements(built), encoding="utf-8", newline="\n")
        run([*uv, "pip", "install", *common, "--no-index", "-r", str(workspace)], env=env)
        run([*uv, "pip", "check", "--python", str(python)], env=env)
        if not scripts.is_dir():
            raise BuildError(
                f"no {scripts.relative_to(self.bundle)} after the install: launchers not found"
            )
        # Launchers record the build machine's interpreter path; a bundle never uses them.
        for path in sorted(scripts.iterdir()):
            if path.name not in before:
                remove_tree(path)
        scrub_direct_urls(site_packages(python_dir))

    def prune_python(self) -> None:
        """Drop what nothing reads at run time from the bundled Python (``prune`` in bundle.yaml).

        Runs before the checks and before the bytecode is compiled, so they see, and the bundle
        holds, exactly the pruned tree. Polder's own packages and every ``*.dist-info`` folder
        (metadata, license texts) are never touched.
        """
        rules = self.config.prune
        python_dir = self.bundle / PYTHON_DIR
        report = prune_tree(python_dir, rules.python, rules.keep)
        sites = prune_tree(
            site_packages(python_dir),
            rules.site_packages,
            rules.keep,
            protect=site_packages_protected,
        )
        info(
            f"pruned the bundled Python: {report.describe()} of the install, "
            f"{sites.describe()} of site-packages"
        )

    def check_python(self, python: Path) -> None:
        names = uv_commands(self.root)
        code = (
            "import sys, yaml, polder_sdk, polder_launcher\n"
            "from polder_sdk.bundle import console_script\n"
            "missing = [n for n in sys.argv[1:] if console_script(n) is None]\n"
            "if missing:\n"
            "    raise SystemExit(f'not installed: {missing}')\n"
        )
        # -B: no bytecode with this folder in it; compile_bytecode() writes it afterwards.
        run([str(python), "-I", "-B", "-c", code, *names], cwd=self.bundle)
        info(f"bundled Python provides {', '.join(names)}")
        modules = self.config.prune.smoke_imports
        if modules:
            # Pruning must not break an import: every listed module that is installed loads.
            smoke = (
                "import importlib, importlib.util, sys\n"
                "for name in sys.argv[1:]:\n"
                "    if importlib.util.find_spec(name) is not None:\n"
                "        importlib.import_module(name)\n"
                "        print('imported', name)\n"
            )
            run([str(python), "-I", "-B", "-c", smoke, *modules], cwd=self.bundle)

    def check_ocr(self, python: Path) -> None:
        """The bundled Python reads a generated scan in each bundled language."""
        script = self.work / "read-a-scan.py"  # a file, so the log shows one short command
        script.write_text(OCR_CHECK, encoding="utf-8", newline="\n")
        for language in self.config.ocr.languages:
            sentence = OCR_SENTENCES.get(language)
            if sentence is None:
                raise BuildError(f"add a sentence for {language} to OCR_SENTENCES")
            run([str(python), "-I", "-B", str(script), language, sentence], cwd=self.bundle)

    def compile_bytecode(self, python: Path) -> None:
        """Compile the bundled Python's modules once everything is installed and checked.

        ``unchecked-hash`` bytecode stays valid after unzipping (timestamp bytecode would be
        stale: unpacking sets new times), and ``-s``/``-p`` record ``runtime/python/...``
        instead of this machine's folder. Files that are not valid Python for this version
        (templates, test data of some packages) are skipped, as an install would.

        ``-B`` matters: without it, the worker processes (``-j 0``) write timestamp bytecode
        with this folder in it for the modules they import (enum, functools, ...), racing the
        compiler's own files. py_compile writes regardless of ``-B``, and multiprocessing
        passes the flag on to the workers.
        """
        python_dir = self.bundle / PYTHON_DIR
        command = [
            str(python), "-I", "-B", "-m", "compileall", "-q", "-f", "-j", "0",
            "--invalidation-mode", "unchecked-hash",
            "-s", str(python_dir), "-p", PYTHON_DIR, str(python_dir),
        ]  # fmt: skip
        info("compiling the bundled Python's bytecode (unchecked-hash, relative paths)")
        result = subprocess.run(command, cwd=self.bundle, capture_output=True, check=False)
        if result.returncode != 0:
            failed = [
                line
                for line in result.stdout.decode("utf-8", errors="replace").splitlines()
                if line.startswith("*** Error compiling")
            ]
            if not failed:
                output = (result.stdout + result.stderr).decode("utf-8", errors="replace")
                raise BuildError(f"compileall failed:\n{output[-2000:]}")
            warn(f"{len(failed)} files are not valid Python and stay uncompiled: {failed[:5]}")

    # -- Node apps ----------------------------------------------------------------------------

    def build_node_apps(self, build_node: Path, pnpm_dir: Path) -> None:
        """Build the apps with the pinned pnpm (``pnpm_dir``) run by the bundled Node.js."""
        node = node_executable(build_node, self.target)
        pnpm = [str(node), str(pnpm_script(pnpm_dir))]
        # The bundled node first on PATH: what pnpm runs (scripts, node-gyp) uses it too.
        path = os.pathsep.join([str(node.parent), os.environ.get("PATH", "")])
        env = {k: v for k, v in os.environ.items() if k.lower() not in PNPM_BUILD_ENV}
        env.update(PNPM_BUILD_ENV, PATH=path)
        version = run([str(node), "--version"], env=env, capture=True).strip()
        info(f"building the apps with the bundled Node.js {version}")
        # The checkout's node_modules exactly as the lockfile says, before anything is built.
        install = [*pnpm, "install", "--frozen-lockfile", "--config.confirm-modules-purge=false"]
        run(install, env=env)
        for package in (SHARED_TYPES_PACKAGE, API_PACKAGE, WEB_PACKAGE):
            run([*pnpm, "--filter", package, "run", "build"], env=env)
        deployed = self.work / "api-deploy"
        remove_tree(deployed)
        deploy = [
            *pnpm, "--filter", API_PACKAGE, "deploy", "--prod", "--frozen-lockfile",
            "--config.inject-workspace-packages=true", "--config.node-linker=hoisted",
            "--config.ignore-scripts=true", str(deployed),
        ]  # fmt: skip
        run(deploy, env=env)
        self.assemble_api(deployed)
        web = self.root / WEB_BUILD
        if not (web / "index.html").is_file():
            raise BuildError(f"{WEB_BUILD}/index.html is missing after the web build")
        # The gateway serves a .br/.gz variant only while its mtime equals the original's.
        copy_tree(web, self.bundle / WEB_BUILD, keep_mtime=True)
        # Every .br/.gz variant must decode to its original (the leak scan reads raw bytes, so
        # a variant it cannot read is covered only through that original); the script stays here.
        check = self.root / WEB_PRECOMPRESS_SCRIPT
        run([str(node), str(check), "--check", str(self.bundle / WEB_BUILD)], env=env)

    def assemble_api(self, deployed: Path) -> None:
        app = self.bundle / API_DIR
        copy_tree(
            deployed / "dist",
            app / "dist",
            skip=lambda rel: rel.endswith((".spec.js", ".map", ".d.ts", ".tsbuildinfo")),
        )
        skipped: list[str] = []

        def skip_module_file(rel: str) -> bool:
            # pnpm's state (.modules.yaml, .pnpm/), shims, and what packages ship by accident
            # (editor settings, an assistant's local settings).
            if rel.split("/", 1)[0].startswith(".") or "/.bin/" in f"/{rel}":
                return True
            if forbidden_reason(f"{API_DIR}/node_modules/{rel}") is not None:
                skipped.append(rel)
                return True
            return False

        copy_tree(deployed / "node_modules", app / "node_modules", skip=skip_module_file)
        if skipped:
            info(f"left out of node_modules (exclude list): {', '.join(skipped)}")
        # shared-types: its compiled JavaScript instead of its TypeScript source.
        shared = app / "node_modules" / Path(*SHARED_TYPES_PACKAGE.split("/"))
        compiled = self.root / SHARED_TYPES_DIR / "dist" / "index.js"
        if not compiled.is_file():
            raise BuildError(f"{SHARED_TYPES_DIR}/dist/index.js is missing after its build")
        manifest = _read_manifest(shared)
        remove_tree(shared)
        copy_file(compiled, shared / "dist" / "index.js")
        write_json(shared / "package.json", compiled_shared_types(manifest))
        license_file = self.root / "LICENSE"
        copy_file(license_file, shared / "LICENSE")
        deployed_manifest = _read_manifest(deployed)
        write_json(app / "package.json", bundled_app_manifest(deployed_manifest, app))
        removed = prune_node_modules(app)
        if removed:
            info(f"removed {len(removed)} packages production does not need: {', '.join(removed)}")
        rules = self.config.prune
        modules = app / "node_modules"
        report = prune_tree(modules, rules.node_modules, rules.keep, protect=node_modules_protected)
        info(f"pruned node_modules: {report.describe()}")
        dangling = pruned_references(modules, report.folders, rules.ignore_references)
        if dangling:
            shown = "\n  ".join(dangling[:20])
            raise BuildError(
                "files in node_modules refer into folders that pruning removed (narrow the "
                f"`prune.node_modules` rules in bundle.yaml):\n  {shown}"
            )
        leftovers = dev_only_dependencies(app, deployed_manifest)
        if leftovers:
            raise BuildError(f"development dependencies in the gateway: {', '.join(leftovers)}")

    def check_node(self) -> None:
        node = node_executable(self.bundle / NODE_DIR, self.target)
        code = (
            "const db = require('better-sqlite3')(':memory:');"
            "if (db.prepare('select 1 as x').get().x !== 1) process.exit(1);"
            "const types = require('@polder-ai/shared-types');"
            "if (!Array.isArray(types.AGENT_SOURCES)) process.exit(1);"
            "for (const name of process.argv.slice(1)) require(name);"
            "console.log('node', process.version, 'better-sqlite3 and shared-types load');"
        )
        # Every production dependency of the gateway must load from the pruned node_modules.
        dependencies = sorted(_read_manifest(self.bundle / API_DIR).get("dependencies") or {})
        run([str(node), "-e", code, *dependencies], cwd=self.bundle / API_DIR)

    # -- Polder's own files -------------------------------------------------------------------

    def add_project_files(self) -> None:
        for entry in project_manifest(self.root, self.target):
            copy_file(entry.source, self.bundle / entry.dest)
        if self.target.os == "darwin":
            plist = PurePosixPath(MACOS_APP).name, MACOS_APP_PLIST
            stamp_app_version(self.bundle.joinpath(*plist), self.release)
        for relative in executables_for(self.target):
            (self.bundle / relative).chmod(0o755)

    def write_marker(self) -> None:
        write_json(self.bundle / MARKER_NAME, bundle_marker(self.release, self.target))
        from polder_sdk.bundle import detect_bundle

        found = detect_bundle(self.bundle, platform=self.target.os)
        if found.bundle is None:
            raise BuildError(f"the written bundle.json does not validate: {found.problem}")

    def add_cpython_licenses(self) -> None:
        """The texts of the libraries CPython links, from the repository (checked first)."""
        self.cpython_libraries = checked_cpython_licenses(self.config, self.target)
        base = CPYTHON_LICENSES.parent
        for library in self.cpython_libraries:
            copy_file(base / library.file, self.bundle / CPYTHON_LICENSES_DIR / library.file)

    def write_licenses(self) -> None:
        sources = runtime_sources(
            self.bundle,
            self.config,
            self.target,
            self.llama_installed,
            self.cpython_libraries,
            {"commit": self.commit, "dirty": self.dirty},
            self.ocr_compiler,
        )
        write_json(self.bundle / SOURCES_FILE, sources)
        tool = self.root / "tools" / "third_party_licenses.py"
        run([sys.executable, str(tool), "--root", str(self.root), "--bundle", str(self.bundle)])

    # -- checks and the archive ---------------------------------------------------------------

    def check_tree(self) -> None:
        problems = verify_tree(self.bundle)
        if problems:
            shown = "\n  ".join(problems[:50])
            raise BuildError(f"the bundle holds files that must never ship:\n  {shown}")
        leaks = build_path_leaks(self.bundle, leak_folders(self.root, self.out.resolve()))
        if leaks:
            shown = "\n  ".join(leaks[:50])
            raise BuildError(f"files in the bundle name a folder of the build machine:\n  {shown}")
        if launcher_for(self.target) == POSIX_LAUNCHER:
            # Polder.command prints the command that removes the quarantine mark only when its
            # folder holds nothing but these names: a name it does not know would hide it.
            launcher = self.bundle / Path(POSIX_LAUNCHER).name
            if not launcher.is_file():
                raise BuildError(f"the bundle has no {launcher.name}")
            allowed = launcher_allowlist(launcher.read_text(encoding="utf-8"))
            unlisted = sorted(p.name for p in self.bundle.iterdir() if p.name not in allowed)
            if unlisted:
                raise BuildError(
                    f"top-level names {POSIX_LAUNCHER} does not accept (add them to "
                    f"only_bundle_files): {', '.join(unlisted)}"
                )
        if self.target.is_windows:
            too_long = long_paths(self.bundle)
            if too_long:
                shown = "\n  ".join(too_long[:20])
                raise BuildError(
                    f"{len(too_long)} paths are longer than {WINDOWS_MAX_RELATIVE} characters "
                    f"and may not unpack on Windows (MAX_PATH):\n  {shown}"
                )
        longest = max((rel for rel, _p in walk_tree(self.bundle)), key=len, default="")
        info(f"longest path in the bundle: {len(longest)} characters ({longest})")

    def write_archive(self) -> tuple[Path, Path]:
        count = write_zip(
            self.bundle,
            self.archive,
            epoch=source_date_epoch(self.root),
            executables=executables_for(self.target),
        )
        checksum = write_checksum(self.archive)
        info(f"{self.archive.name}: {count} files, {self.archive.stat().st_size:,} bytes")
        with zipfile.ZipFile(self.archive) as zf:
            ocr = [item for item in zf.infolist() if item.filename.startswith(f"{TESSERACT_DIR}/")]
        packed, unpacked = sum(i.compress_size for i in ocr), sum(i.file_size for i in ocr)
        info(f"of which {TESSERACT_DIR}: {packed:,} bytes, {unpacked:,} bytes unpacked")
        return self.archive, checksum

    def run(self) -> tuple[Path, Path]:
        checked_cpython_licenses(self.config, self.target)  # fail before any download
        _cmake()
        archives = self.fetch_all()
        remove_tree(self.bundle)
        remove_tree(self.work)
        self.work.mkdir(parents=True)
        self.bundle.mkdir(parents=True)
        try:
            python = self.add_python(archives)
            self.add_cpython_licenses()
            build_node = self.build_node(archives)
            pnpm_dir = self.unpack_pnpm(archives)
            self.add_llama(archives)
            self.build_tesseract(archives)
            self.install_python_packages(python)
            self.prune_python()
            self.build_node_apps(build_node, pnpm_dir)
            self.add_project_files()
            self.write_marker()
            self.check_python(python)
            self.check_ocr(python)
            self.check_node()
            self.compile_bytecode(python)
            self.write_licenses()
            self.check_tree()
            return self.write_archive()
        finally:
            if not self.keep_work:
                remove_tree(self.work)


def wheel_requirements(wheels: Iterable[Path]) -> str:
    """A requirements file that installs ``wheels`` by path, each pinned to its SHA-256.

    The hashes are taken right after ``uv build``, so the install takes exactly those files.
    """
    lines = [f"{path.resolve().as_uri()} --hash=sha256:{sha256_file(path)}" for path in wheels]
    return "".join(f"{line}\n" for line in sorted(lines))


def scrub_direct_urls(site: Path) -> list[str]:
    """Drop ``direct_url.json`` of packages installed from a local file (build machine paths).

    The line in the distribution's ``RECORD`` goes too, so the record stays consistent.
    """
    scrubbed = []
    for direct in sorted(site.glob("*.dist-info/direct_url.json")):
        try:
            url = str(json.loads(direct.read_text(encoding="utf-8")).get("url", ""))
        except (OSError, ValueError):
            url = ""
        if not url.startswith("file:"):
            continue
        record = direct.parent / "RECORD"
        if record.is_file():
            relative = f"{direct.parent.name}/{direct.name}"
            lines = record.read_text(encoding="utf-8").splitlines()
            kept = [line for line in lines if not line.startswith(relative + ",")]
            record.write_text("\n".join(kept) + "\n", encoding="utf-8", newline="\n")
        direct.unlink()
        scrubbed.append(direct.parent.name)
    return scrubbed


#: Files up to this size are scanned for build-machine paths, whatever their type (.pyc
#: included); larger ones are upstream binaries (torch, node, llama.cpp) the build only copies.
LEAK_SCAN_MAX = 16 * 1024 * 1024


def leak_folders(
    root: Path, out: Path, *, home: Path | None = None, env: Mapping[str, str] | None = None
) -> list[Path]:
    """The build-machine folders no bundled file may name: the checkout, the output, and home.

    Home is left out on a GitHub-hosted runner (``GITHUB_ACTIONS`` is ``true`` and
    ``RUNNER_ENVIRONMENT`` is ``github-hosted``). There it is a public, generic account
    (``runneradmin`` on Windows, ``runner`` on macOS) that upstream wheels and llama.cpp were built
    under too, so their compiled files name it without any of this build's paths leaking. A
    self-hosted runner or a maintainer's machine keeps the home check.
    """
    environ = os.environ if env is None else env
    hosted = (
        environ.get("GITHUB_ACTIONS") == "true"
        and environ.get("RUNNER_ENVIRONMENT") == "github-hosted"
    )
    folders = [root, out]
    if not hosted:
        folders.append(Path.home() if home is None else home)
    return folders


def leak_needles(folders: Iterable[Path]) -> set[bytes]:
    """The byte patterns that give a folder away: ``\\``, ``/``, and JSON-escaped spellings,
    lower case, in UTF-8 and UTF-16-LE (Windows binaries store paths in UTF-16)."""
    needles: set[bytes] = set()
    for folder in folders:
        text = str(folder)
        for variant in {text, text.replace("\\", "/"), text.replace("\\", "\\\\")}:
            lowered = variant.lower()
            needles.add(lowered.encode("utf-8"))
            needles.add(lowered.encode("utf-16-le"))
    return needles


def build_path_leaks(
    bundle: Path, folders: Iterable[Path], *, max_size: int = LEAK_SCAN_MAX
) -> list[str]:
    """Files in the bundle that name a folder of the build machine (checkout, output, home).

    Binary-safe: every regular file up to ``max_size`` bytes is read as bytes, so bytecode and
    compiled extensions count as much as text.
    """
    needles = leak_needles(folders)
    found = []
    for relative, path in walk_tree(bundle):
        if path.is_symlink() or path.stat().st_size > max_size:
            continue
        content = path.read_bytes().lower()
        if any(needle in content for needle in needles):
            found.append(relative)
    return found


def git_state(root: Path) -> tuple[str, list[str]]:
    """(HEAD commit, ``git status --porcelain`` lines) of the checkout; ("", ["..."]) without git.

    Ignored files (the build output, node_modules) do not count; untracked ones do.
    """
    git = shutil.which("git")
    if git is None or not (root / ".git").exists():
        return "", ["not a git checkout"]
    head = subprocess.run(
        [git, "rev-parse", "HEAD"], cwd=root, capture_output=True, text=True, check=False
    )
    status = subprocess.run(
        [git, "status", "--porcelain", "--untracked-files=all"],
        cwd=root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    if head.returncode != 0 or status.returncode != 0:
        return "", ["git cannot read the checkout"]
    return head.stdout.strip(), [line for line in status.stdout.splitlines() if line.strip()]


def default_release(root: Path, commit: str = "") -> str:
    """The version of polder-sdk (all workspace packages share it), plus the short commit.

    Without ``--release`` the build is a local one, so the name carries the commit as a PEP 440
    local version (``0.1.0b1+4fee473``): a bundle built from ``main`` after a release cannot be
    mistaken for that release. release.yml passes ``--release`` and gets the plain version.
    """
    data = tomllib.loads((root / "packages" / "sdk" / "pyproject.toml").read_text("utf-8"))
    version = str(data["project"]["version"])
    return f"{version}+{commit[:7]}" if commit else version


def require_workspace_packages() -> None:
    """Fail before the build when Polder's own packages cannot be imported.

    The build validates the bundle.json it writes with ``polder_sdk``; without the workspace
    environment that check would only fail after the whole build.
    """
    if importlib.util.find_spec("polder_sdk") is None:
        raise BuildError(
            "polder_sdk cannot be imported: run this tool in the workspace environment, from a "
            "synced checkout: uv run --no-sync python tools/build-bundle.py"
        )


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_targets(config: BundleConfig) -> None:
    info(
        f"CPython {config.python.version} ({config.python.release}), "
        f"Node.js {config.node.version}; llama.cpp from tools/llama.yaml"
    )
    for target in config.targets.values():
        print(
            f"  {target.key:<16} os={target.os:<7} llama={','.join(target.llama_backends):<12} "
            f"extras={','.join(target.python_extras) or '-'}"
        )
        for runtime in (config.python, config.node):
            pin = runtime.assets[target.key]
            print(f"      {pin.name}  sha256={pin.sha256}")
    for pin in config.ocr.pins:
        print(f"  {pin.name} (OCR) sha256={pin.sha256}")
    print(f"  pnpm {config.pnpm.version} (build only) sha512={config.pnpm.pin.sha512}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="path to bundle.yaml")
    parser.add_argument(
        "--target", default=None, help="target to build (default: this machine's; see --list)"
    )
    parser.add_argument(
        "--release",
        default=None,
        help="release name (default: the SDK version plus the short commit, e.g. 0.1.0b1+4fee473)",
    )
    parser.add_argument(
        "--out", type=Path, default=None, help=f"output folder (default: {DEFAULT_OUT.as_posix()})"
    )
    parser.add_argument("--list", action="store_true", help="list the targets and pins, then exit")
    parser.add_argument(
        "--fetch-only", action="store_true", help="download and verify the archives, then exit"
    )
    parser.add_argument(
        "--keep-work", action="store_true", help="keep the work folder (for debugging)"
    )
    parser.add_argument(
        "--allow-dirty",
        action="store_true",
        help="build from a checkout with local changes (local experiments only); the bundle "
        "is named ...-dirty and runtime/sources.json says so",
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(args.config)
        if args.list:
            _print_targets(config)
            return 0
        key = args.target or host_target()
        target = config.targets.get(key)
        if target is None:
            known = ", ".join(config.targets)
            raise BuildError(f"no target {key!r} in {args.config.name}; known: {known}")
        out = args.out or REPO_ROOT / DEFAULT_OUT
        out = out if out.is_absolute() else Path.cwd() / out
        commit, changes = git_state(REPO_ROOT)
        build = Build(
            root=REPO_ROOT,
            config=config,
            target=target,
            release=args.release or default_release(REPO_ROOT, commit),
            out=out.resolve(),
            keep_work=args.keep_work,
            commit=commit,
            dirty=bool(changes),
        )
        if args.fetch_only:
            build.fetch_all()
            return 0
        if key != host_target():
            raise BuildError(
                f"build the {key} bundle on {key}: its packages and builds run on the build "
                f"machine, and this one is {host_target()}"
            )
        require_workspace_packages()
        if changes:
            shown = "\n  ".join(changes[:20])
            if not args.allow_dirty:
                raise BuildError(
                    "the checkout has local changes; a bundle is built from a commit. Commit or "
                    f"stash them, or pass --allow-dirty for a local experiment:\n  {shown}"
                )
            warn(f"building from a checkout with local changes (--allow-dirty):\n  {shown}")
        archive, checksum = build.run()
    except BuildError as exc:
        print(f"[build-bundle] ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    except OSError as exc:
        print(f"[build-bundle] ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    info(f"bundle: {archive}")
    info(f"checksum: {checksum}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
