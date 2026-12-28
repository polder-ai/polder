"""Jira system XML backup ZIP fetcher.

Reads `*.zip` files from the exports directory (`pipeline.exports_dir`),
extracts to a temp dir, locates
`entities.xml`, parses it via the streaming xml_parser, composes per-issue
documents via content_extractor, and upserts everything into the database.

The ZIP layout produced by Jira Server 7.x system backup:

    backup-2024-01-01.zip
      entities.xml
      activeobjects.xml         (ignored — plugin data)
      attachments/
        <project_id>/<issue_id>/<attachment_id>

Attachment binaries are stored without an extension; the mimetype lives in
`entities.xml`. When `media.enabled` is set we selectively read only the
image attachments (never the whole tree), push the bytes into the shared
content-addressed MediaStore, OCR them with Tesseract, and hand the OCR
text back so `content_extractor` can place image markers in the issue text.
Everything else in the ZIP stays untouched.

Older Jira versions record a pasted screenshot with a generic binary
mimetype (or none at all), so selecting on `image/*` alone silently drops
exactly the inline screenshots that make an issue understandable. Those
attachments therefore take a second path: the file-name
extension narrows the candidates down to `media.allowed_ext`, and a
magic-byte check on the leading bytes read from the ZIP decides. The name is
only a hint — the bytes are the evidence, because backup members carry no
extension of their own.

OCR results are cached in the MediaStore sidecar next to the bytes, keyed by
the sha256 and an OCR-parameter fingerprint, so a re-ingest of unchanged
images never pays for Tesseract twice. Every rejected image is tallied per
filter reason in `self.media_counters`, which the orchestrator logs as one
summary line at the end of the run.
"""

from __future__ import annotations

import io
import logging
import tempfile
import zipfile
import zlib
from collections.abc import Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from polder_agent_jira.config import MediaConfig, Settings, resolve_media_root
from polder_agent_jira.fetcher.base import BaseFetcher
from polder_agent_jira.processor.content_extractor import compose_issue_document
from polder_agent_jira.processor.xml_parser import JiraSnapshot, iter_issues, parse_entities_xml
from polder_agent_jira.storage.database import Database
from polder_agent_jira.storage.versioning import EXTRACTION_VERSION
from polder_sdk.imageguard import probe_pixels
from polder_sdk.mediastore import MediaStore
from polder_sdk.tesseract import PROGRAM, Tesseract, find_tesseract

logger = logging.getLogger("jira.fetcher.zip")

# The Tesseract in use, see configure_tesseract().
# A missing binary is not fatal: OCR degrades to an empty string.
_tesseract = Tesseract(PROGRAM)
_timeout_s: float = 60
# Tesseract languages when media.ocr_languages is empty, and the page-segmentation
# mode. Both are part of the OCR cache fingerprint (and therefore of full_text):
# changing them re-OCRs every image on the next run.
DEFAULT_OCR_LANGUAGES: tuple[str, ...] = ("eng",)
_TESS_PSM = "6"

# Only these mimetypes are pulled out of the ZIP. The stored file extension
# is derived from the mimetype because backup members have no extension.
_EXT_BY_MIME: dict[str, str] = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/pjpeg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
    "image/svg+xml": "svg",
}

# Formats Tesseract cannot read directly.
_NON_RASTER_EXT = frozenset({"svg"})

# Mimetypes that say "some binary file" and nothing more. Jira Server writes
# these for pasted screenshots, so they are the entry point of the octet-stream
# fallback rather than a reason to skip the attachment.
_GENERIC_BINARY_MIME: frozenset[str] = frozenset(
    {
        "application/octet-stream",
        "binary/octet-stream",
    }
)

# File-name extensions that look like an image without necessarily being in
# `media.allowed_ext`. Only these count towards the `allowed_ext` drop reason
# on the fallback path — a `.pdf` or `.docx` attachment is no image candidate
# at all and would drown out the signal of a too-strict extension filter.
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

