"""ZIP export fetcher for Confluence content.

Processes all .zip files in the exports/ directory. Per ZIP:
1. Unpack to exports/unzipped/{space_tag}/
2. Detect: XML export (entities.xml) or HTML export
3. Extract attachments (text, plus images into the MediaStore)
4. Extract pages, with image markers at their original position

Attachments deliberately come before pages: the page text extraction needs the harvested
images (file name + OCR excerpt) to inject the markers, and the bytes must be in the
MediaStore before the unzipped directory is cleaned up.

The space key is derived from:
1. the spaceKey property in entities.xml (most reliable)
2. the ZIP file name (e.g. Confluence-space-export-HR.zip -> HR)
3. a numeric suffix as a fallback (e.g. 092029-209)

Two export shapes are found:
- snapshot: exports/<date>/<SPACE>/*.zip, designated by manifest.json
  (see fetcher/snapshot.py); the space name then comes from the manifest;
- flat: loose ZIPs directly in exports/, the original manual layout.

Several exports of one space (#532): the newest one is the truth. An export is as old as the date
of ``entities.xml`` (or its newest page) inside the ZIP, which a copy keeps, see ``_export_time``.

- ZIPs are read newest first. After an XML export of a space, which is complete, its older
  exports are skipped. HTML exports add up, on top of the newest XML export older than them.
- When the newest export fails, the older ones are skipped too: they would put the space back to
  older content. Only a space without any page is filled from an older export. A ZIP that fails
  before its space is known may be of any space, so it holds back all older exports of spaces
  that have pages. The run is "partial" either way. An export without a single page counts as
  failed.
- An export from before the last REST sync of its space is skipped, and an XML export that was
  read before is not read again. A page that the REST sync stored after the export was made stays
  as it is, also when the export does not hold it.
"""

import hashlib
import logging
import os
import re
import shutil
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

from polder_agent_confluence.config import Settings
from polder_agent_confluence.fetcher.base import BaseFetcher
from polder_agent_confluence.fetcher.snapshot import Snapshot
from polder_agent_confluence.processor.content_extractor import (
    ATTACH_EXT_ALLOW,
    MARKER_EXCERPT_CHARS,
    MIN_ATTACH_SIZE_BYTES,
    VlmSecondPass,
    _lower_ext,
    extract_attachment_text,
    extract_page_text,
    ocr_params_fingerprint,
)
from polder_agent_confluence.processor.xml_parser import (
    find_entities_xml,
    iter_html_pages,
    parse_entities_xml,
)
from polder_agent_confluence.storage.database import Database
from polder_agent_confluence.storage.versioning import EXTRACTION_VERSION
from polder_sdk import imageguard
from polder_sdk.mediastore import MediaRecord, MediaStore
from polder_sdk.vlm_ocr import VlmOcrClient

logger = logging.getLogger("confluence.fetcher.zip")

# Filter reasons reported by the media counters, in the order of the summary
# line. Keeping them fixed (and always printed, zeroes included) is the point:
# an operator has to be able to see that a filter rejected nothing as well.
DROP_REASONS: tuple[str, ...] = (
    "allowed_ext",
    "min_bytes",
    "max_bytes",
    "max_pixels",
    "undecodable",
    "min_dimensions",
)

# Extensions that look like an image but may not be in media.allowed_ext.
# Only these count towards the allowed_ext drop reason — a PDF or DOCX
# attachment is not an image candidate at all and would drown out the signal.
_IMAGE_EXT_HINTS: frozenset[str] = frozenset(
    {
        "png",
        "jpg",
        "jpeg",
        "gif",
        "webp",
        "svg",
        "bmp",
        "tif",
        "tiff",
        "ico",
        "heic",
        "heif",
        "avif",
        "jfif",
        "emf",
        "wmf",
    }
)


@dataclass
class MediaCounters:
    """Per-run tally of the image harvest.

    Without these numbers the log only shows what went right, so there is no
    way to tell a filter that is too strict from a source that simply has no
    images.
    """

    harvested: int = 0
    ocr_run: int = 0
    ocr_cached: int = 0
    ocr_stored: int = 0  # results in the cache; fewer than ocr_run: some OCR failed
    dropped: dict[str, int] = field(
        default_factory=lambda: {reason: 0 for reason in DROP_REASONS},
    )

    def drop(self, reason: str) -> None:
        """Register one image rejected by ``reason`` (a DROP_REASONS entry)."""
        self.dropped[reason] = self.dropped.get(reason, 0) + 1

    @property
    def dropped_total(self) -> int:
        return sum(self.dropped.values())

    def summary(self) -> str:
        """One-line, log-friendly rendering of the whole tally."""
        drops = " ".join(f"{reason}={self.dropped.get(reason, 0)}" for reason in DROP_REASONS)
        return (
            f"harvested={self.harvested} ocr={self.ocr_run} "
            f"ocr_cached={self.ocr_cached} dropped={self.dropped_total} ({drops})"
        )


