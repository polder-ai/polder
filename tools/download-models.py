#!/usr/bin/env python3
"""Download and verify the models listed in ``tools/models.yaml``.

Operator tool: run it once per machine, and again when a model changes. The
services themselves never download anything at runtime.

Commands::

    uv run python tools/download-models.py list                         # inventory + licenses
    uv run python tools/download-models.py download --profile cpu-16gb  # fetch + verify
    uv run python tools/download-models.py verify --only qwen3.5-4b-q4_k_m
    uv run python tools/download-models.py compute                      # print SHA256 of files

Why pinning matters: llama.cpp parses GGUF metadata at load time, and parser
bugs in that code path have been security issues before, so a swapped model
file can be an attack vector. Every ``gguf`` entry carries a SHA256 pin; a
download that does not match is deleted, and ``verify`` (wired into the
inference-server units as ``ExecStartPre=``) fails so the server never starts on
an unverified file.

Licenses: every entry names its license. Entries with a ``license_warning``
(non-commercial or otherwise restricted terms) are refused unless you pass
``--accept-license <license-id or model name>`` after reading the terms.

Kinds: ``gguf`` files are fetched over HTTPS from huggingface.co at the pinned
revision. ``hf`` snapshots are fetched into the Hugging Face cache through
``huggingface_hub`` (installed with the local-models, local-embeddings, or model
extras); an entry's ``allow_patterns`` limits the download to the files a service
loads. ``ollama`` tags are pulled by ``tools/setup-ollama.py``.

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
"""

from __future__ import annotations

import argparse
import hashlib
import os
import re
import sys
import urllib.parse
import urllib.request
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, BinaryIO

REPO_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONFIG = REPO_ROOT / "tools" / "models.yaml"
KINDS = ("gguf", "hf", "ollama")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
HF_HOST = "huggingface.co"
CHUNK = 8 * 1024 * 1024


class ModelConfigError(ValueError):
    """``models.yaml`` is missing, unparseable, or has an invalid entry."""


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

    @property
    def restricted(self) -> bool:
        """True when the license needs explicit acceptance before download."""
        return bool(self.license_warning)

    @property
    def model_card(self) -> str:
        if self.kind == "ollama":
            return f"https://ollama.com/library/{self.repo_id}"
        return f"https://{HF_HOST}/{self.repo_id}"

    def wanted_by(self, profile_id: str) -> bool:
        """Untagged entries belong on every machine; tagged ones where listed."""
        return not profile_id or not self.profiles or profile_id in self.profiles


def _optional_str(value: Any) -> str | None:
    text = "" if value is None else str(value).strip()
    return text or None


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
    cache_ref = _optional_str(raw.get("cache_ref"))
    if (patterns or cache_ref) and kind != "hf":
        raise ModelConfigError(f"{name}: allow_patterns and cache_ref apply to hf entries only")
    if cache_ref and not _optional_str(raw.get("revision")):
        raise ModelConfigError(f"{name}: cache_ref needs a pinned `revision`")

    target: Path | None = None
    filename = _optional_str(raw.get("filename")) or ""
    if kind == "gguf":
        target_raw = _optional_str(raw.get("target_path"))
        if not filename or not target_raw:
            raise ModelConfigError(f"{name}: gguf entries need `filename` and `target_path`")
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
        revision=_optional_str(raw.get("revision")),
        target_path=target,
        sha256=sha256,
        size=int(raw["size"]) if raw.get("size") is not None else None,
        license_warning=_optional_str(raw.get("license_warning")),
        license_note=_optional_str(raw.get("license_note")),
        profiles=tuple(str(p) for p in (raw.get("profiles") or [])),
        allow_patterns=tuple(item.strip() for item in patterns),
        cache_ref=cache_ref,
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
# Download
# ---------------------------------------------------------------------------


def gguf_url(entry: ModelEntry) -> str:
    revision = urllib.parse.quote(entry.revision or "main", safe="")
    filename = urllib.parse.quote(entry.filename)
    return f"https://{HF_HOST}/{entry.repo_id}/resolve/{revision}/{filename}"