# Spellings of one and the same format; folded together so an operator who
# configures only "jpeg" still gets the JPEG the sniffer reports as "jpg".
_EXT_SYNONYMS: dict[str, str] = {"jpeg": "jpg"}

# Enough for the longest signature below (WEBP needs 12 bytes).
_MAGIC_HEADER_BYTES: int = 16


def _canonical_ext(ext: str) -> str:
    """Lower-case, dotless extension with format synonyms folded together."""
    ext = ext.strip().lower().lstrip(".")
    return _EXT_SYNONYMS.get(ext, ext)


def _image_extension(mime: str | None) -> str:
    """Return the store extension for an image mimetype ('' when not an image)."""
    if not mime:
        return ""
    return _EXT_BY_MIME.get(mime.strip().lower().split(";", 1)[0], "")


def _is_image_mime(mime: str | None) -> bool:
    """True for any `image/*` mimetype, also the ones the store cannot keep.

    Separates two drop reasons: an `application/pdf` attachment is
    simply not an image (`non_image_mime`), while an `image/tiff` one is an
    image the store has no extension for (`allowed_ext`).
    """
    if not mime:
        return False
    return mime.strip().lower().split(";", 1)[0].startswith("image/")


def _is_generic_binary_mime(mime: str | None) -> bool:
    """True when Jira recorded no usable mimetype for an attachment.

    Missing, empty and generic binary types all mean the same thing here:
    the mimetype carries no information, so the decision has to come from
    the bytes instead.
    """
    if not mime or not mime.strip():
        return True
    return mime.strip().lower().split(";", 1)[0] in _GENERIC_BINARY_MIME


def _name_extension(file_name: str) -> str:
    """Canonical extension of an attachment file name ('' when it has none)."""
    return _canonical_ext(Path(file_name.strip()).suffix)


def sniff_image_ext(head: bytes) -> str | None:
    """Identify raster image bytes by their signature.

    Args:
        head: the leading bytes of a file; `_MAGIC_HEADER_BYTES` is enough.

    Returns:
        The store extension for a recognised format, or None. None is the
        answer for everything the store cannot serve as an image — including
        formats that genuinely are images (TIFF, BMP) but that Pillow and
        the browser would have to guess at, and including SVG, which is XML
        text and has no signature worth trusting.
    """
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if head.startswith(b"\xff\xd8\xff"):
        return "jpg"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return "gif"
    if head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return "webp"
    return None


def _allowed_extensions(cfg: MediaConfig) -> frozenset[str]:
    """Canonicalized `media.allowed_ext` set for the octet-stream fallback path."""
    return frozenset(_canonical_ext(e) for e in (cfg.allowed_ext or []) if e)


def _read_member_head(zf: zipfile.ZipFile, member: str) -> bytes:
    """Read only the leading bytes of a ZIP member, not the whole file."""
    with zf.open(member) as fh:
        return fh.read(_MAGIC_HEADER_BYTES)


def configure_tesseract(path: str = "", timeout_s: float = 60) -> None:
    """Select the Tesseract: ``media.tesseract_path``, the one in the Polder bundle, or PATH.

    ``timeout_s`` is what one image may take (``media.ocr_timeout_s``); 0 = no limit.
    """
    global _tesseract, _timeout_s
    _tesseract = find_tesseract(path)
    _timeout_s = timeout_s


_TESS_VERSION: str | None = None


def _tesseract_version() -> str:
    """Tesseract version string, or 'unavailable' when the binary is missing.

    Resolved once per process (one subprocess call) and folded into the OCR
    cache fingerprint, so upgrading Tesseract invalidates the cached text
    instead of pinning it to whatever the previous release produced.
    """
    global _TESS_VERSION
    if _TESS_VERSION is None:
        try:
            import pytesseract  # noqa: F401 - an optional extra: without it there is no OCR

            # Without what follows a dash ("5.3.0-46-g1569"), as pytesseract writes it.
            _TESS_VERSION = _tesseract.version(_timeout_s).partition("-")[0]
        except Exception:  # a missing binary is not fatal
            _TESS_VERSION = "unavailable"
    return _TESS_VERSION


