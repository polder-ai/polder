"""Pipeline orchestrator: coordinates fetcher(s) → database for Jira ingestion.

Usage from the pipeline command (polder_agent_jira.cli.run_pipeline):

    orchestrator = Orchestrator(settings, db)
    result = orchestrator.run(sync_api=False, project_key=None)

The orchestrator opens a `pipeline_runs` row, processes all backup ZIPs
(a Jira REST API sync is planned but not implemented), then closes the run
with status and counts.

Embedding and the FAISS rebuild NEVER happen here: they always run in the
rebuild subprocess (`python -m polder_agent_jira.cli.rebuild_index`), because
the embedding libraries are not fork-safe on macOS.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

from polder_agent_jira.config import Settings
from polder_agent_jira.fetcher.base import BaseFetcher, MediaCounters
from polder_agent_jira.storage.database import Database

logger = logging.getLogger("jira.pipeline.orchestrator")


@dataclass
class OrchestratorResult:
    run_id: int
    issues_ingested: int
    issues_updated: int
    issues_skipped: int
    projects_touched: list[str]
    # "warning" = the run completed but found no source files while the
    # database already held issues; the pipeline command turns it into exit
    # code 2 so a supervisor flags it instead of reporting success.
    status: str  # "ok" | "warning" | "partial" | "error"
    error_message: str | None = None
    media: MediaCounters = field(default_factory=MediaCounters)


class Orchestrator:
    """Coordinates Jira ingestion from backup ZIPs (a REST API sync is planned)."""

    def __init__(self, settings: Settings, db: Database) -> None:
        self.settings = settings
        self.db = db

    def run(
        self,
        sync_api: bool = False,
        project_key: str | None = None,
        exports_dir: str | Path | None = None,
    ) -> OrchestratorResult:
        source_label = "api" if sync_api else "zip"
        run_id = self.db.start_pipeline_run(source=source_label)
        logger.info(
            "Pipeline run %d started (sync_api=%s, project=%s)", run_id, sync_api, project_key
        )

        issues_ingested = 0
        issues_updated = 0
        issues_skipped = 0
        projects_touched: set[str] = set()
        error_message = None
        status = "ok"
        media = MediaCounters()

        try:
            fetcher = self._zip_fetcher(exports_dir)
            zip_totals = fetcher.fetch()
            media = fetcher.media_counters
            for pk, count in zip_totals.items():
                issues_ingested += count
                if count > 0:
                    projects_touched.add(pk)
            logger.info(
                "ZIP ingestion done: %d issues across %d projects",
                sum(zip_totals.values()),
                len(zip_totals),
            )

            if fetcher.silent_noop:
                # The fetcher already logged the WARNING with the searched path
                # and the issue count; escalate it into the run status so the
                # caller can exit non-zero.
                status = "warning"

            if fetcher.failed_sources:
                status = "partial"
                error_message = f"Exports not ingested: {', '.join(fetcher.failed_sources)}"

            if sync_api:
                logger.warning("REST API sync is not implemented yet — skipping")

        except Exception as e:
            logger.error("Pipeline run %d failed: %s", run_id, e, exc_info=True)
            error_message = str(e)
            status = "error"

        # One media summary line per run: without it there is no way to see
        # whether a harvest filter is set too strictly.
        logger.info("%s", media.format_summary())

        self.db.finish_pipeline_run(
            run_id=run_id,
            issues_ingested=issues_ingested,
            issues_skipped=issues_skipped,
            issues_updated=issues_updated,
            error_message=error_message,
        )

        logger.info(
            "Pipeline run %d closed: status=%s, issues=%d, projects=%s",
            run_id,
            status,
            issues_ingested,
            sorted(projects_touched),
        )

        return OrchestratorResult(
            run_id=run_id,
            issues_ingested=issues_ingested,
            issues_updated=issues_updated,
            issues_skipped=issues_skipped,
            projects_touched=sorted(projects_touched),
            status=status,
            error_message=error_message,
            media=media,
        )

    def _zip_fetcher(self, exports_dir: str | Path | None) -> BaseFetcher:
        from polder_agent_jira.fetcher.zip_fetcher import ZipFetcher

        if exports_dir is None:
            exports_dir = Path(self.settings.pipeline.exports_dir)
        return ZipFetcher(self.settings, self.db, exports_dir=exports_dir)
