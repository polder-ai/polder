"""Snapshot layout of the automatic Confluence export.

The exporter writes a dated directory with a manifest on every run::

    exports/20250815/
    ├── manifest.json                  # per space: key, name, method, status, files
    ├── FIN/                           # method "pdf": fallback without export permission
    │   ├── pages.json                 # [{id, title}, ...]: authoritative page list
    │   └── pdf/0001-<title>-<pageId>.pdf
    └── IT/IT-space-export.zip         # method "xml": Confluence full export

This module reads only the manifest and points each space at its source files; it
extracts nothing itself. The ZipFetcher picks up the xml spaces, the PdfSpaceFetcher the
pdf spaces.

Without a manifest.json everything falls back to the old flat layout (ZIPs directly in
exports/), so exports placed by hand keep working.

Safety rule: a space that the manifest names but that is missing locally (a partially
copied snapshot) is skipped, never processed and therefore never pruned. Otherwise a single
incomplete copy would wipe the database.
"""

import json
import logging
import re
from dataclasses import dataclass, field
from pathlib import Path

logger = logging.getLogger("confluence.fetcher.snapshot")

MANIFEST_NAME = "manifest.json"
PAGES_NAME = "pages.json"
PDF_SUBDIR = "pdf"

# Highest manifest schema version this code understands. The current manifest does not
# carry a schema_version yet; when the field is absent, version 1 applies.
SUPPORTED_SCHEMA_VERSION = 1

# A dated snapshot directory, such as 20250815.
_DATED_NAME_RE = re.compile(r"\d{8}")

METHOD_XML = "xml"
METHOD_PDF = "pdf"
STATUS_OK = "ok"


class ManifestError(Exception):
    """The manifest is unreadable or has an unusable shape."""


@dataclass
class SpaceEntry:
    """One space row from the manifest, tied to its directory on disk."""

    key: str
    name: str
    method: str
    status: str
    files: int
    directory: Path
    notes: list[str] = field(default_factory=list)

    @property
    def is_ok(self) -> bool:
        """True if the exporter wrote this space successfully."""
        return self.status.lower() == STATUS_OK

    @property
    def exists_locally(self) -> bool:
        """True if this space's directory was actually copied along."""
        return self.directory.is_dir()

    def zip_paths(self) -> list[Path]:
        """ZIP exports in this space's directory."""
        if not self.exists_locally:
            return []
        return sorted(self.directory.glob("*.zip"))

    def pages_json(self) -> Path:
        """Path to the authoritative page list of a pdf space."""
        return self.directory / PAGES_NAME

    def pdf_dir(self) -> Path:
        """Directory with the per-page PDFs of a pdf space."""
        return self.directory / PDF_SUBDIR


@dataclass
class Snapshot:
    """One export snapshot: the directory plus the usable space rows."""

    root: Path
    spaces: list[SpaceEntry] = field(default_factory=list)
    # Spaces the manifest names but this run does not process, with the reason. The
    # orchestrator logs them; they count as a warning, not as an error.
    skipped: list[tuple[SpaceEntry, str]] = field(default_factory=list)

    @property
    def label(self) -> str:
        """Name of the snapshot directory, for log lines."""
        return self.root.name

    def xml_spaces(self) -> list[SpaceEntry]:
        """Processable spaces that were exported as a Confluence ZIP/XML."""
        return [s for s in self.spaces if s.method == METHOD_XML]

    def pdf_spaces(self) -> list[SpaceEntry]:
        """Processable spaces that were exported as individual PDFs."""
        return [s for s in self.spaces if s.method == METHOD_PDF]