def _tess_lang(languages: Sequence[str] | None) -> str:
    """Tesseract ``lang`` argument for media.ocr_languages (``eng+deu`` style)."""
    return "+".join(languages or DEFAULT_OCR_LANGUAGES)


def ocr_params_fingerprint(
    vlm_enabled: bool = False,
    vlm_model: str = "",
    vlm_min_chars: int = 0,
    languages: Sequence[str] | None = None,
) -> str:
    """Opaque fingerprint of the OCR settings in use.

    `MediaStore.get_ocr()` treats a differing fingerprint as a cache miss, so
    changing the engine, the language set or the page-segmentation mode
    re-OCRs instead of silently serving stale text.

    The VLM second pass joins the fingerprint ONLY while it is enabled: with
    the defaults the string is byte-identical to what it was before the VLM
    existed, so merely shipping the feature invalidates nothing — flipping
    `media.vlm_enabled` is what invalidates the cache.
    """
    base = f"tesseract-{_tesseract_version()}|{_tess_lang(languages)}|--psm {_TESS_PSM}"
    if vlm_enabled:
        return f"{base}|vlm|{vlm_model}|{vlm_min_chars}"
    return base


def _ocr_image_bytes(data: bytes, lang: str) -> str | None:
    """OCR raster image bytes with Tesseract in ``lang`` (``eng+deu`` style).

    Returns:
        The recognised text (possibly ""), or None when pytesseract/Pillow or
        the tesseract binary itself failed. None is deliberately distinct from
        "": a failed run must not be cached as "this image has no text".
    """
    try:
        import pytesseract
        from PIL import Image

        with Image.open(io.BytesIO(data)) as source:
            image: Any = source
            if image.mode in ("RGBA", "LA") or ("transparency" in image.info):
                # Flatten transparency onto white; Tesseract reads dark-on-
                # light far better than dark-on-transparent.
                image = image.convert("RGBA")
                background = Image.new("RGBA", image.size, (255, 255, 255, 255))
                image = Image.alpha_composite(background, image).convert("RGB")
            else:
                image = image.convert("RGB")
            with _tesseract.selected(pytesseract):
                text = pytesseract.image_to_string(
                    image,
                    lang=lang,
                    config=f"--psm {_TESS_PSM}",
                    timeout=_timeout_s,
                )
        return str(text or "").strip()
    except Exception as exc:  # degrade, never fail ingestion
        logger.warning("OCR failed (%s) — continuing without OCR text", exc)
        return None


def _index_attachment_members(zf: zipfile.ZipFile) -> dict[str, str]:
    """Map "<project_id>/<issue_id>/<attachment_id>" → real ZIP member name.

    Backups are sometimes wrapped in an extra top-level folder, so we key on
    the last three path segments instead of assuming an exact prefix.
    """
    index: dict[str, str] = {}
    for name in zf.namelist():
        if name.endswith("/"):
            continue
        parts = [p for p in name.replace("\\", "/").split("/") if p]
        if len(parts) < 4 or "attachments" not in parts:
            continue
        index.setdefault("/".join(parts[-3:]), name)
    return index


def _age_key(path: Path) -> tuple[int, str]:
    """Sorts ZIPs oldest first by modification time; the name decides between equal times."""
    try:
        return path.stat().st_mtime_ns, path.name
    except OSError:  # gone or unreadable: opening it reports that
        return 0, path.name


def _is_before(updated: str | None, stored: str | None) -> bool:
    """Whether an update time lies before the stored one; False when one of them is unreadable."""
    try:
        return datetime.fromisoformat(updated or "") < datetime.fromisoformat(stored or "")
    except (TypeError, ValueError):
        return False