@dataclass
class _MediaStoreOcrCache:
    """OcrCache bound to one media id in the shared MediaStore.

    Degrades to "always OCR" when the installed MediaStore does not offer the
    ``get_ocr``/``put_ocr`` calls, and never lets a cache problem break an
    ingest run.
    """

    store: object
    media_id: str
    params: str
    counters: "MediaCounters | None" = None

    def get(self) -> str | None:
        getter = getattr(self.store, "get_ocr", None)
        if getter is not None:
            try:
                text = getter(self.media_id, params=self.params)
            except Exception as exc:
                logger.warning("OCR cache read failed | %s | %s", self.media_id, exc)
                text = None
            if text is not None:
                if self.counters is not None:
                    self.counters.ocr_cached += 1
                return text
        # Nothing cached (or no cache API at all): Tesseract is about to run.
        if self.counters is not None:
            self.counters.ocr_run += 1
        return None

    def put(self, text: str) -> None:
        setter = getattr(self.store, "put_ocr", None)
        if setter is None:
            return
        try:
            setter(self.media_id, text, params=self.params)
        except Exception as exc:
            logger.warning("OCR cache write failed | %s | %s", self.media_id, exc)
            return
        if self.counters is not None:
            self.counters.ocr_stored += 1


@dataclass
class _ZipSource:
    """One ZIP to process, plus what the manifest says about it.

    ``manifest_key``/``manifest_name`` are empty for the flat layout: there is no
    manifest there, so the file name is the only hint.
    """

    path: Path
    exported_at: datetime
    manifest_key: str = ""
    manifest_name: str = ""
    # The space this ZIP turned out to be of; "" until its content says so.
    space_key: str = ""

    @property
    def space_tag(self) -> str:
        """Name of the unpack directory.

        In a snapshot two spaces can easily share a ZIP name ("<KEY>-space-export.zip");
        the manifest key keeps the unpack directories apart.
        """
        return f"{self.manifest_key}-{self.path.stem}" if self.manifest_key else self.path.stem

    @property
    def label(self) -> str:
        """Name for log lines and the run row: the file, after its space in a snapshot."""
        return f"{self.manifest_key}/{self.path.name}" if self.manifest_key else self.path.name


@dataclass
class _PreparedAttachment:
    """One attachment that is ready to be written to the attachments table.

    Built before the owning page is upserted, because the page text needs the
    OCR excerpts — the row itself can only be written afterwards since it
    references the page's database id.
    """

    attachment_id: str
    file_name: str
    content_type: str
    full_text: str