def open_part_file(dest: Path) -> BinaryIO:
    """Create ``dest`` afresh for writing, never through a link planted in its place.

    A leftover ``.part`` (or a symbolic link with that name) is removed first; the new file is
    created exclusively and, where the OS supports it, without following links.
    """
    dest.unlink(missing_ok=True)
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(dest, flags, 0o644), "wb")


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


def _fetch(url: str, dest: Path) -> None:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or parsed.hostname != HF_HOST:
        raise ModelConfigError(f"refusing to download from {url}: only https://{HF_HOST}")
    request = urllib.request.Request(url, headers={"User-Agent": "polder-download-models"})
    token = os.environ.get("HF_TOKEN", "").strip()
    if token:
        # Unredirected: the token goes to huggingface.co, not to the CDN.
        request.add_unredirected_header("Authorization", f"Bearer {token}")
    dest.parent.mkdir(parents=True, exist_ok=True)
    received = 0
    last_report = 0
    with urllib.request.urlopen(request, timeout=60) as response, open_part_file(dest) as out:
        total = int(response.headers.get("Content-Length") or 0)
        for chunk in iter(lambda: response.read(CHUNK), b""):
            out.write(chunk)
            received += len(chunk)
            if total and received - last_report >= total // 20:
                last_report = received
                print(f"\r  {received * 100 // total:3d}%  {received / 1e9:6.2f} GB", end="")
    if total:
        print()


def download_gguf(entry: ModelEntry, *, allow_unpinned: bool) -> bool:
    """Fetch one GGUF, verify it, and move it into place. Returns success."""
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
            return True
        if entry.sha256 is not None:
            print(f"[download] {entry.name}: on-disk file does not match the pin; re-downloading")

    url = gguf_url(entry)
    partial = target.with_name(target.name + ".part")
    print(f"[download] {entry.name}: {url}")
    try:
        _fetch(url, partial)
        ok, actual = checksum_ok(partial, entry.sha256)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    if entry.sha256 is None:
        bar = "!" * 78
        print(
            f"{bar}\n!! UNVERIFIED MODEL: {entry.name} has no sha256 pin; --allow-unpinned "
            f"is set.\n!! Computed SHA256: {actual}\n!! Compare it with the repository file "
            f"listing, then pin it in models.yaml.\n{bar}",
            file=sys.stderr,
        )
    elif not ok:
        partial.unlink(missing_ok=True)
        print(
            f"[download] {entry.name}: SHA256 MISMATCH (expected {entry.sha256}, got {actual}). "
            "The download was deleted.",
            file=sys.stderr,
        )
        return False
    os.replace(partial, target)
    print(f"[download] {entry.name}: SHA256 {actual} {'verified' if ok else '(unpinned)'}")
    return True


def download_hf(entry: ModelEntry) -> bool:
    """Fetch a repository snapshot into the Hugging Face cache."""
    try:
        # The services run with HF_HUB_OFFLINE=1; this explicit download must not.
        os.environ["HF_HUB_OFFLINE"] = "0"
        from huggingface_hub import snapshot_download
    except ImportError:
        print(
            f"[download] {entry.name}: huggingface_hub is not installed. Install the extra that "
            "uses this model (for example `uv sync --all-packages --extra model`), or run "
            f"`uv run hf download {entry.repo_id} --revision {entry.revision or 'main'}`.",
            file=sys.stderr,
        )
        return False
    scope = f" ({len(entry.allow_patterns)} files)" if entry.allow_patterns else ""
    print(f"[download] {entry.name}: snapshot {entry.repo_id}@{entry.revision or 'main'}{scope}")
    snapshot_download(
        repo_id=entry.repo_id,
        revision=entry.revision,
        allow_patterns=list(entry.allow_patterns) or None,
    )
    record_cache_ref(entry)
    return True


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
    """Whether the pinned snapshot is cached, with every file named in ``allow_patterns``."""
    snapshots = _hf_repo_dir(entry) / "snapshots"
    if entry.revision:
        snapshot = snapshots / entry.revision
        if not snapshot.is_dir():
            return False
        # Plain file names can be checked; glob patterns cannot be told apart from a miss.
        named = [item for item in entry.allow_patterns if not set(item) & set("*?[")]
        if not all((snapshot / item).exists() for item in named):
            return False
        if entry.cache_ref:
            ref_path = _hf_repo_dir(entry) / "refs" / entry.cache_ref
            return ref_path.is_file() and ref_path.read_text(encoding="utf-8").strip() == (
                entry.revision
            )
        return True
    return snapshots.is_dir() and any(snapshots.iterdir())


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------