class ZipFetcher(BaseFetcher):
    """Ingest Jira system XML backup ZIPs from the exports directory."""

    def __init__(
        self, settings: Settings, db: Database, exports_dir: str | Path | None = None
    ) -> None:
        super().__init__(settings, db)
        self.exports_dir = Path(
            exports_dir if exports_dir is not None else settings.pipeline.exports_dir
        )
        self._vlm: Any = None  # lazy, see _get_vlm_client()
        configure_tesseract(settings.media.tesseract_path, settings.media.ocr_timeout_s)

    def fetch(self) -> dict[str, int]:
        # Of an issue in several backups, the newest one is written last and stays (#532). When that
        # backup is broken, an older one does not put its issues back: see _drop_older_issues().
        zips = (
            sorted(self.exports_dir.glob("*.zip"), key=_age_key)
            if self.exports_dir.exists()
            else []
        )
        if not zips:
            self._report_no_sources()
            return {}

        per_project: dict[str, int] = {}
        for zpath in zips:
            logger.info("processing backup ZIP: %s", zpath.name)
            try:
                counts = self._process_zip(zpath)
            except Exception as exc:  # one unreadable export must not stop the others
                logger.error("export %s failed: %s", zpath.name, exc, exc_info=True)
                self.failed_sources.append(zpath.name)
                continue
            for k, v in counts.items():
                per_project[k] = per_project.get(k, 0) + v

        return per_project

    def _report_no_sources(self) -> None:
        """Flag and log a run that found no export ZIPs at all.

        Zero source files against a database that already holds issues is
        almost certainly an environment error (the exports were never copied
        onto this machine), not a legitimate empty run. Saying so loudly, and
        setting `silent_noop` so the orchestrator can turn it into exit code 2,
        keeps such a run from reporting status=ok while ingesting nothing. A
        genuinely empty database stays a plain info line.
        """
        searched = (
            self.exports_dir if self.exports_dir.is_absolute() else self.exports_dir.resolve()
        )
        known_issues = self.db.count_issues()
        if known_issues > 0:
            self.silent_noop = True
            logger.warning(
                "no ZIP files found in %s, but the database already holds %d "
                "issues — the exports are probably missing on this machine; "
                "nothing was ingested",
                searched,
                known_issues,
            )
        else:
            logger.info(
                "no ZIP files found in %s and the database is empty — nothing to ingest yet",
                searched,
            )

    def _process_zip(self, zpath: Path) -> dict[str, int]:
        with tempfile.TemporaryDirectory(prefix="jira-backup-") as tmp:
            tmp_path = Path(tmp)
            with zipfile.ZipFile(zpath) as zf:
                # Only extract entities.xml to disk — attachment images are
                # read straight from the archive, everything else is skipped.
                entities_member = None
                for name in zf.namelist():
                    if Path(name).name == "entities.xml":
                        entities_member = name
                        break
                if not entities_member:
                    raise ValueError("no entities.xml in the ZIP")
                zf.extract(entities_member, tmp_path)

                entities_path = tmp_path / entities_member
                snapshot = parse_entities_xml(entities_path)
                self._drop_older_issues(snapshot, zpath.name)

                ocr_by_issue: dict[str, dict[str, str]] = {}
                if self.settings.media.enabled:
                    ocr_by_issue = self._harvest_images(zf, snapshot)
                else:
                    logger.info("media.enabled=false — skipping image harvest")

            return self._ingest_snapshot(snapshot, ocr_by_issue)

    def _drop_older_issues(self, snap: JiraSnapshot, zip_name: str) -> None:
        """Leave out the issues that the database holds in a later state than this backup."""
        stored = self.db.get_issue_update_times()
        older = {
            issue_id: row["key"]
            for issue_id, row in snap.issues.items()
            if _is_before(row.get("updated"), stored.get(row["key"]))
        }
        for issue_id, issue_key in older.items():
            del snap.issues[issue_id]
            snap.attachments.pop(issue_key, None)  # or their images would be harvested
        if older:
            logger.info(
                "%s: %d issue(s) skipped, the database holds a later state", zip_name, len(older)
            )

    # --- Image harvest ---

    def _harvest_images(self, zf: zipfile.ZipFile, snap: JiraSnapshot) -> dict[str, dict[str, str]]:
        """Store image attachments in the MediaStore and OCR them.

        Returns `{issue_key: {file_name: ocr_text}}` for the harvested
        images; used for the image markers and for `attachments.extracted_text`.
        """
        cfg = self.settings.media
        # load_config() anchors media.dir to the configuration directory, so the
        # store never follows the working directory of whoever started the run.
        store = MediaStore(resolve_media_root(cfg))
        members = _index_attachment_members(zf)
        counters = self.media_counters
        allowed_ext = _allowed_extensions(cfg)

        # A Jira system backup can be taken with or without attachment BYTES.
        # Without them entities.xml still lists every FileAttachment, so the
        # attachment rows and their deep links land fine while not a single
        # image can be harvested, and the wiki-markup rewrite keeps emitting
        # image markers regardless. Say it once, up front, instead of leaving
        # an operator to wonder why the media summary reads zero.
        n_known = sum(len(v) for v in snap.attachments.values())
        if n_known and not members:
            logger.warning(
                "The export lists %d attachment(s) but holds no file at all "
                "under attachments/: this backup was made without attachment "
                "files. Deep links to Jira keep working, but no images are "
                "harvested and the image markers in the text stay without OCR "
                "text.",
                n_known,
            )

        ocr_by_issue: dict[str, dict[str, str]] = {}

        for issue_key, attachments in snap.attachments.items():
            for position, att in enumerate(attachments):
                mime = att.get("mime")
                file_name = att.get("file_name") or f"attachment-{att.get('attachment_id')}"

                ext = _image_extension(mime)
                needs_sniff = False
                if not ext:
                    if _is_image_mime(mime):
                        counters.drop("allowed_ext")
                        continue
                    if not _is_generic_binary_mime(mime):
                        counters.drop("non_image_mime")
                        continue
                    # Octet-stream fallback: the mimetype says nothing, so let the
                    # file name pick candidates and the bytes cast the deciding vote.
                    name_ext = _name_extension(file_name)
                    if name_ext not in allowed_ext:
                        counters.drop(
                            "allowed_ext" if name_ext in _IMAGE_EXT_HINTS else "non_image_mime",
                        )
                        continue
                    needs_sniff = True

                key = "/".join(
                    (
                        str(att.get("project_id") or ""),
                        str(att.get("issue_id") or ""),
                        str(att.get("attachment_id") or ""),
                    )
                )
                member = members.get(key)
                if member is None:
                    counters.members_missing += 1
                    logger.debug("attachment member not in ZIP: %s (%s)", key, issue_key)
                    continue

                # The mimetype recorded in the XML; replaced by the sniffed one
                # below, because storing "application/octet-stream" would make
                # GET /v1/media/{media_id} serve an image the browser won't render.
                store_mime = mime or ""
                try:
                    if zf.getinfo(member).file_size > cfg.max_bytes:
                        counters.drop("max_bytes")
                        continue
                    if needs_sniff:
                        sniffed = sniff_image_ext(_read_member_head(zf, member))
                        if sniffed is None:
                            logger.debug(
                                "attachment %s (%s) is named like an image but its "
                                "bytes are not one — skipped",
                                file_name,
                                issue_key,
                            )
                            counters.drop("magic_mismatch")
                            continue
                        if sniffed not in allowed_ext:
                            counters.drop("allowed_ext")
                            continue
                        ext, store_mime = sniffed, ""
                    data = zf.read(member)
                except (KeyError, OSError, zipfile.BadZipFile, zlib.error) as exc:
                    logger.warning("could not read attachment %s: %s", member, exc)
                    counters.members_missing += 1
                    continue

                if len(data) < cfg.min_bytes:
                    counters.drop("min_bytes")
                    continue
                if len(data) > cfg.max_bytes:
                    counters.drop("max_bytes")
                    continue

                # Vector formats have no raster dimensions and never reach a
                # raster decode; every other extension clears the pixel guard
                # before the store and Tesseract ever see the bytes.
                if ext not in _NON_RASTER_EXT:
                    probe = probe_pixels(data, max_pixels=cfg.max_pixels)
                    if not probe.accepted:
                        # Fail closed. This used to be "dimensions unknown, skip
                        # the filter", which let precisely the pathological
                        # files (decompression bombs, truncated headers) in.
                        counters.drop(probe.reason)
                        logger.warning(
                            "image refused: reason=%s issue=%s bytes=%d dims=%s",
                            probe.reason,
                            issue_key,
                            len(data),
                            probe.describe(),
                        )
                        continue
                    if (probe.width or 0) < cfg.min_dimensions or (
                        probe.height or 0
                    ) < cfg.min_dimensions:
                        counters.drop("min_dimensions")
                        continue

                try:
                    # An empty mime lets the store derive it from the extension,
                    # which for a sniffed image is the only honest answer.
                    record = store.put(data, ext=ext, mime=store_mime)
                except (OSError, ValueError) as exc:
                    logger.warning("could not store image %s: %s", file_name, exc)
                    counters.store_errors += 1
                    continue

                ocr_text = ""
                if cfg.ocr_enabled and ext not in _NON_RASTER_EXT:
                    ocr_text = self._ocr_with_cache(store, record.media_id, data, ext)

                self.db.upsert_media(
                    media_id=record.media_id,
                    ext=record.ext,
                    mime=record.mime,
                    byte_size=record.byte_size,
                    width=record.width,
                    height=record.height,
                    ocr_text=ocr_text,
                )
                self.db.add_media_ref(
                    media_id=record.media_id,
                    ref_kind="issue",
                    ref_id=issue_key,
                    file_name=file_name,
                    position=position,
                )
                ocr_by_issue.setdefault(issue_key, {})[file_name] = ocr_text
                counters.harvested += 1

        logger.info("%s", counters.format_summary())
        return ocr_by_issue

    def _ocr_with_cache(self, store: MediaStore, media_id: str, data: bytes, ext: str = "") -> str:
        """OCR one image, reusing the MediaStore sidecar when it is still valid.

        The store is content-addressed, so the same bytes always land on the
        same `media_id` — a cache hit means Tesseract already saw exactly this
        image under exactly these parameters and produced exactly this text.
        Re-OCR therefore leaves `full_text` byte-identical.

        When the VLM second pass is enabled, a too-short Tesseract result is
        retried through the vision model before caching (hybrid OCR). A FAILED
        second pass keeps the Tesseract text but skips the cache write — same
        rule as an engine failure: a poor result must never be pinned under
        the vlm-enabled fingerprint.
        """
        params = self._ocr_params()
        try:
            cached = store.get_ocr(media_id, params=params)
        except OSError as exc:
            logger.warning("OCR cache unreadable for %s: %s", media_id[:12], exc)
            cached = None

        if cached is not None:
            self.media_counters.ocr_cache_hits += 1
            return cached

        text = _ocr_image_bytes(data, _tess_lang(self.settings.media.ocr_languages))
        self.media_counters.ocr_ran += 1
        if text is None:
            # Engine failure — never cache it as "this image has no text".
            return ""
        text, cache_ok = self._vlm_second_pass(text, data, ext)
        if not cache_ok:
            return text
        try:
            store.put_ocr(media_id, text, params=params)
        except (OSError, ValueError) as exc:
            logger.warning("could not cache OCR text for %s: %s", media_id[:12], exc)
        return text

    def _ocr_params(self) -> str:
        """Fingerprint of the OCR settings in use: languages and the VLM second pass.

        The VLM pass only joins while `media.vlm_enabled` is on, so flipping the
        flag invalidates the cache; so does changing `media.ocr_languages`.
        """
        cfg = self.settings.media
        if not cfg.vlm_enabled:
            return ocr_params_fingerprint(languages=cfg.ocr_languages)
        return ocr_params_fingerprint(
            vlm_enabled=True,
            vlm_model=cfg.vlm_model,
            vlm_min_chars=cfg.vlm_min_tesseract_chars,
            languages=cfg.ocr_languages,
        )

    def _get_vlm_client(self) -> Any:
        """The configured VLM client, or None while `media.vlm_enabled` is off.

        Built once per fetcher; the client is a stateless stdlib-HTTP wrapper
        from polder_sdk.vlm_ocr.
        """
        cfg = self.settings.media
        if not cfg.vlm_enabled:
            return None
        if self._vlm is None:
            from polder_sdk.vlm_ocr import VlmOcrClient

            self._vlm = VlmOcrClient(cfg.vlm_host, cfg.vlm_model, cfg.vlm_timeout_s)
        return self._vlm

    def _vlm_second_pass(self, text: str, data: bytes, ext: str) -> tuple[str, bool]:
        """Run the optional VLM pass when the Tesseract text is too short.

        Returns `(text, cache_ok)`. `cache_ok` is False only when the pass
        was needed but failed: the Tesseract text still reaches the marker,
        but the caller must not cache it, so the next run retries the VLM.
        Single attempt on purpose — the OCR flow has no retry pattern, and a
        batch pipeline simply picks the image up again next run.
        """
        cfg = self.settings.media
        client = self._get_vlm_client()
        if client is None or len(text.strip()) >= cfg.vlm_min_tesseract_chars:
            return text, True
        from polder_sdk.vlm_ocr import VlmOcrError

        try:
            vlm_text = client.extract(data, ext)
        except VlmOcrError as exc:
            logger.warning(
                "VLM second pass failed (%s) — keeping Tesseract result, not caching", exc
            )
            return text, False
        logger.debug(
            "VLM second pass used: tesseract=%d chars, vlm=%d chars",
            len(text.strip()),
            len(vlm_text),
        )
        return vlm_text, True

    def _ingest_snapshot(
        self,
        snap: JiraSnapshot,
        ocr_by_issue: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, int]:
        ocr_by_issue = ocr_by_issue or {}

        # Register projects first
        for prow in snap.projects.values():
            self.db.upsert_project(
                project_key=prow["key"],
                name=prow.get("name", ""),
                lead=prow.get("lead"),
                source="zip",
            )

        per_project: dict[str, int] = {}
        for issue in iter_issues(snap):
            pkey = issue["project_key"]
            if not pkey:
                continue

            images = ocr_by_issue.get(issue["issue_key"], {})
            full_text = compose_issue_document(issue, images)
            self.db.upsert_issue(
                project_key=pkey,
                issue_key=issue["issue_key"],
                summary=issue["summary"],
                description=issue["description"],
                full_text=full_text,
                extraction_version=EXTRACTION_VERSION,
                issue_type=issue["issue_type"],
                status=issue["status"],
                priority=issue["priority"],
                reporter=issue["reporter"],
                assignee=issue["assignee"],
                resolution=issue["resolution"],
                created=issue["created"],
                updated=issue["updated"],
                source="zip",
            )

            if issue["comments"]:
                self.db.replace_comments(issue["issue_key"], issue["comments"])
            if issue["attachments"]:
                for a in issue["attachments"]:
                    self.db.upsert_attachment(
                        issue_key=issue["issue_key"],
                        attachment_id=a["attachment_id"],
                        file_name=a["file_name"],
                        mime=a["mime"],
                        extracted_text=images.get(a["file_name"], ""),
                    )
            if issue["links"]:
                self.db.replace_links(issue["issue_key"], issue["links"])
            if issue["transitions"]:
                self.db.replace_transitions(issue["issue_key"], issue["transitions"])

            per_project[pkey] = per_project.get(pkey, 0) + 1

        for pkey in per_project:
            self.db.update_project_synced_at(pkey)

        return per_project
