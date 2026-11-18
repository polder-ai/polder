"""Read the llama.cpp installs that ``tools/setup-llama.py`` made, checked like untrusted input.

``setup-llama.py`` unpacks each build into ``<install_dir>/<version>-<os>-<arch>-<backend>/`` and
records the active one in ``<install_dir>/active.json``. A bundle ships several builds side by
side (cpu and vulkan on Windows). This module is the one reader of that layout, shared by
``setup-llama.py``, ``run-all.py``, and ``diagnostics.py``:

* :func:`active_server`: the build ``active.json`` records;
* :func:`install_for_backend`: the build for one backend, for example a profile's
  ``llama.backend``;
* :func:`most_capable_install`: the first usable GPU build in ``tools/llama.yaml`` order, else
  the CPU build, for hardware detection.

Every path is checked before it is returned: a folder name is one plain name, a path inside it is
relative and has no ``..``, the resolved binary lies inside the resolved install root (so a link
cannot lead out), it is named like the server (never a script; on Windows only
``llama-server.exe``), and it exists. A build folder must also hold the marker setup-llama.py
writes after the checksum check, naming the folder's version and backend. Read-only: nothing
here downloads, verifies checksums, writes, or runs a binary. Standard library only, so run-all
can import it before its dependencies are checked.
"""

from __future__ import annotations

import json
import os
import platform
import sys
from collections.abc import Iterable
from pathlib import Path, PureWindowsPath
from typing import Any, NamedTuple

ACTIVE_FILE = "active.json"
#: Written into each build folder by setup-llama.py once the archive's SHA256 was checked.
MARKER_FILE = ".polder-llama.json"
#: The server binary's accepted names. Windows runs only the .exe (compared without case).
SERVER_NAMES = ("llama-server.exe",) if os.name == "nt" else ("llama-server", "llama-server.exe")
#: The backend name of a build without GPU acceleration (``backend`` in tools/llama.yaml).
CPU_BACKEND = "cpu"


class LlamaInstallError(RuntimeError):
    """An install cannot be used: it is incomplete, or a path in it escapes the install root."""


class ActiveRecordError(LlamaInstallError):
    """``active.json`` is malformed, escapes the install directory, or names a missing binary."""


class Build(NamedTuple):
    """An installed llama.cpp build: its backend, its checked ``llama-server``, and whether
    setup-llama.py verified it against a pinned SHA256 (False for ``--allow-unpinned``)."""

    backend: str
    server: Path
    pinned: bool


def detect_platform() -> tuple[str, str]:
    """Return (os, arch) in the vocabulary of ``llama.yaml``."""
    if sys.platform.startswith("linux"):
        os_name = "linux"
    elif sys.platform == "darwin":
        os_name = "macos"
    elif sys.platform == "win32":
        os_name = "windows"
    else:
        raise LlamaInstallError(f"unsupported platform {sys.platform!r}")
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64", "x64"):
        arch = "x86_64"
    elif machine in ("arm64", "aarch64"):
        arch = "arm64"
    else:
        raise LlamaInstallError(f"unsupported CPU architecture {machine!r}")
    return os_name, arch


def build_dir_name(version: str, os_name: str, arch: str, backend: str) -> str:
    """The folder ``setup-llama.py`` unpacks a build into, below the install root."""
    return f"{version}-{os_name}-{arch}-{backend}"


def within(base: Path, candidate: Path) -> bool:
    """True when ``candidate`` resolves to ``base`` or a path below it."""
    try:
        candidate.resolve().relative_to(base.resolve())
    except ValueError:
        return False
    return True


def _server_name(name: str) -> bool:
    if os.name == "nt":
        return name.lower() in {server.lower() for server in SERVER_NAMES}
    return name in SERVER_NAMES


def find_server(directory: Path) -> Path | None:
    """Locate the server binary (``SERVER_NAMES``) inside an install, the shallowest first."""
    matches = sorted(
        (p for p in directory.rglob("*") if p.is_file() and _server_name(p.name)),
        key=lambda p: len(p.parts),
    )
    return matches[0] if matches else None


def _plain_name(name: str) -> bool:
    return not (
        name in ("", ".", "..")
        or any(char in name for char in "/\\:")
        or bool(PureWindowsPath(name).anchor)
    )


