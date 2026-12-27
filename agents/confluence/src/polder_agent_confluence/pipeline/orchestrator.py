"""Pipeline orchestrator: coordinates the fetchers that write into the database.

Used by the pipeline command (``cli/run_pipeline.py``):

    orchestrator = Orchestrator(settings, db)
    result = orchestrator.run(sync_api=False, space_key=None)

The orchestrator opens a ``pipeline_runs`` row, processes every export (and optionally the
Confluence REST API), and closes the run with its status and counts.

Embedding and the FAISS rebuild NEVER happen here: they always run in the
``polder_agent_confluence.cli.rebuild_index`` subprocess, because embedding libraries are
not fork-safe on macOS.
"""

import logging
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from polder_agent_confluence.config import Settings
from polder_agent_confluence.storage.database import Database

if TYPE_CHECKING:  # type hints only, no runtime dependency
    from polder_agent_confluence.fetcher.snapshot import Snapshot
    from polder_agent_confluence.fetcher.zip_fetcher import MediaCounters

logger = logging.getLogger("confluence.pipeline.orchestrator")


@dataclass
class OrchestratorResult:
    """Result of one pipeline run."""

    run_id: int
    pages_ingested: int
    pages_updated: int
    pages_skipped: int
    spaces_touched: list[str]
    status: str  # "ok" | "partial" | "error"
    error_message: str | None = None
    # No source export found while the database already holds pages. Not an
    # error (the run itself succeeded), but an environment problem that the
    # pipeline command reports with exit code 2.
    sources_missing: bool = False
    media_summary: str = ""