class ZipFetcher(BaseFetcher):
    """Fetcher that processes Confluence ZIP exports."""

    def __init__(
        self,
        settings: Settings,
        db: Database,
        exports_dir: str | Path = "exports",
        media_dir: str | Path | None = None,
        counters: MediaCounters | None = None,
        snapshot: Snapshot | None = None,
    ):
        super().__init__(settings, db)
        self.exports_dir = Path(exports_dir)
        # Unpacking always happens under exports/unzipped/, snapshot or not, so
        # the snapshot directory itself stays exactly as the exporter left it.
        self.unzip_base = self.exports_dir / "unzipped"
        self.snapshot = snapshot
        self.media_dir = Path(media_dir) if media_dir else Path(settings.media.dir)
        self._media_store: MediaStore | None = None  # lazy — see _get_media_store()
        self._vlm: VlmSecondPass | None = None  # lazy — see _get_vlm_pass()
        # Shared with the orchestrator so the run can end with one summary.
        self.counters = counters if counters is not None else MediaCounters()
        # What the newer exports of this run mean for the older ones, see the module docstring.
        self._had_pages: set[str] = set()  # spaces with pages before this run
        self._complete: set[str] = set()  # spaces with an XML export ingested in this run
        self._failed: set[str] = set()  # spaces of which an export failed in this run
        self._unknown_failed = False  # an export failed before its space was known
        # Page and attachment ids from the HTML exports so far.
        self._newer_pages: dict[str, set[str]] = {}
        self._newer_attachments: dict[str, set[str]] = {}
        self._images_gone = False  # the image store was removed: only an export fills it again
        # Set when this run found no ZIP at all while the database is not
        # empty; the orchestrator turns that into a non-zero exit code.
        self.sources_missing = False

    def _get_media_store(self) -> MediaStore:
        """Return the shared MediaStore, creating it on first use."""
        if self._media_store is None:
            self._media_store = MediaStore(self.media_dir)
        return self._media_store

    def _get_vlm_pass(self) -> VlmSecondPass | None:
        """The configured VLM second pass, or None while disabled (default).

        Built once per fetcher. The client is the stateless stdlib-HTTP wrapper
        from ``polder_sdk.vlm_ocr``; a dead Ollama endpoint degrades to one
        WARNING per image inside the second pass, never a failed run.
        """
        cfg = self.settings.ocr
        if not cfg.vlm_enabled:
            return None
        if self._vlm is None:
            self._vlm = VlmSecondPass(
                client=VlmOcrClient(
                    cfg.vlm_host,
                    cfg.vlm_model,
                    cfg.vlm_timeout_s,
                    description_language=cfg.vlm_description_language,
                ),
                min_tesseract_chars=cfg.vlm_min_tesseract_chars,
            )
        return self._vlm

    def _ocr_params(self) -> str:
        """Fingerprint of the OCR settings in use: languages and the VLM second pass.

        The VLM pass only joins while ``ocr.vlm_enabled`` is on, so flipping the
        flag invalidates the cache; so does changing ``ocr.languages``.
        """
        cfg = self.settings.ocr
        if not cfg.vlm_enabled:
            return ocr_params_fingerprint(languages=cfg.languages)
        return ocr_params_fingerprint(
            vlm_enabled=True,
            vlm_model=cfg.vlm_model,
            vlm_min_chars=cfg.vlm_min_tesseract_chars,
            languages=cfg.languages,
        )

    def fetch(self) -> dict[str, int]:
        """Process all ZIP exports. Returns {space_key: pages_processed}.

        Finding no ZIP at all is only a legitimate outcome on a fresh install.
        Once the database holds pages it means the exports were never pulled
        onto this machine, which used to pass silently as a successful run
        that ingested nothing.
        """
        sources = self._discover_zips()
        if not sources:
            # A snapshot with only pdf spaces is a legitimately empty ZIP run:
            # the PdfSpaceFetcher does the work there. Only when there is no
            # source at all is this an environment error.
            if self.snapshot is not None and self.snapshot.pdf_spaces():
                logger.info(
                    "Snapshot %s contains no ZIP spaces — PDF spaces only",
                    self.snapshot.label,
                )
                return {}
            known_pages = self._count_known_pages()
            if known_pages > 0:
                self.sources_missing = True
                logger.warning(
                    "No .zip exports found in %s while the database already "
                    "holds %d page(s) — the exports were probably never copied "
                    "onto this machine. Treating this as an "
                    "environment error, not an empty run.",
                    self._searched_path(),
                    known_pages,
                )
            else:
                logger.info(
                    "No .zip exports found in %s (database is empty too — nothing ingested yet)",
                    self._searched_path(),
                )
            return {}

        logger.info("Found %d ZIP export(s) in %s", len(sources), self._searched_path())
        totals: dict[str, int] = {}
        self._had_pages = set(self.db.get_all_known_spaces())
        self._complete, self._failed = set(), set()
        self._newer_pages, self._newer_attachments = {}, {}
        self._unknown_failed = False
        self._images_gone = not self.media_dir.is_dir() and self.db.has_media()

        for source in sources:
            try:
                space_key, count = self._process_zip(source)
            except Exception as exc:  # one unreadable export must not stop the others
                logger.error("Export %s failed: %s", source.label, exc, exc_info=True)
                self.failed_sources.append(source.label)
                if key := source.space_key or source.manifest_key:
                    self._failed.add(key)
                else:
                    self._unknown_failed = True
                # Free the disk space before the next ZIP is unpacked.
                shutil.rmtree(self.unzip_base / source.space_tag, ignore_errors=True)
                continue
            totals[space_key] = totals.get(space_key, 0) + count

        return totals

    def _skip_reason(self, space_key: str, exported_at: datetime) -> str | None:
        """Why an export of ``space_key`` is not ingested; None to ingest."""
        if space_key in self._complete:
            return "a newer export of this space was ingested"
        synced_at = self.db.get_space_last_synced(space_key)
        if synced_at and exported_at < _utc(datetime.fromisoformat(synced_at)):
            self._complete.add(space_key)  # so are the exports before it
            return "the REST sync of this space is newer"
        if space_key not in self._had_pages:
            return None
        if space_key in self._failed:
            return "a newer export of this space failed, and this one holds older content"
        if self._unknown_failed:
            return "a newer export could not be read and may be of this space"
        return None

    def _discover_zips(self) -> list[_ZipSource]:
        """Designate the ZIPs to process, snapshot or flat layout, newest first per space.

        With a snapshot the manifest is the work list: only spaces with
        ``method: xml`` and ``status: ok`` whose directory is actually present
        locally. A space without a ZIP in its directory is reported and skipped;
        "processing" it anyway would yield zero pages and prune the space away.
        """
        if self.snapshot is None:
            return [
                _ZipSource(path=p, exported_at=_export_time(p))
                for p in _newest_first(self.exports_dir.glob("*.zip"))
            ]

        sources: list[_ZipSource] = []
        for space in self.snapshot.xml_spaces():
            zips = _newest_first(space.zip_paths())
            if not zips:
                logger.warning(
                    "Snapshot %s: space %s was exported as XML but contains "
                    "no .zip in %s — skipped, database untouched",
                    self.snapshot.label,
                    space.key,
                    space.directory,
                )
                continue
            if len(zips) > 1:
                logger.info(
                    "Space %s contains %d ZIPs — read newest first, starting with %s",
                    space.key,
                    len(zips),
                    zips[0].name,
                )
            sources.extend(
                _ZipSource(
                    path=p,
                    exported_at=_export_time(p),
                    manifest_key=space.key,
                    manifest_name=space.name,
                )
                for p in zips
            )
        return sources

    def _searched_path(self) -> str:
        """Absolute form of the directory actually searched, for log lines."""
        target = self.snapshot.root if self.snapshot is not None else self.exports_dir
        try:
            return str(target.resolve())
        except OSError:
            return str(target)

    def _count_known_pages(self) -> int:
        """Pages already in the database; 0 when the count is unavailable."""
        try:
            return self.db.count_pages()
        except Exception as exc:
            logger.warning("Could not count known pages: %s", exc)
            return 0

    def _process_zip(self, source: _ZipSource) -> tuple[str, int]:
        """Process a single ZIP export. Returns (space_key, pages_processed).

        Sets ``source.space_key`` as soon as the content says which space it is, so a failure
        after that point is held against that space only.
        """
        zip_path = source.path
        zip_name = zip_path.name
        unzip_dir = self.unzip_base / source.space_tag
        logger.info("Processing ZIP: %s → %s", zip_name, unzip_dir)

        # Unzip
        if unzip_dir.exists():
            shutil.rmtree(unzip_dir)
        unzip_dir.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(zip_path, "r") as z:
            z.extractall(unzip_dir)

        # Detect export type
        entities_path = find_entities_xml(unzip_dir)
        pages_count = 0

        if entities_path:
            logger.info("Detected XML export (entities.xml) | %s", zip_name)
            source.space_key = _space_key_in_xml(entities_path) or ""
            space_key = source.space_key or _derive_space_key_from_filename(zip_path)
            skipped = self._skip_reason(space_key, source.exported_at)
            fingerprint = self._export_fingerprint(zip_path, space_key)
            if (
                skipped is None
                and not self._images_gone
                and fingerprint == self.db.get_space_export(space_key)
            ):
                skipped = "it was ingested before"
                self._complete.add(space_key)
            if skipped is None:
                ocr_failed = self.counters.ocr_run - self.counters.ocr_stored
                pages_count = self._process_xml_export(
                    entities_path,
                    unzip_dir,
                    space_key,
                    zip_name,
                    space_name=source.manifest_name,
                    exported_at=source.exported_at,
                )
                self._complete.add(space_key)
                # With a failed OCR the next run reads the export again.
                if ocr_failed == self.counters.ocr_run - self.counters.ocr_stored:
                    self.db.set_space_export(space_key, fingerprint)
        else:
            logger.info("Detected HTML export (no entities.xml) | %s", zip_name)
            _require_html_export(unzip_dir, zip_name)
            space_key = source.manifest_key or _derive_space_key_from_filename(zip_path)
            source.space_key = space_key
            skipped = self._skip_reason(space_key, source.exported_at)
            if skipped is None:
                pages_count = self._process_html_export(
                    unzip_dir,
                    space_key,
                    zip_name,
                    space_name=source.manifest_name,
                )

        # entities.xml remains the truth about the key; if the manifest differs,
        # the exporter's directory name does not match the space inside. Report,
        # do not correct: otherwise pages get written under an invented key.
        if source.manifest_key and source.manifest_key != space_key:
            logger.warning(
                "Space key mismatch | %s | manifest=%s | export=%s — the export "
                "wins; check the exporter's directory name",
                zip_name,
                source.manifest_key,
                space_key,
            )

        # Clean up unzipped dir to save disk space
        shutil.rmtree(unzip_dir, ignore_errors=True)
        if skipped is not None:
            # Expected next to a newer export; worth a warning when that one failed.
            level = logging.INFO if space_key in self._complete else logging.WARNING
            logger.log(level, "ZIP skipped | %s | space=%s | %s", zip_name, space_key, skipped)
            return space_key, 0
        logger.info("ZIP done | %s | space=%s | pages=%d", zip_name, space_key, pages_count)
        return space_key, pages_count

    def _process_xml_export(
        self,
        entities_path: str,
        unzip_dir: Path,
        space_key: str,
        zip_name: str,
        space_name: str = "",
        exported_at: datetime | None = None,
    ) -> int:
        """Process XML-export attachments and pages. Returns page count.

        A page that the REST sync stored after ``exported_at`` stays as it is.
        """
        export = parse_entities_xml(entities_path)
        pages_by_id = export.pages_by_id
        if not pages_by_id:
            # Every space has a home page, so this is an export the parser does not understand.
            raise ValueError(f"no page recognized in {zip_name}")
        body_map = export.body_map
        page_body_ids = export.page_body_ids
        attachments = export.attachments
        self.db.upsert_space(space_key, name=space_name, source="zip")
        self.db.set_space_export(space_key, "")  # until all of it is stored

        # The export is the whole truth about this space, so anything the DB
        # still holds and the export does not is stale — a deleted page, or a
        # historical revision from before the parser learned to skip them.
        # Without this the revision filter would change nothing: the old rows
        # would stay in the database and keep feeding the shards. Pages from a newer HTML
        # export of this run stay (their ids are paths, never one of this export's).
        newer_pages = self._newer_pages.get(space_key, set())
        self.db.prune_pages(space_key, [*pages_by_id, *newer_pages], as_of=exported_at)

        atts_by_page: dict[str, list[dict]] = {}
        for att in attachments:
            atts_by_page.setdefault(att.get("page_id") or "", []).append(att)

        files_by_base = _index_files_by_basename(unzip_dir) if attachments else {}
        # What stays: attachments with text, and those listed without their file.
        kept_attachments = set(self._newer_attachments.get(space_key, set()))

        pages_processed = 0
        for page_id, title in pages_by_id.items():
            # Attachments first: harvesting fills image_lookup, which the page
            # text extraction needs to place the image markers.
            image_lookup: dict[str, dict] = {}
            prepared: list[_PreparedAttachment] = []
            missing: list[dict] = []
            for position, att in enumerate(atts_by_page.get(page_id, [])):
                item = self._prepare_attachment(
                    att,
                    unzip_dir,
                    files_by_base,
                    page_id,
                    position,
                    image_lookup,
                    zip_name,
                    missing,
                )
                if item is not None:
                    prepared.append(item)

            body_ids = page_body_ids.get(page_id, [])
            full_html = "".join(body_map.get(bid, "") for bid in body_ids)
            full_text = extract_page_text(full_html, image_lookup)

            page_db_id, _ = self.db.upsert_page(
                space_key=space_key,
                page_id=page_id,
                title=title,
                full_text=full_text,
                extraction_version=EXTRACTION_VERSION,
                source="zip",
                as_of=exported_at,
            )
            pages_processed += 1

            # Labels and hierarchy are replaced wholesale, never merged: a
            # label removed in Confluence must disappear here too.
            self.db.replace_page_context(
                page_db_id,
                labels=export.labels_by_page.get(page_id, ()),
                ancestors=export.ancestors_by_page.get(page_id, ()),
            )

            self.db.prune_page_images(
                page_db_id,
                page_id,
                keep=[(e["media_id"], e["file_name"]) for e in image_lookup.values()],
                unread=[att.get("file_name", "") for att in missing],
            )

            for item in prepared:
                self._store_attachment(item, space_key, page_db_id)
            kept_attachments.update(item.attachment_id for item in prepared)
            kept_attachments.update(att.get("attachment_id", "") for att in missing)

        # Attachments without a known page_id: no page to anchor a marker on,
        # so they are indexed as standalone documents only.
        missing = []
        for att in atts_by_page.get("", []):
            item = self._prepare_attachment(
                att,
                unzip_dir,
                files_by_base,
                "",
                None,
                {},
                zip_name,
                missing,
            )
            if item is not None:
                self._store_attachment(item, space_key, None)
                kept_attachments.add(item.attachment_id)
        kept_attachments.update(att.get("attachment_id", "") for att in missing)
        self.db.prune_attachments(space_key, kept_attachments)

        return pages_processed

    def _process_html_export(
        self,
        unzip_dir: Path,
        space_key: str,
        zip_name: str,
        space_name: str = "",
    ) -> int:
        """Process HTML-export pages and scanned attachments. Returns page count."""
        self.db.upsert_space(space_key, name=space_name, source="zip")

        pages_processed = 0
        done = self._newer_pages.setdefault(space_key, set())
        for page in iter_html_pages(unzip_dir):
            self.db.upsert_page(
                space_key=space_key,
                page_id=page["id"],
                title=page["title"],
                full_text=page["text"],
                extraction_version=EXTRACTION_VERSION,
                source="zip",
            )
            done.add(page["id"])
            pages_processed += 1

        # Attachment scan
        attachments: set[str] = set()
        for path, fn in _iter_attachments_by_scan(unzip_dir):
            size = os.path.getsize(path)
            if size < MIN_ATTACH_SIZE_BYTES:
                continue
            extracted = extract_attachment_text(
                path,
                "",
                fn,
                vlm=self._get_vlm_pass(),
                max_pixels=self.settings.media.max_pixels,
                ocr_languages=self.settings.ocr.languages,
            )
            if not extracted.strip():
                continue
            self.db.upsert_attachment(
                space_key=space_key,
                attachment_id=path,
                full_text=extracted,
                extraction_version=EXTRACTION_VERSION,
                file_name=fn,
                content_type="",
            )
            attachments.add(path)

        self._newer_attachments.setdefault(space_key, set()).update(attachments)
        if not pages_processed and not attachments:
            raise ValueError(f"no page with text in {zip_name}")
        return pages_processed

    def _prepare_attachment(
        self,
        att: dict,
        unzip_dir: Path,
        files_by_base: dict[str, list[str]],
        page_id: str,
        position: int | None,
        image_lookup: dict[str, dict],
        zip_name: str,
        missing: list[dict] | None = None,
    ) -> _PreparedAttachment | None:
        """Locate one attachment, harvest its image bytes and extract its text.

        Side effects: image bytes land in the MediaStore and the media /
        media_refs rows are written (both need to happen before the unzipped
        directory is removed). ``image_lookup`` is filled with the entries the
        page text extraction needs to inject the image markers.

        Returns the row data for the attachments table, or None when the
        attachment has no usable text. One whose file is not in the export is
        added to ``missing``.
        """
        aid = att.get("attachment_id", "")
        file_name = att.get("file_name", "")
        content_type = att.get("content_type", "")

        path = _find_attachment_file(att, files_by_base, unzip_dir)
        if not path or not os.path.isfile(path):
            logger.debug("Attachment file missing | id=%s | zip=%s", aid, zip_name)
            if missing is not None:
                missing.append(att)
            return None

        size = os.path.getsize(path)
        media_record = self._harvest_image(path, file_name, size)

        # Text extraction keeps its own (higher) size threshold and extension
        # allow-list — unchanged behaviour, images below 10KB stay OCR-free.
        extracted = ""
        fname_ext = _lower_ext(file_name)
        if size >= MIN_ATTACH_SIZE_BYTES and (not fname_ext or fname_ext in ATTACH_EXT_ALLOW):
            extracted = extract_attachment_text(
                path,
                content_type,
                file_name,
                ocr_cache=self._ocr_cache_for(media_record),
                vlm=self._get_vlm_pass(),
                max_pixels=self.settings.media.max_pixels,
                ocr_languages=self.settings.ocr.languages,
            )

        if media_record is not None:
            self._record_media(
                media_record,
                file_name,
                extracted,
                page_id,
                position,
                image_lookup,
            )

        if not extracted.strip():
            return None

        logger.debug("Attachment indexed | id=%s | file=%s | size=%d", aid, file_name, size)
        return _PreparedAttachment(
            attachment_id=aid,
            file_name=file_name,
            content_type=content_type,
            full_text=extracted,
        )

    def _store_attachment(
        self,
        item: _PreparedAttachment,
        space_key: str,
        page_db_id: int | None,
    ) -> None:
        """Write one prepared attachment to the attachments table."""
        self.db.upsert_attachment(
            space_key=space_key,
            attachment_id=item.attachment_id,
            full_text=item.full_text,
            extraction_version=EXTRACTION_VERSION,
            file_name=item.file_name,
            content_type=item.content_type,
            page_id_fk=page_db_id,
        )

    def _ocr_cache_for(self, media_record) -> _MediaStoreOcrCache | None:
        """Build the OCR cache for a harvested image (None = no caching).

        Only images that made it into the MediaStore have a content address to
        cache against; every other attachment keeps the old, uncached path.
        """
        if media_record is None:
            return None
        return _MediaStoreOcrCache(
            store=self._get_media_store(),
            media_id=media_record.media_id,
            params=self._ocr_params(),
            counters=self.counters,
        )

    def _harvest_image(self, path: str, file_name: str, size: int) -> MediaRecord | None:
        """Store an image attachment in the MediaStore if it passes the media filters.

        Returns the MediaRecord, or None when the attachment is not an image or
        is filtered out (too small, too large, too many pixels, undecodable, or
        too few pixels per side). Every rejection is tallied per reason so the
        run summary can show which filter is doing the work.
        """
        cfg = self.settings.media
        ext = (_lower_ext(file_name) or os.path.splitext(path)[1]).lstrip(".").lower()
        if ext not in {e.lower().lstrip(".") for e in cfg.allowed_ext}:
            # Only count files that look like an image; documents (pdf, docx)
            # are not harvest candidates and would swamp the counter.
            if ext in _IMAGE_EXT_HINTS:
                self.counters.drop("allowed_ext")
            return None
        if size < cfg.min_bytes:
            self.counters.drop("min_bytes")
            return None
        if size > cfg.max_bytes:
            self.counters.drop("max_bytes")
            return None

        try:
            with open(path, "rb") as fh:
                data = fh.read()
        except OSError as exc:
            logger.warning("Image read failed | %s | %s", path, exc)
            return None

        # Vector formats have no raster dimensions and never reach a raster
        # decode; every other extension has to clear the pixel guard first.
        if not imageguard.is_vector(ext):
            probe = imageguard.probe_pixels(data, max_pixels=cfg.max_pixels)
            if not probe.accepted:
                # Fail closed. This branch used to be "dimensions unknown, skip
                # the dimension filter", which let precisely the pathological
                # files (decompression bombs, truncated headers) through to the
                # store AND to Tesseract.
                self.counters.drop(probe.reason)
                logger.warning(
                    "Image refused | reason=%s | file=%s | bytes=%d | dims=%s",
                    probe.reason,
                    file_name,
                    size,
                    probe.describe(),
                )
                return None
            # An accepted probe always carries the dimensions.
            assert probe.width is not None
            assert probe.height is not None
            if probe.width < cfg.min_dimensions or probe.height < cfg.min_dimensions:
                self.counters.drop("min_dimensions")
                return None

        try:
            record = self._get_media_store().put(data, ext=ext)
        except Exception as exc:
            logger.warning("MediaStore put failed | %s | %s", path, exc)
            return None

        self.counters.harvested += 1
        return record

    def _record_media(
        self,
        record,
        file_name: str,
        ocr_text: str,
        page_id: str,
        position: int | None,
        image_lookup: dict[str, dict],
    ) -> None:
        """Write the media / media_refs rows and register the marker lookup entry."""
        self.db.upsert_media(
            media_id=record.media_id,
            ext=record.ext,
            mime=record.mime,
            byte_size=record.byte_size,
            width=record.width,
            height=record.height,
            ocr_text=ocr_text or "",
        )
        if page_id:
            self.db.upsert_media_ref(
                media_id=record.media_id,
                ref_kind="page",
                ref_id=page_id,
                file_name=file_name,
                position=position,
            )
        image_lookup[file_name] = {
            "media_id": record.media_id,
            "file_name": file_name,
            "ocr_excerpt": " ".join((ocr_text or "").split())[:MARKER_EXCERPT_CHARS],
        }

    def _export_fingerprint(self, zip_path: Path, space_key: str) -> str:
        """What the pages of a space depend on: the ZIP's content, and how it is read."""
        media = self.settings.media
        with zipfile.ZipFile(zip_path) as zf:
            members = sorted((i.filename, i.CRC, i.file_size) for i in zf.infolist())
        parts = (
            EXTRACTION_VERSION,
            self._ocr_params(),
            self.settings.ocr.vlm_description_language if self.settings.ocr.vlm_enabled else "",
            (media.min_bytes, media.max_bytes, media.max_pixels, media.min_dimensions),
            sorted(media.allowed_ext),
            # An XML export also removes the HTML exports that are no longer there.
            sorted(self._newer_pages.get(space_key, ())),
            sorted(self._newer_attachments.get(space_key, ())),
            members,
        )
        return hashlib.sha256(repr(parts).encode("utf-8")).hexdigest()

    def _extract_space_key_from_xml(self, entities_path: str, zip_path: Path) -> str:
        """The spaceKey in entities.xml, else one derived from the file name."""
        return _space_key_in_xml(entities_path) or _derive_space_key_from_filename(zip_path)


