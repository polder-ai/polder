#!/usr/bin/env python3
"""Install the pinned llama.cpp release (``llama-server``) for this machine.

Polder ships no llama.cpp binaries. This operator tool downloads the release
archive pinned in ``tools/llama.yaml`` from the official llama.cpp GitHub
releases, verifies its SHA256 against the pin before anything is extracted, and
unpacks it under the install directory (default ``runtime/llama.cpp``, which is
gitignored)::

    uv run python tools/setup-llama.py                    # detect OS, arch, and backend
    uv run python tools/setup-llama.py --backend vulkan   # pick a GPU backend explicitly
    uv run python tools/setup-llama.py --profile strix-halo-128gb
    uv run python tools/setup-llama.py --archive ./llama-<version>-bin-ubuntu-x64.tar.gz
    uv run python tools/setup-llama.py --list
    uv run python tools/setup-llama.py --active-server    # print the installed server as JSON

The backend comes from ``--backend``, else from ``profile.llama.backend`` of the
active profile (``--profile`` or ``POLDER_PROFILE``), else from the platform
default (``metal`` on Apple Silicon, ``cpu`` elsewhere).

``--archive`` installs from a file you copied in yourself, for air-gapped
machines. The same SHA256 check applies.

Result: ``<install_dir>/<version>-<os>-<arch>-<backend>/`` holds the release,
``<install_dir>/active.json`` records which install is active and where its
``llama-server`` lives, and on Linux and macOS ``<install_dir>/current`` is a
symlink to the directory that contains ``llama-server`` (the systemd units use
it). Re-running is cheap: an install whose recorded checksum matches the pin is
reused.

This tool reaches the network (github.com) only when it downloads; the services
never do. An archive without a pinned SHA256 is refused unless
``--allow-unpinned`` is given, which prints a loud warning and the computed hash
so you can pin it.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import re
import shutil
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "tools" / "llama.yaml"
ALLOWED_DOWNLOAD_HOSTS = frozenset({"github.com"})
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MARKER_FILE = ".polder-llama.json"
ACTIVE_FILE = "active.json"
SERVER_NAMES = ("llama-server", "llama-server.exe")
CHUNK = 1024 * 1024


class LlamaSetupError(RuntimeError):
    """The release could not be selected, fetched, verified, or extracted."""


class ChecksumMismatchError(LlamaSetupError):
    """The archive's SHA256 differs from the pin."""


class UnpinnedArchiveError(LlamaSetupError):
    """The asset has no pinned SHA256 and ``--allow-unpinned`` was not given."""


class ActiveRecordError(LlamaSetupError):
    """``active.json`` is malformed, escapes the install directory, or names a missing binary."""


@dataclass(frozen=True)
class Asset:
    """One downloadable release archive for an OS, architecture, and backend."""

    os: str
    arch: str
    backend: str
    name: str
    sha256: str | None
    size: int | None = None


@dataclass(frozen=True)
class LlamaConfig:
    """The parsed ``llama.yaml``."""

    version: str
    url_template: str
    install_dir: Path
    assets: tuple[Asset, ...]

    def url_for(self, asset: Asset) -> str:
        return self.url_template.format(version=self.version, name=asset.name)


def info(message: str) -> None:
    print(f"[setup-llama] {message}", flush=True)


def warn(message: str) -> None:
    print(f"[setup-llama] WARNING: {message}", file=sys.stderr, flush=True)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def _resolve(path: str | Path, root: Path = REPO_ROOT) -> Path:
    candidate = Path(path).expanduser()
    return candidate if candidate.is_absolute() else (root / candidate)


def _parse_sha256(raw: Any, where: str) -> str | None:
    if raw is None:
        return None
    value = str(raw).strip().lower()
    if not SHA256_RE.match(value):
        raise LlamaSetupError(
            f"{where}: sha256 must be 64 hex characters or null, not {raw!r}. "
            "Never guess a hash: leave it null until you have read it from the release."
        )
    return value


