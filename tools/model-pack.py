#!/usr/bin/env python3
"""Build and import offline model packs: the air-gapped alternative to a download (ADR 0008).

Commands::

    uv run python tools/model-pack.py create --profile cpu-16gb --out polder-models.zip
    uv run python tools/model-pack.py import polder-models.zip

``create`` runs on a machine that has the models already (``tools/download-models.py download``
or an earlier import). It packs the GGUF files and the Hugging Face snapshot files the profile
needs into one zip file, stored uncompressed, with a ``manifest.json`` that lists every file
with its size and SHA256, and the ``tools/models.yaml`` entries with their pinned revisions.
A file that does not match its pin stops the pack.

``import`` trusts the local ``tools/models.yaml``, not the pack. Before it writes anything it
refuses a pack with an unsafe member name (``..``, an absolute path, a backslash, a drive
letter, a Windows device name), a symbolic link, a folder or other non-file entry, an encrypted
or compressed member, a file the manifest does not list, a size that differs from the
inventory, a model or revision the inventory does not pin, a hash that differs from the
inventory's pin, an incomplete snapshot, or more data than the disk has room for. Files the
inventory does not pin need ``--allow-unpinned`` and are then checked against the manifest's
hash. Each file is then extracted to a ``.part`` beside its destination, hashed, and moved into
place only when it matches: GGUF files into the models folder, snapshot files into the Hugging
Face cache layout with its ``refs``, exactly where a download puts them.

The tool never opens a network connection. It uses the standard library, plus the inventory
parser of ``tools/download-models.py`` (PyYAML, installed by ``uv sync``). See
docs/operations/model-downloads.md.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import shutil
import stat
import sys
import zipfile
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from types import ModuleType
from typing import IO, Any

TOOLS_DIR = Path(__file__).resolve().parent
PACK_FORMAT = "polder-model-pack"
PACK_VERSION = 1
MANIFEST_NAME = "manifest.json"
MANIFEST_LIMIT = 16 * 1024 * 1024
#: Fixed timestamps keep two packs of the same files byte-identical.
ZIP_DATE = (1980, 1, 1, 0, 0, 0)
CHUNK = 8 * 1024 * 1024
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _load_download_models() -> ModuleType:
    """Import tools/download-models.py (hyphenated, so not importable by name)."""
    spec = importlib.util.spec_from_file_location(
        "download_models", TOOLS_DIR / "download-models.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("cannot load tools/download-models.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules.setdefault(spec.name, module)
    spec.loader.exec_module(module)
    return module


dm = _load_download_models()


class PackError(Exception):
    """The pack cannot be built, or is refused on import.

    ``code`` names the reason for the setup wizard, which says it in the page language
    (``setup.job.errors.<code>``), and ``params`` the values it names; the message stays the
    English text. An import error without a code is reported as ``pack_damaged``.
    """

    def __init__(self, message: str, code: str | None = None, **params: Any) -> None:
        super().__init__(message)
        self.code = code
        self.params: dict[str, Any] = params


@dataclass(frozen=True)
class PackFile:
    """One file in a pack, as ``manifest.json`` lists it."""

    #: Name inside the zip file; only a lookup key, never a destination.
    member: str
    #: The ``tools/models.yaml`` entry it belongs to.
    model: str
    kind: str
    #: gguf: the file name in the repository; hf: the path in the repository.
    path: str
    size: int
    sha256: str


def member_name(entry: Any, path: str) -> str:
    if entry.kind == "gguf":
        return f"gguf/{entry.name}/{path}"
    return f"hf/{entry.repo_id}/{entry.revision}/{path}"


def entry_record(entry: Any) -> dict[str, Any]:
    """The inventory fields a pack carries (no local paths: a pack may travel)."""
    record: dict[str, Any] = {
        "name": entry.name,
        "kind": entry.kind,
        "repo_id": entry.repo_id,
        "revision": entry.revision,
        "license": entry.license,
    }
    if entry.kind == "gguf":
        record.update(filename=entry.filename, sha256=entry.sha256)
    else:
        record.update(
            allow_patterns=list(entry.allow_patterns),
            cache_ref=entry.cache_ref,
            files=[{"path": path, "sha256": digest} for path, digest in entry.files],
        )
    return record


def _zip_info(name: str) -> zipfile.ZipInfo:
    info = zipfile.ZipInfo(name, date_time=ZIP_DATE)
    info.compress_type = zipfile.ZIP_STORED  # model weights do not compress
    info.external_attr = (stat.S_IFREG | 0o644) << 16
    return info


def _copy_hashed(source: IO[bytes], target: IO[bytes], limit: int | None = None) -> tuple[int, str]:
    digest = hashlib.sha256()
    size = 0
    for chunk in iter(lambda: source.read(CHUNK), b""):
        size += len(chunk)
        if limit is not None and size > limit:
            raise PackError("a file in the pack is larger than its manifest says")
        target.write(chunk)
        digest.update(chunk)
    return size, digest.hexdigest()


# ---------------------------------------------------------------------------
# create
# ---------------------------------------------------------------------------


def _pack_plan(
    entries: Sequence[Any], *, allow_unpinned: bool
) -> tuple[list[tuple[Any, str, Path, str | None]], list[str]]:
    """(entry, path, source file, pin) for every file to pack, and what stops the pack."""
    plan: list[tuple[Any, str, Path, str | None]] = []
    problems: list[str] = []
    for entry in entries:
        if entry.kind == "ollama":
            print(
                f"[model-pack] {entry.name}: Ollama tag {entry.repo_id} is not packed; "
                "Ollama keeps its own model store"
            )
            continue
        if entry.kind == "gguf":
            if entry.sha256 is None and not allow_unpinned:
                problems.append(f"{entry.name}: no sha256 pinned (pass --allow-unpinned)")
            if not entry.target_path.is_file():
                problems.append(f"{entry.name}: missing {entry.target_path}; download it first")
                continue
            plan.append((entry, entry.filename, entry.target_path, entry.sha256))
            continue
        if not entry.files and not allow_unpinned:
            problems.append(f"{entry.name}: no `files:` hashes pinned (pass --allow-unpinned)")
        snapshot = dm.hf_snapshot_dir(entry)
        paths = dm.local_hf_files(entry)
        if not paths:
            problems.append(f"{entry.name}: snapshot {snapshot} is missing; download it first")
        pins = entry.file_pins
        for path in paths:
            source = dm.cached_file(entry, path)
            if source is None:
                problems.append(
                    f"{entry.name}: {snapshot / path} is missing or points outside its cache "
                    "folder; download it again"
                )
            else:
                plan.append((entry, path, source, pins.get(path)))
    return plan, problems


def create_pack(
    entries: Sequence[Any],
    out: Path,
    *,
    profile: str,
    allow_unpinned: bool = False,
    progress: Any = None,
) -> int:
    """Write a pack of ``entries`` to ``out`` (atomically); return an exit code."""
    progress = progress or dm.Progress()
    plan, problems = _pack_plan(entries, allow_unpinned=allow_unpinned)
    if not plan and not problems:
        problems.append("no GGUF or Hugging Face model selected; nothing to pack")
    if problems:
        for problem in problems:
            print(f"[model-pack] ERROR: {problem}", file=sys.stderr)
        return 1

    out.parent.mkdir(parents=True, exist_ok=True)
    partial = out.with_name(out.name + ".part")
    records: list[PackFile] = []
    unpinned: list[str] = []
    try:
        with (
            dm.open_part_file(partial) as raw,
            zipfile.ZipFile(raw, "w", zipfile.ZIP_STORED, allowZip64=True) as archive,
        ):
            written: dict[str, tuple[int, str]] = {}
            for entry, path, source, pin in plan:
                member = member_name(entry, path)
                if member not in written:
                    progress.event("start", model=entry.name, file=path)
                    with (
                        source.open("rb") as handle,
                        archive.open(_zip_info(member), "w", force_zip64=True) as target,
                    ):
                        written[member] = _copy_hashed(handle, target)
                size, digest = written[member]
                if pin is not None and digest != pin:
                    raise PackError(
                        f"{entry.name}: {path} does not match its pin (expected {pin}, got "
                        f"{digest}); run `tools/download-models.py download` to repair it"
                    )
                if pin is None:
                    unpinned.append(f"{entry.name}: {path}: {digest}")
                records.append(PackFile(member, entry.name, entry.kind, path, size, digest))
                progress.event(
                    "done",
                    model=entry.name,
                    file=path,
                    bytes_done=size,
                    total=size,
                    sha256=digest,
                    pinned=pin is not None,
                )
            manifest = {
                "format": PACK_FORMAT,
                "version": PACK_VERSION,
                "profile": profile or None,
                "created_by": "tools/model-pack.py",
                "models": [entry_record(e) for e in entries if e.kind in ("gguf", "hf")],
                "files": [asdict(record) for record in records],
            }
            archive.writestr(_zip_info(MANIFEST_NAME), json.dumps(manifest, indent=2) + "\n")
    except (PackError, OSError, zipfile.BadZipFile) as exc:
        partial.unlink(missing_ok=True)
        print(f"[model-pack] ERROR: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        # The with block has closed the file by now, so Windows lets us remove it.
        partial.unlink(missing_ok=True)
        raise
    os.replace(partial, out)
    total = sum(written_size for written_size, _ in written.values())
    print(f"[model-pack] wrote {out}: {len(written)} files, {total / 1e9:.2f} GB")
    if unpinned:
        print(
            "[model-pack] WARNING: these files are not pinned in tools/models.yaml; the pack "
            "carries the hashes observed here:\n  " + "\n  ".join(unpinned),
            file=sys.stderr,
        )
    return 0


# ---------------------------------------------------------------------------
# import
# ---------------------------------------------------------------------------


def check_member(info: zipfile.ZipInfo) -> None:
    """Refuse a zip entry that is not a plain file with a plain relative name."""
    name = info.filename
    try:
        dm.safe_repo_path(name)
    except ValueError:
        raise PackError(f"unsafe path in the pack: {name!r}") from None
    # Unix file type bits, when the zip tool recorded them (some write permissions only).
    kind = stat.S_IFMT(info.external_attr >> 16)
    if kind == stat.S_IFLNK:
        raise PackError(f"symbolic link in the pack: {name!r}")
    if info.is_dir() or kind not in (0, stat.S_IFREG):
        raise PackError(f"not a regular file in the pack: {name!r}")
    if info.flag_bits & 0x1:
        raise PackError(f"encrypted file in the pack: {name!r}")
    if info.compress_type != zipfile.ZIP_STORED:
        # create stores every file; compression would only add a decompressor to the import.
        raise PackError(f"compressed file in the pack (only stored files are accepted): {name!r}")


def _pack_file(raw: Any) -> PackFile:
    if not isinstance(raw, dict):
        raise PackError("manifest.json: a `files` item is not an object", "pack_not_a_pack")
    try:
        record = PackFile(
            member=str(raw["member"]),
            model=str(raw["model"]),
            kind=str(raw["kind"]),
            path=dm.safe_repo_path(str(raw["path"])),
            size=int(raw["size"]),
            sha256=str(raw["sha256"]).lower(),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise PackError(
            f"manifest.json: invalid file record {raw!r}: {exc}", "pack_not_a_pack"
        ) from None
    if record.kind not in ("gguf", "hf") or record.size < 0 or not SHA256_RE.match(record.sha256):
        raise PackError(f"manifest.json: invalid file record {raw!r}", "pack_not_a_pack")
    return record


def read_pack(archive: zipfile.ZipFile) -> tuple[dict[str, Any], list[PackFile]]:
    """The manifest and its file records, after checking every member of the zip file."""
    infos = archive.infolist()
    names = [info.filename for info in infos]
    if len(set(names)) != len(names):
        raise PackError("the pack lists a file name twice")
    for info in infos:
        check_member(info)
    by_name = {info.filename: info for info in infos}
    if MANIFEST_NAME not in by_name:
        raise PackError("the pack has no manifest.json", "pack_not_a_pack")
    if by_name[MANIFEST_NAME].file_size > MANIFEST_LIMIT:
        raise PackError("manifest.json is larger than any pack needs", "pack_not_a_pack")
    try:
        manifest = json.loads(archive.read(MANIFEST_NAME).decode("utf-8"))
    except zipfile.BadZipFile as exc:
        raise PackError(f"manifest.json is damaged: {exc}", "pack_not_a_pack") from None
    except (ValueError, UnicodeDecodeError, RecursionError) as exc:
        raise PackError(f"manifest.json is not valid JSON: {exc}", "pack_not_a_pack") from None
    if not isinstance(manifest, dict) or manifest.get("format") != PACK_FORMAT:
        raise PackError(
            "this is not a Polder model pack (manifest.json `format`)", "pack_not_a_pack"
        )
    if manifest.get("version") != PACK_VERSION:
        raise PackError(
            f"unsupported pack version {manifest.get('version')!r}",
            "pack_version_unsupported",
            version=str(manifest.get("version"))[:64],
        )
    if not isinstance(manifest.get("files"), list) or not isinstance(manifest.get("models"), list):
        raise PackError("manifest.json needs `models` and `files` lists", "pack_not_a_pack")
    files = [_pack_file(item) for item in manifest["files"]]
    listed = {record.member for record in files}
    unknown = sorted(set(by_name) - listed - {MANIFEST_NAME})
    if unknown:
        raise PackError(f"files the manifest does not list: {', '.join(unknown)}")
    missing = sorted(listed - set(by_name))
    if missing:
        raise PackError(f"files the manifest lists but the pack lacks: {', '.join(missing)}")
    for record in files:
        if by_name[record.member].file_size != record.size:
            raise PackError(f"{record.member}: its size differs from the manifest")
    return manifest, files


def plan_import(
    manifest: dict[str, Any],
    files: Sequence[PackFile],
    entries: Sequence[Any],
    *,
    allow_unpinned: bool,
    accepted: Sequence[str],
) -> tuple[list[tuple[PackFile, Any, str]], list[str]]:
    """Match every pack file to a pinned inventory entry: (file, entry, expected SHA256).

    Returns the plan and the files accepted on the pack's own hash (unpinned). Raises
    :class:`PackError` with every reason the pack is refused.
    """
    local = {entry.name: entry for entry in entries}
    recorded = {str(m.get("name")): m for m in manifest["models"] if isinstance(m, dict)}
    problems: list[str] = []
    plan: list[tuple[PackFile, Any, str]] = []
    unpinned: list[str] = []
    seen: dict[str, set[str]] = {}
    for record in files:
        entry = local.get(record.model)
        if entry is None or entry.kind != record.kind:
            problems.append(f"{record.model}: not a {record.kind} entry of tools/models.yaml")
            continue
        model = recorded.get(record.model) or {}
        if model.get("repo_id") != entry.repo_id or model.get("revision") != entry.revision:
            problems.append(
                f"{record.model}: the pack holds {model.get('repo_id')}@{model.get('revision')}, "
                f"tools/models.yaml pins {entry.repo_id}@{entry.revision}"
            )
            continue
        if entry.kind == "gguf":
            if record.path != entry.filename:
                problems.append(f"{record.model}: unexpected file {record.path}")
                continue
            if entry.size is not None and record.size != entry.size:
                problems.append(
                    f"{record.model}: the pack lists {record.size} bytes, tools/models.yaml "
                    f"says {entry.size}"
                )
                continue
            pin = entry.sha256
        else:
            pins = entry.file_pins
            if (pins and record.path not in pins) or not dm.allowed_by(
                record.path, entry.allow_patterns
            ):
                problems.append(f"{record.model}: {record.path} is not part of the snapshot")
                continue
            pin = pins.get(record.path)
        if pin is None:
            if not allow_unpinned:
                problems.append(
                    f"{record.model}: {record.path} is not pinned in tools/models.yaml; pass "
                    "--allow-unpinned to accept the hash the pack lists"
                )
                continue
            unpinned.append(f"{record.model}: {record.path}: {record.sha256}")
        elif pin != record.sha256:
            problems.append(
                f"{record.model}: {record.path}: the pack lists {record.sha256}, "
                f"tools/models.yaml pins {pin}"
            )
            continue
        plan.append((record, entry, pin or record.sha256))
        seen.setdefault(record.model, set()).add(record.path)

    for name, paths in seen.items():
        entry = local[name]
        if entry.kind == "hf":
            needed = set(entry.file_pins) or {
                item for item in entry.allow_patterns if dm.is_plain_pattern(item)
            }
            if needed - paths:
                problems.append(f"{name}: the pack lacks {', '.join(sorted(needed - paths))}")
    for entry in dm.refused_by_license([local[name] for name in seen], accepted):
        problems.append(dm.license_refusal_message(entry))
    if problems:
        raise PackError(
            "the pack is refused; nothing was imported:\n  " + "\n  ".join(problems),
            "pack_refused",
            detail="; ".join(problems)[:500],
        )
    return plan, unpinned


def _destination(entry: Any, record: PackFile) -> Path:
    """Where a download puts this file: the models folder, or the snapshot in the cache."""
    if entry.kind == "gguf":
        return Path(entry.target_path)
    return Path(dm.hf_snapshot_dir(entry) / record.path)


def _existing_folder(path: Path) -> Path:
    for candidate in path.parents:
        if candidate.is_dir():
            return candidate
    return Path(path.anchor or ".")


def space_problems(plan: Sequence[tuple[PackFile, Any, str]]) -> list[str]:
    """Volumes that lack room for the files the import still has to write.

    A file whose destination already has the right size is assumed present (the import hashes
    it before it skips it). Each file needs its size once: its ``.part`` becomes the file.
    """
    needed: dict[int, tuple[Path, int]] = {}
    seen: set[Path] = set()
    for record, entry, _ in plan:
        target = _destination(entry, record)
        if target in seen:
            continue
        seen.add(target)
        with contextlib.suppress(OSError):
            if target.is_file() and target.stat().st_size == record.size:
                continue
        folder = _existing_folder(target)
        device = folder.stat().st_dev
        anchor, total = needed.get(device, (folder, 0))
        needed[device] = (anchor, total + record.size)
    problems = []
    for anchor, total in needed.values():
        free = shutil.disk_usage(anchor).free
        if total > free:
            problems.append(
                f"{anchor}: the pack needs {total / 1e9:.2f} GB, {free / 1e9:.2f} GB is free"
            )
    return problems


def _destination_ok(entry: Any, record: PackFile, expected: str) -> bool:
    target = _destination(entry, record)
    return target.is_file() and dm.sha256_of(target) == expected


def _extract_one(
    archive: zipfile.ZipFile, record: PackFile, entry: Any, expected: str
) -> tuple[str, str, dict[str, Any]] | None:
    """Extract, verify, and move one file into place; return None, or why it failed as
    ``(English text, code, values)`` (the code is the wizard's, ``setup.job.errors.<code>``)."""
    if entry.kind == "gguf":
        part = entry.target_path.with_name(entry.target_path.name + ".part")
    else:
        part = dm.hf_part_path(entry, record.path)
    part.parent.mkdir(parents=True, exist_ok=True)
    dm.discard_part(part)  # a pack replaces an unfinished download
    try:
        with archive.open(record.member) as source, dm.open_part_file(part) as target:
            size, digest = _copy_hashed(source, target, limit=record.size)
    except (OSError, zipfile.BadZipFile, PackError) as exc:
        dm.discard_part(part)
        return (
            f"cannot extract it: {exc}",
            "pack_cannot_extract",
            {"reason": str(exc)[:500]},
        )
    except KeyboardInterrupt:
        dm.discard_part(part)
        raise
    if size != record.size or digest != expected:
        dm.discard_part(part)
        return (
            f"SHA256 MISMATCH (expected {expected}, got {digest}); nothing was written",
            "pack_checksum_mismatch",
            {"expected": expected, "actual": digest},
        )
    if entry.kind == "gguf":
        os.replace(part, entry.target_path)
    else:
        dm.install_hf_file(entry, record.path, part, digest)
    return None


def import_pack(
    pack: Path,
    entries: Sequence[Any],
    *,
    allow_unpinned: bool = False,
    accepted: Sequence[str] = (),
    progress: Any = None,
) -> int:
    """Verify ``pack`` against the inventory and install its files; return an exit code."""
    progress = progress or dm.Progress()
    try:
        archive = zipfile.ZipFile(pack)
    except (OSError, zipfile.BadZipFile) as exc:
        print(f"[model-pack] ERROR: cannot open {pack}: {exc}", file=sys.stderr)
        progress.error(
            f"cannot open {pack}: {exc}",
            "pack_cannot_open",
            path=str(pack),
            reason=(getattr(exc, "strerror", None) or str(exc))[:200],
        )
        return 1
    with archive:
        try:
            manifest, files = read_pack(archive)
            plan, unpinned = plan_import(
                manifest, files, entries, allow_unpinned=allow_unpinned, accepted=accepted
            )
            space = space_problems(plan)
            if space:
                raise PackError(
                    "not enough free disk space:\n  " + "\n  ".join(space),
                    "pack_no_space",
                    detail="; ".join(space)[:500],
                )
        except PackError as exc:
            print(f"[model-pack] ERROR: {exc}", file=sys.stderr)
            progress.error(
                str(exc)[:1000],
                exc.code or "pack_damaged",
                **(exc.params if exc.code else {"detail": str(exc)[:500]}),
            )
            return 1
        if unpinned:
            print(
                "[model-pack] WARNING: --allow-unpinned: these files are checked against the "
                "pack's own hashes only:\n  " + "\n  ".join(unpinned),
                file=sys.stderr,
            )
        failed: set[str] = set()
        for record, entry, expected in plan:
            if _destination_ok(entry, record, expected):
                print(f"[model-pack] {entry.name}: {record.path} already present and verified")
                progress.event(
                    "present",
                    model=entry.name,
                    file=record.path,
                    bytes_done=record.size,
                    total=record.size,
                    sha256=expected,
                )
                continue
            progress.event("start", model=entry.name, file=record.path, total=record.size)
            problem = _extract_one(archive, record, entry, expected)
            if problem:
                message, code, params = problem
                failed.add(entry.name)
                print(f"[model-pack] {entry.name}: {record.path}: {message}", file=sys.stderr)
                progress.event(
                    "failed",
                    model=entry.name,
                    file=record.path,
                    message=message,
                    code=code,
                    params=params,
                )
                continue
            print(f"[model-pack] {entry.name}: {record.path} verified and installed")
            progress.event(
                "done",
                model=entry.name,
                file=record.path,
                bytes_done=record.size,
                total=record.size,
                sha256=expected,
            )
    for entry in {id(e): e for _, e, _ in plan}.values():
        if entry.kind == "hf" and entry.name not in failed:
            dm.record_cache_ref(entry)
    if failed:
        print(f"[model-pack] FAILED: {', '.join(sorted(failed))}", file=sys.stderr)
        return 1
    print(f"[model-pack] imported {len(plan)} files from {pack}")
    return 0


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build and import offline model packs.")
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("create", help="pack the models a profile needs into a zip")
    create.add_argument("--out", required=True, help="the zip file to write")
    create.add_argument(
        "--profile", default="", help="the system profile to pack (default: POLDER_PROFILE)"
    )
    create.add_argument(
        "--only", action="append", default=[], metavar="NAME", help="only this entry"
    )
    imp = commands.add_parser("import", help="verify a pack and install its files")
    imp.add_argument("pack", help="the zip file to import")
    imp.add_argument(
        "--accept-license",
        action="append",
        default=[],
        metavar="ID",
        help="accept a restricted license by SPDX id or model name (repeatable)",
    )
    for sub in (create, imp):
        sub.add_argument(
            "--config", default=str(dm.DEFAULT_CONFIG), help="path to tools/models.yaml"
        )
        sub.add_argument(
            "--allow-unpinned",
            action="store_true",
            help="accept files tools/models.yaml does not pin yet, with a warning",
        )
        sub.add_argument(
            "--progress",
            choices=dm.PROGRESS_MODES,
            default="human",
            help="json: one JSON object per event on stdout, other messages on stderr",
        )
    args = parser.parse_args(argv)
    try:
        if args.progress == "json":
            json_out = sys.stdout
            with contextlib.redirect_stdout(sys.stderr):
                return _run(args, dm.Progress("json", json_out))
        return _run(args, dm.Progress("human"))
    except KeyboardInterrupt:
        # create_pack and _extract_one have removed their .part files on the way out.
        lead = "" if args.progress == "json" else "\n"
        print(
            f"{lead}[model-pack] interrupted; nothing unfinished was kept. "
            "Run the same command again.",
            file=sys.stderr,
        )
        return 130


def _run(args: argparse.Namespace, progress: Any) -> int:
    try:
        models_dir = dm.models_location()
        entries = dm.load_entries(Path(args.config), models_dir=models_dir)
        if args.command == "create":
            profile = (args.profile or os.environ.get("POLDER_PROFILE", "")).strip()
            selected = dm.select_entries(entries, profile, args.only)
    except dm.ModelConfigError as exc:
        print(f"[model-pack] ERROR: {exc}", file=sys.stderr)
        progress.error(str(exc), "models_config_error", detail=str(exc)[:500])
        return 1
    dm.use_models_location(models_dir)
    if args.command == "create":
        return create_pack(
            selected,
            Path(args.out),
            profile=profile,
            allow_unpinned=args.allow_unpinned,
            progress=progress,
        )
    if models_dir is not None:
        print(f"[model-pack] models directory: {models_dir} (HF_HOME={os.environ['HF_HOME']})")
        for problem in dm.prepare_models_dir(models_dir):
            print(f"[model-pack] WARNING: {problem}", file=sys.stderr)
    return import_pack(
        Path(args.pack),
        entries,
        allow_unpinned=args.allow_unpinned,
        accepted=args.accept_license,
        progress=progress,
    )


if __name__ == "__main__":
    raise SystemExit(main())