class Orchestrator:
    """Coordinates Confluence ingestion: space exports and, optionally, the REST API."""

    def __init__(self, settings: Settings, db: Database, project_root: Path | None = None):
        self.settings = settings
        self.db = db
        # Used to resolve relative config paths (media.dir, pipeline.exports_dir)
        # independently of the working directory the pipeline happens to be
        # started from. load_config() already anchors them; this covers
        # settings built in code.
        self.project_root = Path(project_root) if project_root else None
        self._sources_missing = False
        self._failed_sources: list[str] = []

    def _resolve_path(self, value: str | Path) -> Path:
        """Resolve a config path against the project root when it is relative."""
        path = Path(value)
        if path.is_absolute() or self.project_root is None:
            return path
        return self.project_root / path

    def run(
        self,
        sync_api: bool = False,
        space_key: str | None = None,
        exports_dir: str | Path | None = None,
    ) -> OrchestratorResult:
        """Run the full ingestion pipeline.

        Args:
            sync_api: also sync through the Confluence REST API (requires api.enabled: true).
            space_key: optionally limit the API sync to one space. No effect on exports.
            exports_dir: override of the exports directory. Default: pipeline.exports_dir.

        Returns:
            OrchestratorResult with counts and status.
        """
        from polder_agent_confluence.fetcher.zip_fetcher import MediaCounters

        if exports_dir is None:
            exports_dir = self._resolve_path(self.settings.pipeline.exports_dir)

        source_label = "api" if sync_api else "zip"
        run_id = self.db.start_pipeline_run(source=source_label)
        logger.info(
            "Pipeline run %d started (sync_api=%s, space_key=%s)", run_id, sync_api, space_key
        )

        pages_ingested = 0
        pages_updated = 0
        pages_skipped = 0
        spaces_touched: set[str] = set()
        error_message = None
        status = "ok"
        # One counter object for the whole run, shared with the fetcher.
        media_counters = MediaCounters()
        self._sources_missing = False
        self._failed_sources = []

        try:
            # --- Step 0: which export snapshot does this run process? ---
            snapshot = self._resolve_snapshot(exports_dir)

            # --- Step 1: ZIP exports ---
            zip_totals = self._run_zip_fetcher(exports_dir, media_counters, snapshot)
            for sk, count in zip_totals.items():
                pages_ingested += count
                if count > 0:
                    spaces_touched.add(sk)
            logger.info(
                "ZIP ingestion done: %d pages across %d spaces",
                sum(zip_totals.values()),
                len(zip_totals),
            )

            # --- Step 1b: PDF spaces from the snapshot (no export permission) ---
            pdf_totals = self._run_pdf_space_fetcher(snapshot)
            for sk, count in pdf_totals.items():
                pages_ingested += count
                if count > 0:
                    spaces_touched.add(sk)
            if pdf_totals:
                logger.info(
                    "PDF space ingestion done: %d pages across %d spaces",
                    sum(pdf_totals.values()),
                    len(pdf_totals),
                )

            # --- Step 1c: loose document files (placed by hand) ---
            loose_totals = self._run_loose_file_fetcher(exports_dir)
            for sk, count in loose_totals.items():
                pages_ingested += count
                if count > 0:
                    spaces_touched.add(sk)
            if loose_totals:
                logger.info(
                    "Loose file ingestion done: %d pages across %d spaces",
                    sum(loose_totals.values()),
                    len(loose_totals),
                )

            # --- Step 2: optional API sync ---
            if sync_api:
                api_totals = self._run_api_fetcher(space_key)
                for sk, count in api_totals.items():
                    pages_ingested += count
                    if count > 0:
                        spaces_touched.add(sk)
                logger.info(
                    "API sync done: %d pages across %d spaces",
                    sum(api_totals.values()),
                    len(api_totals),
                )

            if self._failed_sources:
                status = "partial"
                error_message = f"Sources not ingested: {', '.join(self._failed_sources)}"

        except Exception as e:
            logger.error("Pipeline run %d failed: %s", run_id, e, exc_info=True)
            error_message = str(e)
            status = "error"

        # Always logged, even after an error: that is exactly when you want to
        # know how many images the run did process.
        media_summary = media_counters.summary()
        logger.info("Media summary run %d | %s", run_id, media_summary)

        self.db.finish_pipeline_run(
            run_id=run_id,
            pages_ingested=pages_ingested,
            pages_skipped=pages_skipped,
            pages_updated=pages_updated,
            error_message=error_message,
        )

        logger.info(
            "Pipeline run %d finished: status=%s, pages=%d, spaces=%s",
            run_id,
            status,
            pages_ingested,
            sorted(spaces_touched),
        )

        return OrchestratorResult(
            run_id=run_id,
            pages_ingested=pages_ingested,
            pages_updated=pages_updated,
            pages_skipped=pages_skipped,
            spaces_touched=sorted(spaces_touched),
            status=status,
            error_message=error_message,
            sources_missing=self._sources_missing,
            media_summary=media_summary,
        )

    def _resolve_snapshot(self, exports_dir: str | Path | None) -> "Snapshot | None":
        """Determine which export snapshot this run processes.

        None means the flat legacy layout (loose zips in the exports directory).
        A broken manifest IS fatal: it is then impossible to tell what the
        export holds, and continuing could prune spaces that are still there.
        """
        from polder_agent_confluence.fetcher.snapshot import find_snapshot

        if exports_dir is None:
            exports_dir = self._resolve_path(self.settings.pipeline.exports_dir)

        snapshot = find_snapshot(exports_dir)
        if snapshot is None:
            logger.info(
                "No manifest.json under %s: assuming the flat exports layout",
                exports_dir,
            )
            return None

        logger.info(
            "Export snapshot %s | %d processable space(s): %s",
            snapshot.label,
            len(snapshot.spaces),
            ", ".join(f"{s.key}({s.method})" for s in snapshot.spaces) or "none",
        )
        for entry, reason in snapshot.skipped:
            logger.warning(
                "Space %s skipped: %s%s",
                entry.key,
                reason,
                f" | export note: {'; '.join(entry.notes)}" if entry.notes else "",
            )
        return snapshot

    def _run_zip_fetcher(
        self,
        exports_dir: str | Path | None,
        media_counters: "MediaCounters | None" = None,
        snapshot: "Snapshot | None" = None,
    ) -> dict[str, int]:
        """Process every ZIP export in the exports directory."""
        from polder_agent_confluence.fetcher.zip_fetcher import ZipFetcher

        if exports_dir is None:
            exports_dir = self._resolve_path(self.settings.pipeline.exports_dir)

        fetcher = ZipFetcher(
            self.settings,
            self.db,
            exports_dir=exports_dir,
            media_dir=self._resolve_path(self.settings.media.dir),
            counters=media_counters,
            snapshot=snapshot,
        )
        try:
            return fetcher.fetch()
        except Exception as e:
            logger.error("ZipFetcher failed: %s", e, exc_info=True)
            self._failed_sources.append("ZIP exports")
            return {}
        finally:
            # Passed on even after an exception, so a run without exports is
            # never closed as a plain success.
            self._sources_missing = fetcher.sources_missing
            self._failed_sources.extend(fetcher.failed_sources)

    def _run_pdf_space_fetcher(self, snapshot: "Snapshot | None") -> dict[str, int]:
        """Process the spaces the exporter wrote out as loose PDFs."""
        from polder_agent_confluence.fetcher.pdf_space_fetcher import PdfSpaceFetcher

        if snapshot is None:
            return {}
        pdf_spaces = snapshot.pdf_spaces()
        if not pdf_spaces:
            return {}

        fetcher = PdfSpaceFetcher(self.settings, self.db, pdf_spaces)
        try:
            return fetcher.fetch()
        except Exception as e:
            logger.error("PdfSpaceFetcher failed: %s", e, exc_info=True)
            self._failed_sources.append("PDF spaces")
            return {}
        finally:
            self._failed_sources.extend(fetcher.failed_sources)

    def _run_loose_file_fetcher(self, exports_dir: str | Path | None) -> dict[str, int]:
        """Process loose document files (PDF/DOCX/...) directly in the exports directory.

        Only active with loose_files.enabled: true, for spaces that cannot be
        exported as ZIP/XML.
        """
        from polder_agent_confluence.fetcher.loose_file_fetcher import LooseFileFetcher

        if exports_dir is None:
            exports_dir = self._resolve_path(self.settings.pipeline.exports_dir)

        fetcher = LooseFileFetcher(self.settings, self.db, exports_dir=exports_dir)
        try:
            return fetcher.fetch()
        except Exception as e:
            logger.error("LooseFileFetcher failed: %s", e, exc_info=True)
            self._failed_sources.append("loose files")
            return {}

    def _run_api_fetcher(self, space_key: str | None) -> dict[str, int]:
        """Sync through the Confluence REST API. Only active with api.enabled: true."""
        from polder_agent_confluence.fetcher.api_fetcher import ApiFetcher

        try:
            fetcher = ApiFetcher(self.settings, self.db)
        except RuntimeError as e:
            logger.warning("ApiFetcher not active: %s", e)
            return {}

        try:
            if space_key:
                return fetcher.fetch_space(space_key)
            return fetcher.fetch()
        except Exception as e:
            logger.error("ApiFetcher failed: %s", e, exc_info=True)
            self._failed_sources.append("REST API")
            return {}
        finally:
            self._failed_sources.extend(fetcher.failed_sources)
            fetcher.close()