def checked_server(install_root: Path, dir_name: str, server_rel: str, where: str) -> Path:
    """The resolved ``<install_root>/<dir_name>/<server_rel>``, or ``ActiveRecordError``.

    ``where`` names the source of the two values in the messages (``active.json``'s path).
    """
    if not _plain_name(dir_name):
        raise ActiveRecordError(f"{where}: `dir` must be a single directory name, not {dir_name!r}")
    parts = server_rel.replace("\\", "/").split("/")
    if (
        server_rel.startswith(("/", "\\"))
        or ":" in server_rel
        or PureWindowsPath(server_rel).anchor
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise ActiveRecordError(
            f"{where}: `server` must be a relative path without '..', not {server_rel!r}"
        )

    root = install_root.resolve()
    server = (root / dir_name / Path(*parts)).resolve()
    if not within(root, server):
        raise ActiveRecordError(f"{where}: `server` resolves outside the install directory {root}")
    if not server.is_file():
        raise ActiveRecordError(f"{where}: the recorded llama-server does not exist: {server}")
    if not _server_name(server.name):
        raise ActiveRecordError(
            f"{where}: `server` must name {' or '.join(SERVER_NAMES)}, not {server.name!r}"
        )
    return server


def _record_text(record: dict[str, Any], key: str) -> str:
    value = record.get(key)
    if not isinstance(value, str) or not value.strip():
        raise ActiveRecordError(f"{ACTIVE_FILE}: `{key}` is missing or not a non-empty string")
    return value


def active_server(install_root: Path) -> dict[str, str | bool] | None:
    """Return the active ``llama-server`` recorded in ``<install_root>/active.json``.

    ``None`` when nothing is recorded. Otherwise ``{"server": <absolute path>, "backend": ...,
    "version": ..., "pinned": <bool>}``; ``pinned`` is False for an ``--allow-unpinned`` install
    (and for a record that does not say). The record is treated as untrusted: ``dir`` must be one
    plain path component, ``server`` a relative path without ``..``, the resolved binary must lie
    under the resolved install root, exist, and be named like the server (``SERVER_NAMES``, so
    never a script). Anything else raises ``ActiveRecordError``.
    Read-only: it never downloads, verifies, or writes.
    """
    path = install_root / ACTIVE_FILE
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise ActiveRecordError(f"cannot read {path}: {exc}") from exc
    try:
        record = json.loads(raw)
    except ValueError as exc:
        raise ActiveRecordError(f"{path} is not valid JSON: {exc}") from exc
    if not isinstance(record, dict):
        raise ActiveRecordError(f"{path}: the top level must be an object")

    dir_name = _record_text(record, "dir")
    server_rel = _record_text(record, "server")
    backend = _record_text(record, "backend")
    version = _record_text(record, "version")
    server = checked_server(install_root, dir_name, server_rel, str(path))
    return {
        "server": str(server),
        "backend": backend,
        "version": version,
        "pinned": record.get("pinned") is True,
    }


def _marker_pinned(install_root: Path, folder: Path, version: str, backend: str) -> bool:
    """Whether the build in ``folder`` is pinned, from its marker; ``LlamaInstallError`` if unsound.

    The marker is what setup-llama.py writes after the SHA256 check; without it, or when it names
    another version or backend than the folder, the folder is not a build setup-llama.py made.
    """
    path = folder / MARKER_FILE
    hint = "re-run `python tools/setup-llama.py`"
    if not within(install_root, path):
        raise LlamaInstallError(f"{path} resolves outside the install directory")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise LlamaInstallError(
            f"{folder} has no {MARKER_FILE}, so setup-llama.py did not install it; {hint}"
        ) from exc
    except (OSError, ValueError) as exc:
        raise LlamaInstallError(f"{path} is unreadable ({exc}); {hint}") from exc
    if not isinstance(data, dict):
        raise LlamaInstallError(f"{path}: the top level must be an object; {hint}")
    if data.get("version") != version or data.get("backend") != backend:
        raise LlamaInstallError(
            f"{path} names version {data.get('version')!r} and backend {data.get('backend')!r}, "
            f"not the folder's {version!r} and {backend!r}; {hint}"
        )
    return data.get("pinned") is True


def install_for_backend(
    install_root: Path, version: str, os_name: str, arch: str, backend: str
) -> Build | None:
    """The checked build in ``<version>-<os>-<arch>-<backend>/``; None if it is not installed.

    A folder that exists but holds no server, whose server resolves outside the install root, or
    whose marker is missing or names another version or backend raises ``LlamaInstallError``: a
    damaged or foreign install is reported, never skipped.
    """
    name = build_dir_name(version, os_name, arch, backend)
    if not _plain_name(name):
        raise LlamaInstallError(f"llama.cpp install folder {name!r} is not a plain name")
    folder = install_root / name
    if not folder.is_dir():
        return None
    server = find_server(folder)
    if server is None:
        raise LlamaInstallError(f"{folder} holds no llama-server; the install is incomplete")
    rel = server.relative_to(folder).as_posix()
    try:
        checked = checked_server(install_root, name, rel, str(folder))
    except ActiveRecordError as exc:
        raise LlamaInstallError(str(exc)) from exc
    return Build(backend, checked, _marker_pinned(install_root, folder, version, backend))


def most_capable_install(
    install_root: Path,
    version: str,
    os_name: str,
    arch: str,
    assets: Iterable[tuple[str, str, str]],
) -> Build | None:
    """The first usable non-CPU build for ``os_name``/``arch``, else the CPU build, else None.

    ``assets`` are the ``(os, arch, backend)`` of the ``assets`` in ``tools/llama.yaml``, in file
    order: that order decides between two installed GPU builds. For hardware detection, which
    runs the build: a damaged or foreign build (``install_for_backend`` raises) and an unpinned
    one are skipped, never asked.
    """
    backends = list(
        dict.fromkeys(backend for os_, arch_, backend in assets if (os_, arch_) == (os_name, arch))
    )
    gpu_first = [b for b in backends if b != CPU_BACKEND] + [
        b for b in backends if b == CPU_BACKEND
    ]
    for backend in gpu_first:
        try:
            build = install_for_backend(install_root, version, os_name, arch, backend)
        except LlamaInstallError:
            continue
        if build is not None and build.pinned:
            return build
    return None