def find_snapshot(exports_dir: Path | str) -> Snapshot | None:
    """Find the snapshot to process under ``exports_dir``.

    Order:
    1. ``exports_dir/manifest.json``: the directory is itself a snapshot;
    2. otherwise the subdirectory with the highest name that contains a manifest. Names
       have the form ``YYYYMMDD``, so sorting by name in descending order yields the most
       recent export;
    3. no manifest found: ``None`` (flat legacy layout).

    A dated directory without a manifest that is newer than the snapshot found is reported: that
    export is incomplete, and without a word about it the run would look up to date (#532).

    An unreadable manifest is not a silent miss: it raises a ``ManifestError``, so a broken
    export is not mistaken for "nothing to do".
    """
    exports_dir = Path(exports_dir)
    if not exports_dir.is_dir():
        return None

    if (exports_dir / MANIFEST_NAME).is_file():
        return _build_snapshot(exports_dir)

    directories = sorted(
        (d for d in exports_dir.iterdir() if d.is_dir()), key=lambda d: d.name, reverse=True
    )
    candidates = [d for d in directories if (d / MANIFEST_NAME).is_file()]
    unfinished = [
        d.name
        for d in directories
        if _DATED_NAME_RE.match(d.name)
        and not (d / MANIFEST_NAME).is_file()
        and (not candidates or d.name > candidates[0].name)
    ]
    if unfinished:
        logger.warning(
            "Newer export without %s in %s, not used: %s. The export may still be running, or "
            "it failed; until it is complete, this run uses %s",
            MANIFEST_NAME,
            exports_dir,
            ", ".join(unfinished),
            f"snapshot {candidates[0].name}" if candidates else "the exports next to it",
        )
    if not candidates:
        return None

    if len(candidates) > 1:
        logger.info(
            "%d snapshots in %s — newest chosen: %s (others: %s)",
            len(candidates),
            exports_dir,
            candidates[0].name,
            ", ".join(d.name for d in candidates[1:]),
        )
    return _build_snapshot(candidates[0])


def _build_snapshot(root: Path) -> Snapshot:
    """Read the manifest of one snapshot directory and split usable from skipped."""
    manifest = _load_manifest(root / MANIFEST_NAME)

    schema_version = manifest.get("schema_version", 1)
    if not isinstance(schema_version, int) or schema_version > SUPPORTED_SCHEMA_VERSION:
        raise ManifestError(
            f"manifest.json in {root} has schema_version={schema_version!r}, "
            f"this agent supports up to and including {SUPPORTED_SCHEMA_VERSION} — "
            "update the confluence agent before ingesting this export"
        )

    raw_spaces = manifest.get("spaces")
    if not isinstance(raw_spaces, list):
        raise ManifestError(f"manifest.json in {root} contains no 'spaces' list")

    snapshot = Snapshot(root=root)
    for raw in raw_spaces:
        if not isinstance(raw, dict):
            continue
        entry = _build_entry(root, raw)
        if entry is None:
            continue
        reason = _skip_reason(entry)
        if reason:
            snapshot.skipped.append((entry, reason))
        else:
            snapshot.spaces.append(entry)

    return snapshot


def _build_entry(root: Path, raw: dict) -> SpaceEntry | None:
    """Build one SpaceEntry; None if the row has no usable key."""
    key = str(raw.get("key") or "").strip()
    if not key:
        logger.warning("Manifest row without a space key skipped: %r", raw)
        return None

    notes = raw.get("notes")
    return SpaceEntry(
        key=key,
        name=str(raw.get("name") or "").strip(),
        method=str(raw.get("method") or "").strip().lower(),
        status=str(raw.get("status") or "").strip().lower(),
        files=int(raw.get("files") or 0),
        directory=root / key,
        notes=[str(n) for n in notes] if isinstance(notes, list) else [],
    )


def _skip_reason(entry: SpaceEntry) -> str:
    """Reason not to process this space, or "" if it is usable."""
    if not entry.is_ok:
        return f"export status is '{entry.status or 'unknown'}', not 'ok'"
    if entry.method not in (METHOD_XML, METHOD_PDF):
        return f"unknown export method '{entry.method or 'empty'}'"
    if not entry.exists_locally:
        # This machine holds only part of the snapshot. Processing it would mean finding
        # 0 pages and pruning the whole space away.
        return f"directory {entry.directory.name}/ is missing from this copy of the snapshot"
    if entry.files <= 0:
        return "manifest reports 0 files"
    return ""


def _load_manifest(path: Path) -> dict:
    """Read and validate manifest.json as a dict."""
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, json.JSONDecodeError) as exc:
        raise ManifestError(f"Cannot read {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ManifestError(f"{path} does not contain a JSON object")
    return data