# --- Module-level helpers ---


def _newest_first(paths: Iterable[Path]) -> list[Path]:
    """ZIPs by age, the newest first: the export time, then the file's, then the name."""

    def key(path: Path) -> tuple[datetime, int, str]:
        try:
            modified = path.stat().st_mtime_ns
        except OSError:  # gone or unreadable: opening it reports that
            modified = 0
        return _export_time(path), modified, path.name

    return sorted(paths, key=key, reverse=True)


def _export_time(path: Path) -> datetime:
    """When an export was made, in UTC: the date inside the ZIP, else the file's own.

    A copy or a download gives the file a new date and leaves the one inside. That one has no
    time zone and is read as local time. It can then be hours late, but an export is never made
    after its file was written, so the earlier of the two counts.
    """
    try:
        modified = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    except OSError:
        return datetime.fromtimestamp(0, UTC)
    try:
        with zipfile.ZipFile(path) as zf:
            members = zf.infolist()
        dates = [i.date_time for i in members if i.filename.rsplit("/", 1)[-1] == "entities.xml"]
        date = max(dates or [i.date_time for i in members])
        if date[0] <= 1980:  # the first date a ZIP can hold: none was given
            return modified
        return min(modified, datetime(*date).astimezone(UTC))
    except (OSError, ValueError, OverflowError, zipfile.BadZipFile):
        return modified