def load_config(path: Path, root: Path = REPO_ROOT) -> LlamaConfig:
    """Parse and validate ``llama.yaml``."""
    try:
        import yaml
    except ImportError as exc:
        raise LlamaSetupError(
            "PyYAML is missing. Run `uv sync --all-packages`, then "
            "`uv run python tools/setup-llama.py`."
        ) from exc
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise LlamaSetupError(f"cannot read {path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise LlamaSetupError(f"{path}: the top level must be a mapping")

    version = str(raw.get("version", "")).strip()
    template = str(raw.get("url_template", "")).strip()
    if not version or not template:
        raise LlamaSetupError(f"{path}: `version` and `url_template` are required")

    assets: list[Asset] = []
    for index, item in enumerate(raw.get("assets") or []):
        where = f"{path}: assets[{index}]"
        if not isinstance(item, dict):
            raise LlamaSetupError(f"{where} must be a mapping")
        try:
            asset = Asset(
                os=str(item["os"]).strip().lower(),
                arch=str(item["arch"]).strip().lower(),
                backend=str(item["backend"]).strip().lower(),
                name=str(item["name"]).strip(),
                sha256=_parse_sha256(item.get("sha256"), where),
                size=int(item["size"]) if item.get("size") is not None else None,
            )
        except KeyError as exc:
            raise LlamaSetupError(f"{where}: missing key {exc}") from exc
        if "/" in asset.name or "\\" in asset.name:
            raise LlamaSetupError(f"{where}: name must be a plain file name")
        assets.append(asset)
    if not assets:
        raise LlamaSetupError(f"{path}: no `assets` listed")

    return LlamaConfig(
        version=version,
        url_template=template,
        install_dir=_resolve(str(raw.get("install_dir") or "runtime/llama.cpp"), root),
        assets=tuple(assets),
    )


# ---------------------------------------------------------------------------
# Platform and backend selection
# ---------------------------------------------------------------------------


def detect_platform() -> tuple[str, str]:
    """Return (os, arch) in the vocabulary of ``llama.yaml``."""
    if sys.platform.startswith("linux"):
        os_name = "linux"
    elif sys.platform == "darwin":
        os_name = "macos"
    elif sys.platform == "win32":
        os_name = "windows"
    else:
        raise LlamaSetupError(f"unsupported platform {sys.platform!r}")
    machine = platform.machine().lower()
    if machine in ("x86_64", "amd64", "x64"):
        arch = "x86_64"
    elif machine in ("arm64", "aarch64"):
        arch = "arm64"
    else:
        raise LlamaSetupError(f"unsupported CPU architecture {machine!r}")
    return os_name, arch


def default_backend(os_name: str, arch: str) -> str:
    """Metal on Apple Silicon (the only macOS arm64 build), CPU elsewhere."""
    return "metal" if (os_name, arch) == ("macos", "arm64") else "cpu"


def profile_backend(profile_id: str | None) -> str | None:
    """``profile.llama.backend`` of the given (or active) profile, if any."""
    try:
        from polder_sdk.profile import ProfileError, load_active_profile, load_profile
    except ImportError:
        return None
    try:
        profile = load_profile(profile_id) if profile_id else load_active_profile()
    except ProfileError as exc:
        raise LlamaSetupError(str(exc)) from exc
    if profile is None:
        return None
    block = profile.runtime.get("llama") or {}
    backend = str(block.get("backend", "")).strip().lower() if isinstance(block, dict) else ""
    return backend or None


def select_asset(config: LlamaConfig, os_name: str, arch: str, backend: str) -> Asset:
    """Return the asset for this machine or raise with the available choices.

    ``cpu`` means "no GPU acceleration required", not "a build without GPU support". Where the
    platform ships no separate CPU build (macOS on Apple Silicon only has the Metal build, which
    also runs on the CPU), a ``cpu`` request falls back to the platform's default build. Explicit
    GPU backends never fall back.
    """
    for asset in config.assets:
        if (asset.os, asset.arch, asset.backend) == (os_name, arch, backend):
            return asset
    fallback = default_backend(os_name, arch)
    if backend == "cpu" and fallback != "cpu":
        for asset in config.assets:
            if (asset.os, asset.arch, asset.backend) == (os_name, arch, fallback):
                info(
                    f"no separate CPU build for {os_name}/{arch}; using the '{fallback}' build, "
                    "which also runs on the CPU"
                )
                return asset
    choices = ", ".join(
        sorted({a.backend for a in config.assets if (a.os, a.arch) == (os_name, arch)})
    )
    raise LlamaSetupError(
        f"no llama.cpp {config.version} asset for {os_name}/{arch} with backend '{backend}'. "
        f"Backends listed for this platform: {choices or '(none)'}"
    )


# ---------------------------------------------------------------------------
# Checksums
# ---------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(CHUNK), b""):
            digest.update(chunk)
    return digest.hexdigest()


def unpinned_banner(name: str, actual: str) -> str:
    bar = "!" * 78
    return "\n".join(
        [
            bar,
            f"!! UNVERIFIED BINARY: {name} has no SHA256 pin in llama.yaml.",
            "!! --allow-unpinned is set, so it is installed WITHOUT integrity checking.",
            f"!! Computed SHA256: {actual}",
            "!! Compare it with the digest on the GitHub release page, then pin it.",
            bar,
        ]
    )


def verify_checksum(path: Path, expected: str | None, *, allow_unpinned: bool) -> str:
    """Hash ``path`` and compare it with ``expected``.

    Returns the computed digest. Raises ``ChecksumMismatchError`` on a mismatch
    and ``UnpinnedArchiveError`` when there is no pin and unpinned archives are
    not allowed. With ``allow_unpinned`` an unpinned archive passes with a loud
    warning on stderr.
    """
    actual = sha256_file(path)
    if expected is None:
        if not allow_unpinned:
            raise UnpinnedArchiveError(
                f"{path.name} has no pinned SHA256 in llama.yaml (computed {actual}). "
                "Pin it from the release page, or pass --allow-unpinned to install it "
                "unverified."
            )
        print(unpinned_banner(path.name, actual), file=sys.stderr, flush=True)
        return actual
    if actual != expected.lower():
        raise ChecksumMismatchError(
            f"SHA256 mismatch for {path.name}: expected {expected}, got {actual}. "
            "Refusing to install a tampered or different release."
        )
    return actual


# ---------------------------------------------------------------------------
# Download and extraction
# ---------------------------------------------------------------------------


def check_url(url: str) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_DOWNLOAD_HOSTS:
        raise LlamaSetupError(
            f"refusing to download from {url}: only https://github.com release URLs are allowed"
        )


def download(url: str, dest: Path, expected_size: int | None = None) -> None:
    """Stream ``url`` to ``dest`` (GitHub redirects to its asset CDN)."""
    check_url(url)
    dest.parent.mkdir(parents=True, exist_ok=True)
    request = urllib.request.Request(url, headers={"User-Agent": "polder-setup-llama"})
    received = 0
    with urllib.request.urlopen(request, timeout=60) as response, dest.open("wb") as out:
        for chunk in iter(lambda: response.read(CHUNK), b""):
            out.write(chunk)
            received += len(chunk)
    if expected_size is not None and received != expected_size:
        raise LlamaSetupError(
            f"download of {url} is {received} bytes, expected {expected_size}; incomplete?"
        )


def _within(base: Path, candidate: Path) -> bool:
    try:
        candidate.resolve().relative_to(base.resolve())
    except ValueError:
        return False
    return True


def safe_extract(archive: Path, dest: Path) -> None:
    """Extract a .zip or .tar.gz into ``dest``, refusing entries that escape it."""
    dest.mkdir(parents=True, exist_ok=True)
    name = archive.name.lower()
    if name.endswith(".zip"):
        with zipfile.ZipFile(archive) as zf:
            for member in zf.namelist():
                if Path(member).is_absolute() or not _within(dest, dest / member):
                    raise LlamaSetupError(f"{archive.name}: unsafe path in archive: {member}")
            zf.extractall(dest)
        return
    if name.endswith((".tar.gz", ".tgz", ".tar.xz", ".tar")):
        with tarfile.open(archive) as tf:
            try:
                # The "data" filter rejects absolute paths, '..', links that leave
                # dest, and device files, and strips setuid/setgid bits.
                tf.extractall(dest, filter="data")
            except tarfile.FilterError as exc:
                raise LlamaSetupError(f"{archive.name}: unsafe archive entry: {exc}") from exc
        return
    raise LlamaSetupError(f"{archive.name}: unsupported archive type")


def find_server(directory: Path) -> Path | None:
    """Locate ``llama-server`` (or ``llama-server.exe``) inside an install."""
    matches = sorted(
        (p for p in directory.rglob("*") if p.is_file() and p.name in SERVER_NAMES),
        key=lambda p: len(p.parts),
    )
    return matches[0] if matches else None


# ---------------------------------------------------------------------------
# Install
# ---------------------------------------------------------------------------


def install_dir_name(config: LlamaConfig, asset: Asset) -> str:
    return f"{config.version}-{asset.os}-{asset.arch}-{asset.backend}"


def _read_marker(target: Path) -> dict[str, Any] | None:
    try:
        data = json.loads((target / MARKER_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _activate(install_root: Path, target: Path, server: Path, record: dict[str, Any]) -> None:
    """Record the active install and point ``current`` at its binary directory."""
    record = {**record, "dir": target.name, "server": server.relative_to(target).as_posix()}
    (install_root / ACTIVE_FILE).write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    if os.name == "nt":
        return
    link = install_root / "current"
    if link.is_symlink() or link.exists():
        if not link.is_symlink():
            warn(f"{link} exists and is not a symlink; leaving it alone")
            return
        link.unlink()
    link.symlink_to(server.parent.relative_to(install_root), target_is_directory=True)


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

    if (
        dir_name in (".", "..")
        or any(char in dir_name for char in "/\\:")
        or PureWindowsPath(dir_name).anchor
    ):
        raise ActiveRecordError(f"{path}: `dir` must be a single directory name, not {dir_name!r}")
    parts = server_rel.replace("\\", "/").split("/")
    if (
        server_rel.startswith(("/", "\\"))
        or ":" in server_rel
        or PureWindowsPath(server_rel).anchor
        or any(part in ("", ".", "..") for part in parts)
    ):
        raise ActiveRecordError(
            f"{path}: `server` must be a relative path without '..', not {server_rel!r}"
        )

    root = install_root.resolve()
    server = (root / dir_name / Path(*parts)).resolve()
    if not _within(root, server):
        raise ActiveRecordError(f"{path}: `server` resolves outside the install directory {root}")
    names = {name.lower() for name in SERVER_NAMES} if os.name == "nt" else set(SERVER_NAMES)
    if (server.name.lower() if os.name == "nt" else server.name) not in names:
        raise ActiveRecordError(
            f"{path}: `server` must name {' or '.join(SERVER_NAMES)}, not {server.name!r}"
        )
    if not server.is_file():
        raise ActiveRecordError(f"{path}: the recorded llama-server does not exist: {server}")
    return {
        "server": str(server),
        "backend": backend,
        "version": version,
        "pinned": record.get("pinned") is True,
    }


def install(
    config: LlamaConfig,
    asset: Asset,
    *,
    install_root: Path | None = None,
    archive: Path | None = None,
    allow_unpinned: bool = False,
    force: bool = False,
) -> Path:
    """Fetch (or take ``archive``), verify, extract, and activate ``asset``.

    Returns the path of ``llama-server``. Nothing is extracted unless the
    checksum check passed.
    """
    root = install_root or config.install_dir
    target = root / install_dir_name(config, asset)
    record = {"version": config.version, "asset": asset.name, "backend": asset.backend}

    marker = _read_marker(target)
    if marker and not force and asset.sha256 and marker.get("sha256") == asset.sha256:
        server = find_server(target)
        if server is not None:
            info(f"{target.name} already installed and verified; reusing it (--force reinstalls)")
            _activate(root, target, server, {**record, "sha256": asset.sha256, "pinned": True})
            return server

    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".llama-", dir=root) as scratch:
        scratch_dir = Path(scratch)
        if archive is None:
            fetched = scratch_dir / asset.name
            url = config.url_for(asset)
            info(f"downloading {url}")
            download(url, fetched, asset.size)
        else:
            fetched = archive
            info(f"using local archive {archive}")
            if archive.name != asset.name:
                warn(f"archive name {archive.name} differs from the pinned asset {asset.name}")

        actual = verify_checksum(fetched, asset.sha256, allow_unpinned=allow_unpinned)
        if asset.sha256:
            info(f"SHA256 verified against the pin: {actual}")

        staging = scratch_dir / "extract"
        safe_extract(fetched, staging)
        server = find_server(staging)
        if server is None:
            raise LlamaSetupError(
                f"{asset.name} contains no llama-server binary; the release layout may have "
                "changed. Inspect the archive manually."
            )
        marker_data = {**record, "sha256": actual, "pinned": asset.sha256 is not None}
        (staging / MARKER_FILE).write_text(json.dumps(marker_data, indent=2) + "\n", "utf-8")

        if target.exists():
            shutil.rmtree(target)
        shutil.move(str(staging), str(target))

    server = find_server(target)
    if server is None:  # pragma: no cover - moved tree lost the binary
        raise LlamaSetupError(f"llama-server vanished from {target}")
    _activate(root, target, server, marker_data)
    return server


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_assets(config: LlamaConfig) -> None:
    info(f"llama.cpp {config.version}; install dir {config.install_dir}")
    for asset in config.assets:
        pin = asset.sha256 or "NOT PINNED"
        print(f"  {asset.os:<8} {asset.arch:<7} {asset.backend:<7} {asset.name}  sha256={pin}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download, verify, and install the pinned llama.cpp release.",
    )
    parser.add_argument("--config", default=str(DEFAULT_CONFIG), help="path to llama.yaml")
    parser.add_argument(
        "--install-dir",
        default=None,
        help="where releases are unpacked (default: install_dir from llama.yaml)",
    )
    parser.add_argument(
        "--backend",
        default=None,
        help="cpu, vulkan, metal, ... (default: profile.llama.backend, else platform default)",
    )
    parser.add_argument(
        "--profile",
        default=None,
        help="system profile whose llama.backend to use (default: POLDER_PROFILE)",
    )
    parser.add_argument(
        "--archive",
        default=None,
        help="install from this local archive instead of downloading (air-gapped machines)",
    )
    parser.add_argument(
        "--allow-unpinned",
        action="store_true",
        help="install an asset whose sha256 is null, UNVERIFIED, with a loud warning",
    )
    parser.add_argument("--force", action="store_true", help="reinstall even if already present")
    parser.add_argument("--list", action="store_true", help="list the pinned assets and exit")
    parser.add_argument(
        "--active-server",
        action="store_true",
        help=(
            "print the installed llama-server as one JSON line ({} if none) and exit; "
            "read-only, never downloads"
        ),
    )
    args = parser.parse_args(argv)

    try:
        config = load_config(Path(args.config))
        if args.active_server:
            root = _resolve(args.install_dir) if args.install_dir else config.install_dir
            print(json.dumps(active_server(root) or {}), flush=True)
            return 0
        if args.list:
            _print_assets(config)
            return 0
        os_name, arch = detect_platform()
        backend = (
            (args.backend or "").strip().lower()
            or profile_backend(args.profile)
            or default_backend(os_name, arch)
        )
        asset = select_asset(config, os_name, arch, backend)
        info(f"llama.cpp {config.version} for {os_name}/{arch}, backend {backend}: {asset.name}")
        server = install(
            config,
            asset,
            install_root=_resolve(args.install_dir) if args.install_dir else None,
            archive=_resolve(args.archive, Path.cwd()) if args.archive else None,
            allow_unpinned=args.allow_unpinned,
            force=args.force,
        )
    except LlamaSetupError as exc:
        print(f"[setup-llama] ERROR: {exc}", file=sys.stderr, flush=True)
        return 1
    except OSError as exc:
        print(f"[setup-llama] ERROR: {exc}", file=sys.stderr, flush=True)
        return 1

    info(f"llama-server: {server}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
