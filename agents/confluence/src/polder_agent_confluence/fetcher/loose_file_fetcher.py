"""Loose-file fetcher for standalone documents dropped directly into exports/.

Some Confluence spaces cannot be exported as ZIP/XML (for example when the space export
function fails or is unavailable for that space). For those cases, standalone document files
(PDF, DOCX, ...) can be placed directly in exports/, so not inside a .zip and not in
exports/unzipped/. This fetcher processes each such file as one "page" within the single
space configured through `loose_files.space_key` in config.yaml.

It uses the same extraction logic as regular attachments
(content_extractor.extract_attachment_text): no separate extraction code, so no impact on
EXTRACTION_VERSION.
"""

import logging
from pathlib import Path

from polder_agent_confluence.config import Settings
from polder_agent_confluence.fetcher.base import BaseFetcher
from polder_agent_confluence.processor.content_extractor import (
    ATTACH_EXT_ALLOW,
    MIN_ATTACH_SIZE_BYTES,
    _lower_ext,
    extract_attachment_text,
)
from polder_agent_confluence.storage.database import Database
from polder_agent_confluence.storage.versioning import EXTRACTION_VERSION

logger = logging.getLogger("confluence.fetcher.loose_file")


class LooseFileFetcher(BaseFetcher):
    """Fetcher that processes standalone document files placed directly in exports/.

    Each file found is treated as one page within the space configured through
    `loose_files.space_key`. Subfolders (including exports/unzipped/) are ignored; those
    belong to the ZipFetcher.
    """

    def __init__(self, settings: Settings, db: Database, exports_dir: str | Path = "exports"):
        super().__init__(settings, db)
        self.exports_dir = Path(exports_dir)

    def fetch(self) -> dict[str, int]:
        """Process all loose document files directly in exports/.

        Returns {space_key: pages_processed}.
        """
        cfg = self.settings.loose_files
        if not cfg.enabled:
            return {}

        space_key = cfg.space_key.strip()
        if not space_key:
            logger.warning(
                "loose_files.enabled=true but no loose_files.space_key configured — skipped"
            )
            return {}

        files = self._discover_files()
        if not files:
            logger.info("No loose document files found in %s", self.exports_dir)
            return {}

        logger.info(
            "Found %d loose file(s) in %s for space=%s",
            len(files),
            self.exports_dir,
            space_key,
        )
        self.db.upsert_space(space_key, name=cfg.space_name, source="local_file")

        count = 0
        for path in files:
            if self._process_file(path, space_key):
                count += 1

        return {space_key: count}

    def _discover_files(self) -> list[Path]:
        """Find allowed document files directly in exports_dir (non-recursive)."""
        if not self.exports_dir.is_dir():
            return []
        found = []
        for entry in sorted(self.exports_dir.iterdir()):
            if not entry.is_file():
                continue  # skips unzipped/ and any other subfolder
            ext = _lower_ext(entry.name)
            if ext not in ATTACH_EXT_ALLOW:
                continue
            if entry.stat().st_size < MIN_ATTACH_SIZE_BYTES:
                continue
            found.append(entry)
        return found

    def _process_file(self, path: Path, space_key: str) -> bool:
        """Extract text from one file and upsert it as a page. Returns True if indexed."""
        extracted = extract_attachment_text(
            str(path),
            "",
            path.name,
            max_pixels=self.settings.media.max_pixels,
            ocr_languages=self.settings.ocr.languages,
        )
        if not extracted.strip():
            logger.warning("No text extracted from %s — skipped", path.name)
            return False

        page_id = f"local:{path.name}"
        self.db.upsert_page(
            space_key=space_key,
            page_id=page_id,
            title=path.stem,
            full_text=extracted,
            extraction_version=EXTRACTION_VERSION,
            source="local_file",
        )
        logger.info(
            "Loose file indexed | %s | space=%s | chars=%d",
            path.name,
            space_key,
            len(extracted),
        )
        return True