def _utc(moment: datetime) -> datetime:
    """A time without a zone is UTC."""
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _space_key_in_xml(entities_path: str) -> str | None:
    """The spaceKey property in entities.xml, or None without one (or without valid XML)."""
    import xml.etree.ElementTree as ET

    try:
        tree = ET.parse(entities_path)
        root = tree.getroot()
        for obj in root.findall(".//{*}object"):
            cls = obj.attrib.get("class", "")
            if "Space" in cls:
                for prop in obj.findall("{*}property"):
                    if prop.attrib.get("name") == "key" and prop.text and prop.text.strip():
                        return prop.text.strip()
    except Exception as exc:
        logger.debug("Could not extract spaceKey from XML: %s", exc)
    return None


def _require_html_export(unzip_dir: Path, zip_name: str) -> None:
    """Raise when the unpacked ZIP holds no page and no attachment: it is no export."""
    has_page = any(
        name.lower().endswith((".html", ".htm"))
        for _, _, names in os.walk(unzip_dir)
        for name in names
    )
    if not has_page and next(_iter_attachments_by_scan(unzip_dir), None) is None:
        raise ValueError(f"no entities.xml, HTML page, or attachment in {zip_name}")


def _derive_space_key_from_filename(zip_path: Path) -> str:
    """Derive a space key from the ZIP filename.

    Examples:
        Confluence-space-export-HR.zip    → "HR"
        Confluence-space-export-092029.zip → "092029"
        my-space-IT.zip                   → "IT"
    """
    stem = zip_path.stem
    # Try to find an uppercase word at the end (common for space keys)
    match = re.search(r"[A-Z]{2,}$", stem)
    if match:
        return match.group()
    # Try last hyphen-separated segment
    parts = stem.replace("_", "-").split("-")
    if parts:
        last = parts[-1].strip()
        if last:
            return last.upper()
    return stem.upper()[:20]