def cmd_list(entries: Sequence[ModelEntry]) -> int:
    for entry in entries:
        pin = entry.sha256 or ("not pinned" if entry.kind == "gguf" else "n/a")
        where = ", ".join(entry.profiles) or "every profile"
        print(f"{entry.name}  [{entry.kind}] {entry.repo_id}  sha256: {pin}  profiles: {where}")
        print(f"  license {entry.license} ({entry.model_card})")
        for line in license_lines(entry)[1:]:
            print(line)
    return 0


def cmd_download(
    entries: Sequence[ModelEntry], *, accepted: Sequence[str], allow_unpinned: bool
) -> int:
    for entry in entries:
        for line in license_lines(entry):
            print(f"[license] {line}")
    refused = refused_by_license(entries, accepted)
    if refused:
        for entry in refused:
            print(f"[license] REFUSED: {license_refusal_message(entry)}", file=sys.stderr)
        print("[download] nothing was downloaded.", file=sys.stderr)
        return 2

    rc = 0
    for entry in entries:
        if entry.kind == "gguf":
            ok = download_gguf(entry, allow_unpinned=allow_unpinned)
        elif entry.kind == "hf":
            ok = download_hf(entry)
        else:
            print(
                f"[download] {entry.name}: Ollama tag {entry.repo_id}; pull it with "
                "`uv run python tools/setup-ollama.py`"
            )
            ok = True
        rc = rc or (0 if ok else 1)
    return rc


def cmd_verify(entries: Sequence[ModelEntry]) -> int:
    rc = 0
    for entry in entries:
        if entry.kind == "ollama":
            print(f"[verify] {entry.name}: Ollama tag, verified by Ollama itself")
            continue
        if entry.kind == "hf":
            present = hf_snapshot_present(entry)
            print(f"[verify] {entry.name}: snapshot {'present' if present else 'MISSING'}")
            rc = rc or (0 if present else 1)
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


def cmd_compute(entries: Sequence[ModelEntry]) -> int:
    for entry in entries:
        if entry.kind != "gguf" or entry.target_path is None:
            continue
        if not entry.target_path.is_file():
            print(f"{entry.name}: MISSING ({entry.target_path})", file=sys.stderr)
            continue
        print(f"{entry.name}: {sha256_of(entry.target_path)}  # {entry.target_path}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Download and verify the models listed in tools/models.yaml.",
    )
    parser.add_argument("command", choices=("list", "download", "verify", "compute"))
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
        help="download gguf entries whose sha256 is null, UNVERIFIED, with a loud warning",
    )
    args = parser.parse_args(argv)

    profile_id = (args.profile or os.environ.get("POLDER_PROFILE", "")).strip()
    try:
        models_dir = models_location()
        entries = select_entries(
            load_entries(Path(args.config), models_dir=models_dir), profile_id, args.only
        )
    except ModelConfigError as exc:
        print(f"[models] ERROR: {exc}", file=sys.stderr)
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
    if args.command == "download":
        return cmd_download(
            entries, accepted=args.accept_license, allow_unpinned=args.allow_unpinned
        )
    if args.command == "verify":
        return cmd_verify(entries)
    return cmd_compute(entries)


if __name__ == "__main__":
    raise SystemExit(main())