def _index_files_by_basename(unzip_dir: Path) -> dict[str, list[str]]:
    """Build a map of lowercase basename → list of full paths."""
    m: dict[str, list[str]] = {}
    for root, _, files in os.walk(unzip_dir):
        for fn in files:
            base = fn.lower()
            m.setdefault(base, []).append(os.path.join(root, fn))
    return m


def _find_attachment_file(
    att: dict,
    files_by_base: dict[str, list[str]],
    unzip_dir: Path,
) -> str | None:
    """Best-effort matching of an attachment dict to a file on disk."""
    aid = (att.get("attachment_id") or "").strip()
    fname = (att.get("file_name") or "").strip()

    if aid:
        candidates = files_by_base.get(aid.lower())
        if candidates:
            return candidates[0]
        aid_l = aid.lower()
        for root, _, files in os.walk(unzip_dir):
            for fn in files:
                p = os.path.join(root, fn)
                if aid_l in p.lower():
                    return p

    if fname:
        basename = os.path.basename(fname)
        candidates = files_by_base.get(basename.lower())
        if candidates:
            return candidates[0]
        fname_l = basename.lower()
        for root, _, files in os.walk(unzip_dir):
            for fn in files:
                p = os.path.join(root, fn)
                if fname_l in p.lower():
                    return p

    return None


def _iter_attachments_by_scan(unzip_dir: Path):
    """Scan for allowed attachment files (HTML-export path)."""
    for root_dir, _, files in os.walk(unzip_dir):
        for fn in files:
            ext = os.path.splitext(fn.lower())[1]
            if ext in ATTACH_EXT_ALLOW:
                yield os.path.join(root_dir, fn), fn
