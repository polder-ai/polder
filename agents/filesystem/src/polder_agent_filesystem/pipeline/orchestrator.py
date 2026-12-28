"""Pipeline orchestrator: scan -> partition -> parse -> classify -> store.

Partition discipline: every scanned file lands in exactly one bucket (new /
changed / resume / skipped / restored) and database rows that were not seen in
the scan become missing, also those under a root key that is no longer
configured (a removed root, or a key renamed by hand). A missing row whose file
is back unchanged is restored: active again, its domain touched; it is parsed
again when a purge removed its text or its last parse failed. Version columns
are only advanced AFTER the corresponding step succeeded, so a mid-run crash
auto-resumes on the next run.

Every file is parsed in a child process (``processor/isolation.py``) that is ended when it runs
longer than ``parsers.file_timeout_s`` or above ``parsers.file_memory_limit_mb``. A file whose
parse failed (an error, no text, or a stopped parse) is stored with its parser version, size,
mtime and hash, like an unsupported one, so it is not parsed again until the file or its parser
changes, or a run is started with ``retry_failed`` (``--retry-failed``).

A file the classifier could not classify (server unreachable or busy, or an error) is not stored
as classified: it keeps its domain (a new file gets the fallback domain) with a NULL classification
version, so the next run classifies it again from its stored text (``resume_classify``). After
the first connection error, or a server that stays busy (HTTP 429 or 503), the rest of the run
uses only what needs no server (the keyword pre-pass and the cache); the run reports the count in
``files_unclassified``. A file the server
answered with an error for ``classifier.max_failed_classifications`` runs in a row is stored in the
fallback domain as final, until its content changes. A pending file is never archived as a
generation, so a rollback still finds the last classified one.

A run can be stopped through its ``stop`` event (the agent server sets it when its stop signal
arrives, ``pipeline/scheduler.py``): the scan and the partition stop between two directories or
files (before any file is marked missing for the root under way), the parse processes end their
conversions and end, and the classify phase takes no further result. What finished before the
stop is stored as usual; a file parsed in this run whose classification was not stored yet is
left for the next run to classify (``mark_classification_pending``), as after an unreachable
classifier, and the run is recorded as ``interrupted``. Both are written before the run waits
for the classifier calls already under way, so a server that is killed while it waits has recorded
them already. Those calls cannot be interrupted: after ``CALL_GRACE_S`` the run leaves them, also
after Ctrl+C or a failure, and their answers are not used. The calls not started yet are dropped.
A parse process ended by a ``SIGTERM`` to the server's process group does not count its file as
failed when the stop event is set at the same time (``processor/isolation.py``).

Embedding never runs here: the index rebuild (``cli/rebuild_index.py``) is
spawned as a subprocess by the caller (the pipeline command, the scheduler, or
the /v1/admin/rebuild-index endpoint).
"""

import logging
import os
import re
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import Future, wait
from dataclasses import dataclass, field
from datetime import UTC, datetime
from functools import partial
from pathlib import Path

from polder_agent_filesystem.classifier.domain_classifier import DomainClassifier
from polder_agent_filesystem.config import LEGACY_OFFICE_EXTENSIONS, Settings
from polder_agent_filesystem.fetcher.filesystem_fetcher import ScanStopped, scan_all_roots
from polder_agent_filesystem.pipeline.parse_worker import (
    UNSUPPORTED_TAG,
    ParseOutcome,
    parse_worker,
)
from polder_agent_filesystem.pipeline.progress import ProgressWriter, failure_detail
from polder_agent_filesystem.pipeline.versioning import (
    CLASSIFICATION_VERSION,
    is_from_newer_version,
    needs_reclassify,
    needs_reparse,
    parser_version_for,
)
from polder_agent_filesystem.processor.isolation import (
    ParseLimits,
    ParseProcesses,
    ParseStopped,
    Stopped,
)
from polder_agent_filesystem.processor.ocr import ocr_available, ocr_languages
from polder_agent_filesystem.processor.parser_registry import (
    EMPTY_MESSAGE,
    SCANNED_MESSAGE,
    legacy_route,
)
from polder_agent_filesystem.processor.redaction import redact_text
from polder_agent_filesystem.storage.database import (
    INTERRUPTED_REASON,
    Database,
    compute_file_hash,
)
from polder_agent_filesystem.storage.models import (
    ClassificationResult,
    MediaCounters,
    PipelineRunResult,
    ScannedFile,
)

logger = logging.getLogger("filesystem.pipeline")

#: Error tag of a file whose parse process was stopped (time or memory limit, or a crash).
_STOPPED_TAG = "stopped"

#: Formats that OCR can read when a file gives no text (.doc and .xls only through LibreOffice).
_OCR_EXTENSIONS = ("pdf", "docx", "xlsx")

#: The line above text that OCR read from a page or a picture of a file without text of its own.
_OCR_BLOCK = re.compile(r"^\[(?:page|image) \d+ \(OCR\)\]$", re.MULTILINE)

#: Status of a run that was stopped before it finished (also what a killed run is marked).
INTERRUPTED = "interrupted"

#: Seconds at most between two looks at the ``stop`` event while a classifier call is awaited.
_STOP_POLL_S = 0.1

#: Seconds a run that ends early waits for the classifier calls under way; it then leaves them. Less
#: than the server's shutdown waits for the run (``scheduler.STOP_WAIT_S``).
CALL_GRACE_S = 3.0


class RunStopped(Exception):
    """The run's ``stop`` event was set; raised between two files."""


def _raise_if_stopped(stop: threading.Event | None) -> None:
    if stop is not None and stop.is_set():
        raise RunStopped


class _Calls[Item, Answer]:
    """One call per item, a few at a time, in threads that do not keep the process alive.

    The interpreter waits at exit for the threads of a ``ThreadPoolExecutor``, whatever its
    ``shutdown`` was told, so a slow classifier would hold up Ctrl+C there.
    """

    def __init__(self, call: Callable[[Item], Answer], items: Iterable[Item], workers: int) -> None:
        self._call = call
        tasks: list[tuple[Future[Answer], Item]] = [(Future(), item) for item in items]
        self.futures = [future for future, _ in tasks]
        self._tasks = deque(tasks)
        self._threads = [
            threading.Thread(target=self._work, name=f"classify-{n}", daemon=True)
            for n in range(min(workers, len(tasks)))
        ]
        for thread in self._threads:
            thread.start()

    def _work(self) -> None:
        while True:
            try:
                future, item = self._tasks.popleft()
            except IndexError:
                return
            if not future.set_running_or_notify_cancel():
                continue
            try:
                future.set_result(self._call(item))
            except BaseException as e:  # raised again where the result is asked for
                future.set_exception(e)

    def end(self, grace_s: float) -> int:
        """Drop the calls not started yet, and wait ``grace_s`` for the others.

        Returns how many calls are still under way; nobody waits for those any more.
        """
        for future in self.futures:
            future.cancel()
        deadline = time.monotonic() + grace_s
        for thread in self._threads:
            thread.join(max(0.0, deadline - time.monotonic()))
        return sum(thread.is_alive() for thread in self._threads)


@dataclass
class _WorkItem:
    """One file that needs (re)processing this run."""

    scanned: ScannedFile
    file_id: int | None = None  # None until inserted
    reason: str = "new"  # new | changed | resume_parse | resume_classify
    content_hash: str = ""
    needs_parse: bool = True
    needs_classify: bool = True
    full_text: str | None = None
    parsed: bool = False  # new text stored by this run
    classify_stored: bool = False  # this run stored a classification outcome (or pending)


@dataclass
class PartitionResult:
    work: list[_WorkItem] = field(default_factory=list)
    skipped: int = 0
    restored: int = 0
    scanned: int = 0


class PipelineOrchestrator:
    """Coordinates one full pipeline run."""

    def __init__(self, settings: Settings, db: Database, classifier=None):
        self.settings = settings
        self.db = db
        self._classifier = classifier

    def _get_classifier(self) -> DomainClassifier:
        if self._classifier is None:
            self._classifier = DomainClassifier(self.settings, self.db)
        return self._classifier

    # --- Partition ------------------------------------------------------------

    def partition(
        self,
        dry_run: bool = False,
        retry_failed: bool = False,
        stop: threading.Event | None = None,
    ) -> tuple[PartitionResult, PipelineRunResult]:
        """Scan all roots and decide per file: new/changed/resume/skip.

        With dry_run=True this is READ-ONLY: no row is inserted, updated or
        marked missing. Counts are still exact. With retry_failed=True an
        unchanged file whose last parse failed is parsed again. Raises
        :class:`RunStopped` once ``stop`` is set, before the root under way is
        marked missing.
        """
        result = PipelineRunResult()
        allowed = set(self.settings.parsers.enabled_extensions())
        include_globs = {
            ext: cfg.include_globs
            for ext, cfg in self.settings.parsers.extensions.items()
            if cfg.enabled and cfg.include_globs
        }
        try:
            scans = scan_all_roots(
                self.settings.sources,
                allowed,
                self.settings.parsers.min_file_size_bytes,
                include_globs=include_globs,
                # Private project uploads and incognito session files never enter the shared
                # index, whatever the roots say.
                skip_dirs=[self.settings.projects.dir, self.settings.projects.ephemeral_dir],
                stop=stop,
            )
        except ScanStopped:
            raise RunStopped from None

        db_index = self.db.get_files_index()
        self._reread_after_route_switch(db_index, dry_run)
        reads_scans = self._reread_after_ocr_switch(db_index, dry_run)
        kept = 0  # files with an outdated parser version whose text only OCR can read
        part = PartitionResult()
        # Every key in the configuration, scanned or not: a disabled root keeps its rows. As text,
        # the way SQLite stores it (YAML reads `key: 2024` as a number).
        configured = {str(root.key) for root in self.settings.sources.roots}
        all_seen: set[str] = set()

        for root_key, files in scans.items():
            seen: set[str] = set()
            restore: list[tuple[int, str, str]] = []  # (id, root_key, relpath) as scanned now
            rehome: list[tuple[int, str, str]] = []
            orphan_home: list[tuple[int, str, str]] = []
            for sf in files:
                # Hashing a changed file on a share takes time; a partial `seen` never reaches
                # mark_missing below.
                _raise_if_stopped(stop)
                part.scanned += 1
                seen.add(sf.abspath)
                row = db_index.get(sf.abspath)
                if row is not None and row["root_key"] not in configured:
                    # Present, but under the key of a root that left the configuration (key
                    # renamed, or a removed root inside this one): move it to this root, or its
                    # later deletion would go unnoticed.
                    orphan_home.append((row["id"], sf.root_key, sf.relpath))

                # Present and healthy, but deliberately not parsed (too big).
                # It gets its own row and status so it stays queryable and the
                # cap can be revisited later; it is in `seen`, so it is never
                # confused with a deleted file.
                if sf.skip_reason:
                    result.files_oversized += 1
                    if not dry_run:
                        if row is None:
                            self.db.insert_file(sf, "", status="oversized")
                        elif row["status"] != "oversized":
                            self.db.mark_oversized(row["id"], sf.skip_reason, sf)
                            # It had text in a shard; that shard is stale now.
                            if row.get("domain") and row["domain"] not in result.domains_touched:
                                result.domains_touched.append(row["domain"])
                    continue

                if row is None:
                    # Hash is computed lazily at insert time, which keeps the
                    # partition (and --dry-run) cheap on network shares.
                    part.work.append(_WorkItem(scanned=sf, reason="new"))
                    continue

                # Backfill creation date for rows from pre-migration runs
                if row.get("file_created") is None and sf.created and not dry_run:
                    self.db.set_file_created(row["id"], sf.created)

                # Fast path: size+mtime unchanged -> content unchanged
                content_changed = False
                if sf.size_bytes != row["size_bytes"] or sf.mtime != row["mtime"]:
                    new_hash = compute_file_hash(sf.abspath)
                    if new_hash != row["content_hash"]:
                        content_changed = True
                    elif not dry_run:
                        self.db.touch_file(row["id"], sf.mtime)

                if content_changed:
                    part.work.append(
                        _WorkItem(
                            scanned=sf,
                            file_id=row["id"],
                            reason="changed",
                            content_hash=new_hash,
                        )
                    )
                    continue

                # Missing in an earlier run, back unchanged (folder switched back, file
                # moved out and back): its shard needs it again.
                returning = row["status"] == "missing"
                if returning:
                    if row.get("domain") and row["domain"] not in result.domains_touched:
                        result.domains_touched.append(row["domain"])
                    home = (row["id"], sf.root_key, sf.relpath)
                    if row.get("text_hash") is None or row.get("error_message"):
                        # Text purged while it was away, or its last outcome was an error
                        # (mark_missing overwrote it): parse again, which sets the status.
                        rehome.append(home)
                        part.work.append(
                            _WorkItem(
                                scanned=sf,
                                file_id=row["id"],
                                reason="resume_parse",
                                content_hash=row["content_hash"] or "",
                            )
                        )
                        continue
                    restore.append(home)

                if is_from_newer_version(
                    row["parser_version"], sf.extension, row["classification_version"]
                ):
                    logger.warning(
                        "Skipping %s: stored versions newer than code "
                        "(downgrade/rolled-back deploy?)",
                        sf.abspath,
                    )
                    if returning:
                        part.restored += 1
                    else:
                        part.skipped += 1
                    continue

                retry = retry_failed and row["status"] == "error"
                reparse = needs_reparse(row["parser_version"], sf.extension)
                if reparse and not reads_scans and self._keep_ocr_text(row, dry_run):
                    reparse = False
                    kept += 1
                if retry or reparse:
                    part.work.append(
                        _WorkItem(
                            scanned=sf,
                            file_id=row["id"],
                            reason="resume_parse",
                            content_hash=row["content_hash"] or "",
                        )
                    )
                elif row["status"] in ("unsupported", "error"):
                    # Same file, same parser: parsing it again would end the same
                    # way (and a parse that hung or ran out of memory would cost its
                    # full limit again). It has no text, so it must not reach
                    # needs_reclassify (a resume_classify would degrade to a full parse).
                    part.skipped += 1
                elif needs_reclassify(row["classification_version"]):
                    part.work.append(
                        _WorkItem(
                            scanned=sf,
                            file_id=row["id"],
                            reason="resume_classify",
                            content_hash=row["content_hash"] or "",
                            needs_parse=False,
                        )
                    )
                elif returning:
                    part.restored += 1
                else:
                    part.skipped += 1

            all_seen |= seen
            if not dry_run:
                if orphan_home:
                    self.db.rehome_files(orphan_home)
                if restore:
                    self.db.reactivate_files(restore)
                if rehome:
                    self.db.reactivate_files(rehome, activate=False)
            missing_count = sum(
                1
                for p, r in db_index.items()
                if r["root_key"] == root_key
                and p not in seen
                and r["status"] in ("active", "error", "oversized", "unsupported")
            )
            result.files_missing += missing_count
            if not dry_run:
                # mark_missing WRITES. It used to run here unconditionally, so
                # --dry-run silently mutated the database it claimed only to
                # inspect, and a second dry-run reported different counts than
                # the first.
                for d in self.db.mark_missing(root_key, seen):
                    if d not in result.domains_touched:
                        result.domains_touched.append(d)
            else:
                for p, r in db_index.items():
                    if (
                        r["root_key"] == root_key
                        and p not in seen
                        and r["status"] in ("active", "error", "oversized", "unsupported")
                        and r.get("domain")
                        and r["domain"] not in result.domains_touched
                    ):
                        result.domains_touched.append(r["domain"])

        self._sweep_orphaned_roots(db_index, configured, all_seen, result, dry_run)
        if kept:
            logger.info(
                "OCR is not available: %d scanned file(s) keep the text that OCR read before", kept
            )

        result.files_scanned = part.scanned
        result.files_skipped = part.skipped
        result.files_restored = part.restored
        result.files_new = sum(1 for w in part.work if w.reason == "new")
        result.files_changed = sum(1 for w in part.work if w.reason == "changed")
        result.files_resumed = sum(
            1 for w in part.work if w.reason in ("resume_parse", "resume_classify")
        )
        return part, result

    def _reread_after_route_switch(self, db_index: dict[str, dict], dry_run: bool) -> None:
        """Parse ``.doc``/``.xls`` files again when they are read another way than last time.

        The administrator's LibreOffice switch changes what a legacy file's text looks like
        (images, Word 6.0/95), but no parser version moves. The route each extension was read
        with is remembered (``agent_state``); when it differs now, the stored parser version of
        that extension is forgotten, so the normal ``needs_reparse`` path reads the files again,
        also those that were unsupported or failed (issue #356). A database that remembers
        nothing counts as read with the built-in readers, the default. A dry run changes the
        partition's view only, not the database.
        """
        for ext in LEGACY_OFFICE_EXTENSIONS:
            if ext not in self.settings.parsers.extensions:
                continue
            route = legacy_route(self.settings.parsers, ext)
            key = f"legacy_route.{ext}"
            if (self.db.get_state(key) or "builtin") != route:
                logger.info(
                    "%s files are read with %s now: reading them again",
                    ext,
                    "LibreOffice" if route == "libreoffice" else "the built-in reader",
                )
                for row in db_index.values():
                    if row["extension"] == ext:
                        row["parser_version"] = None
                if not dry_run:
                    self.db.forget_parser_versions(ext)
            if not dry_run:
                self.db.set_state(key, route)

    def _reread_after_ocr_switch(self, db_index: dict[str, dict], dry_run: bool) -> bool:
        """Parse the files that OCR can add text to again, once OCR has become available (#472).

        Whether the last run had OCR is remembered (``agent_state``, key ``ocr``); a database
        that remembers nothing counts as read without it. From off to on, the parser version is
        forgotten of the files that failed as a scan or without text, of the files whose scanned
        pages or pictures were left out (``ocr_missing``), of the files with an image that has no
        text, and of the files with an image that were parsed while OCR was off (key
        ``ocr_off_since``). From on to off nothing is read again, so text that OCR read stays (see
        also :meth:`_keep_ocr_text`).

        The languages OCR read with are remembered too (key ``ocr_languages``). When they differ
        now, the files with text from OCR are read again as well: a Dutch letter read as English
        is full of mistakes. A database without that key remembers them only: every release that
        did not write it also had older parser versions. A dry run changes the partition's view
        only, not the database. Returns whether OCR is available.
        """
        parsers = self.settings.parsers
        available = ocr_available(parsers.ocr)
        languages = ocr_languages(parsers.ocr) if available else None
        before = self.db.get_state("ocr_languages") if languages else None
        changed = before is not None and languages != before
        was_on = self.db.get_state("ocr") == "on"
        if available and (changed or not was_on):
            converted = [e for e in LEGACY_OFFICE_EXTENSIONS if e in parsers.extensions]
            converted = [e for e in converted if legacy_route(parsers, e) == "libreoffice"]
            ids = self.db.files_to_read_with_ocr(
                (*_OCR_EXTENSIONS, *converted),
                (SCANNED_MESSAGE, EMPTY_MESSAGE),
                None if was_on else self.db.get_state("ocr_off_since"),
            )
            if changed:
                ids |= self.db.files_read_with_ocr()
                logger.info(
                    "OCR reads %s now, and read %s before: reading %d file(s) again",
                    languages,
                    before,
                    len(ids),
                )
            elif ids:
                logger.info("OCR is available now: reading %d file(s) with it", len(ids))
            for row in db_index.values():
                if row["id"] in ids:
                    row["parser_version"] = None
            if not dry_run:
                self.db.forget_parser_versions_of(ids)
        if not dry_run:
            if not available and (was_on or self.db.get_state("ocr_off_since") is None):
                self.db.set_state("ocr_off_since", datetime.now(UTC).isoformat())
            self.db.set_state("ocr", "on" if available else "off")
            if languages:
                self.db.set_state("ocr_languages", languages)
        return available

    def _keep_ocr_text(self, row: dict, dry_run: bool) -> bool:
        """Whether an unchanged file keeps its text, because only OCR can read it and OCR is off.

        A new parser version would find a scan, and the text would be gone. The stored parser
        version stays, so the file is parsed again on the first run with OCR. Redaction does not
        wait for that: a new version may be there because it finds more secrets.
        """
        if row["status"] not in ("active", "missing"):
            return False
        text = self.db.get_full_text(row["id"]) or ""
        if not _OCR_BLOCK.search(text):
            return False
        if dry_run or row["status"] != "active":
            return True
        try:
            redacted, _hits = redact_text(text, self.settings.parsers.redaction)
        except Exception as e:  # a bad pattern in config.yaml; a parse would fail on it too
            logger.warning("Redaction failed (file id %d): %s", row["id"], type(e).__name__)
            return True
        if redacted != text:
            self.db.update_after_parse(
                row["id"],
                redacted,
                row["parser_version"],
                row["size_bytes"],
                row["mtime"],
                row["content_hash"],
            )
            row["classification_version"] = None  # as stored: this run classifies the new text
        return True

    def _sweep_orphaned_roots(
        self,
        db_index: dict[str, dict],
        configured: set[str],
        all_seen: set[str],
        result: PipelineRunResult,
        dry_run: bool,
    ) -> None:
        """Mark missing the rows under root keys that are no longer configured.

        A root removed from the configuration, or a key renamed by hand, leaves rows under a key
        that no scan looks at, so they used to stay searchable forever. Files still present under
        a configured root were seen (and re-homed) in this scan and are left alone. A configured
        root that cannot be reached never gets here: its scan raises and the run fails first.
        """
        if not configured:
            # An empty root list is far more likely a broken configuration than a request to
            # drop every document; leave the rows alone.
            logger.warning("No source roots configured; existing documents are left as they are")
            return
        orphaned = [
            r
            for p, r in db_index.items()
            if r["root_key"] not in configured
            and p not in all_seen
            and r["status"] in ("active", "error", "oversized", "unsupported")
        ]
        if not orphaned:
            return
        logger.info(
            "%d documents under roots no longer configured become missing: %s",
            len(orphaned),
            ", ".join(sorted({r["root_key"] for r in orphaned})),
        )
        result.files_missing += len(orphaned)
        if dry_run:
            touched = sorted({r["domain"] for r in orphaned if r.get("domain")})
        else:
            touched = self.db.mark_missing_outside_roots(configured, all_seen)
        for d in touched:
            if d not in result.domains_touched:
                result.domains_touched.append(d)

    def _mark_failed(self, item: _WorkItem, message: str, result: PipelineRunResult) -> None:
        """Store a failed parse so the unchanged file is not parsed again; count it.

        A file that had text (it changed, or its parser version moved on) keeps that text as an
        archived generation first, as a successful parse would: ``--rollback`` can then bring it
        back, also when the file itself did not change and only the new parser fails on it.
        """
        assert item.file_id is not None
        sf = item.scanned
        if item.reason in ("changed", "resume_parse"):
            self.db.archive_generation(
                item.file_id, keep=self.settings.storage.keep_previous_generations
            )
        stale = self.db.mark_error(
            item.file_id,
            message,
            parser_version_for(sf.extension),
            sf.size_bytes,
            sf.mtime,
            item.content_hash,
        )
        if stale and stale not in result.domains_touched:
            result.domains_touched.append(stale)
        result.files_failed += 1

    # --- Run ---------------------------------------------------------------------

    def run(
        self,
        dry_run: bool = False,
        rebuild_follows: bool = False,
        retry_failed: bool = False,
        stop: threading.Event | None = None,
    ) -> PipelineRunResult:
        """Run the pipeline once.

        ``stop``: once set (from any thread), the run stops between two files, ends its parse
        processes and returns with status ``interrupted`` (see the module docstring).

        ``retry_failed``: parse the unchanged files whose last parse failed again (after a
        raised limit, or once OCR is set up); otherwise they wait until they change.

        ``rebuild_follows``: the caller starts the index rebuild for this run afterwards
        (``cli/rebuild_index.py --run-id``), so a successful run stays "running" in its
        row until the rebuild has made the documents searchable.

        A scan failure ends the run as failed and is returned; any later exception also ends
        the run as failed, with a short reason, and is then raised again.
        """
        # A dry-run writes NOTHING, run administration included: the
        # database may well be opened read-only, and a report that mutates the
        # thing it reports on is not a report. Cost: a dry-run does not prove
        # that the database is writable.
        run_id = None if dry_run else self.db.start_run(os.getpid())
        try:
            part, result = self.partition(dry_run=dry_run, retry_failed=retry_failed, stop=stop)
        except RunStopped:
            stopped = PipelineRunResult(
                status=INTERRUPTED, run_id=run_id, error_message=INTERRUPTED_REASON
            )
            if run_id is not None:
                self.db.finish_run(run_id, stopped)
            logger.info("Pipeline run stopped during the scan, before any file was parsed")
            return stopped
        except Exception as e:
            logger.error("Scan failed: %s", e, exc_info=True)
            failed = PipelineRunResult(
                status="failed", run_id=run_id, error_message=failure_detail(e)
            )
            if run_id is not None:
                self.db.finish_run(run_id, failed)
            return failed

        logger.info(result.partition_line())

        if dry_run:
            result.status = "dry-run"
            return result

        assert run_id is not None  # only a dry-run has no run row, and it returned above
        result.run_id = run_id
        progress = ProgressWriter(self.db, run_id, self.settings.pipeline.progress_interval_s)
        try:
            return self._process(part, result, progress, rebuild_follows, stop)
        except (RunStopped, ParseStopped):
            return self._stopped(part, result)
        except Exception as e:
            phase = progress.phase or "parse"
            logger.error("Pipeline run failed during %s: %s", phase, e, exc_info=True)
            result.status = "failed"
            result.error_message = f"Indexing failed during the {phase} step: {failure_detail(e)}"
            try:
                self.db.finish_run(run_id, result)
            except Exception:  # never hide the original failure behind this one
                logger.error("Could not record the failed run %d", run_id, exc_info=True)
            raise

    def _stopped(self, part: PartitionResult, result: PipelineRunResult) -> PipelineRunResult:
        """Close a stopped run as interrupted; leave its parsed, unclassified files pending.

        A changed file keeps its old classification version when its new text is stored, so
        without this the next run would not classify the new text. Idempotent: the classify
        phase calls it before it waits for the classifier calls under way, and :meth:`run`
        again once the stop has unwound.
        """
        assert result.run_id is not None
        if result.status == INTERRUPTED:
            return result
        fallback = self.settings.domains.fallback_domain
        left = 0
        for item in part.work:
            if item.parsed and not item.classify_stored and item.file_id is not None:
                self.db.mark_classification_pending(item.file_id, fallback)
                item.classify_stored = True
                left += 1
        result.status = INTERRUPTED
        result.error_message = INTERRUPTED_REASON
        self.db.finish_run(result.run_id, result)
        logger.info(
            "Pipeline run stopped before it finished: %s; %d parsed file(s) left for the next "
            "run to classify",
            result.partition_line(),
            left,
        )
        return result

    def _process(
        self,
        part: PartitionResult,
        result: PipelineRunResult,
        progress: ProgressWriter,
        rebuild_follows: bool,
        stop: threading.Event | None = None,
    ) -> PipelineRunResult:
        """Parse and classify the partitioned work, then close the run row."""
        assert result.run_id is not None
        _raise_if_stopped(stop)
        keep = self.settings.storage.keep_previous_generations
        # Parse phase: every file is hashed and parsed in a child process
        # (processes, not threads: PyMuPDF is not thread-safe, and only a process
        # can be ended when a parser hangs or allocates without bound), several at
        # a time with max_concurrent_parse. Children never touch the database;
        # all writes happen on the main thread, in submission order, so the
        # resume discipline is identical to the old sequential loop.
        for item in part.work:
            if item.needs_parse or item.file_id is None:
                continue
            item.full_text = self.db.get_full_text(item.file_id)
            if not item.full_text:
                # Text missing despite resume_classify: degrade to a full parse.
                item.needs_parse = True

        to_parse = [w for w in part.work if w.needs_parse]
        total_parse = len(to_parse)
        max_workers = max(1, self.settings.parsers.max_concurrent_parse)
        logger.info(
            "Parse phase: %d files to hash/parse (concurrency %d)", total_parse, max_workers
        )
        worker = partial(
            parse_worker,
            parsers=self.settings.parsers,
            media_cfg=self.settings.media,
            max_file_size_mb=self.settings.sources.max_file_size_mb,
        )
        tasks = [(w.scanned.abspath, w.scanned.extension, w.content_hash) for w in to_parse]
        progress.update("parse", 0, total_parse, result.files_failed)

        def _consume(results: Iterable[ParseOutcome | Stopped]) -> None:
            for i, (item, res) in enumerate(zip(to_parse, results, strict=True), start=1):
                if isinstance(res, Stopped):
                    # No hash came back: a new file keeps an empty one, which any later
                    # change of size or mtime replaces (and so counts as changed).
                    res = (item.content_hash, None, _STOPPED_TAG, res.message, [], MediaCounters())
                content_hash, text, tag, msg, media, media_stats = res
                # Merge before any `continue`: a file that failed to yield text
                # may still have harvested (or dropped) images.
                result.media.merge(media_stats)
                # Reported before the file's own outcome is stored: `i` files have come
                # back from the workers. The last one is always written (ProgressWriter).
                progress.update("parse", i, total_parse, result.files_failed)
                if i % 50 == 0 or i == total_parse:
                    logger.info("Parse: %d/%d (failed: %d)", i, total_parse, result.files_failed)
                sf = item.scanned
                if tag == "hash_error":
                    logger.warning("Cannot hash %s: %s", sf.relpath, msg)
                    result.files_failed += 1
                    continue
                assert content_hash is not None  # only a hash_error has none
                item.content_hash = content_hash
                if item.file_id is None:
                    item.file_id = self.db.insert_file(sf, content_hash)
                if tag == "oversized":
                    # Not a failure: the file is fine, we chose not to read it.
                    # Its own status keeps it queryable instead of hiding among
                    # genuine parse errors.
                    logger.info("Parse skipped [%s]: %s", sf.relpath, msg)
                    self.db.mark_oversized(item.file_id, msg)
                    result.files_oversized += 1
                    continue
                if tag == "empty":
                    # Expected outcome for scans/blank documents, not a real
                    # failure, so keep it out of WARNING-level noise.
                    logger.info("Parse skipped [%s]: %s", sf.relpath, msg)
                    self._mark_failed(item, msg, result)
                    continue
                if tag == _STOPPED_TAG:
                    # The reason names no file; the id finds the row, the path stays at DEBUG.
                    logger.warning("Parse stopped (file id %d): %s", item.file_id, msg)
                    logger.debug("Parse stopped [%s]", sf.relpath)
                    self._mark_failed(item, msg, result)
                    continue
                if tag is not None and tag.partition(":")[0] == UNSUPPORTED_TAG:
                    # Intact but unreadable (password-protected, Word 95, RTF as
                    # .doc, ...). Stored WITH the parser version, so it is not
                    # retried until the file or the parser changes, and counted
                    # into the one summary line instead of a warning per file.
                    reason = tag.partition(":")[2]
                    logger.debug("Parse unsupported [%s]: %s", sf.relpath, msg)
                    # No archive_generation: the old text is dropped, not kept for a
                    # rollback. mark_unsupported also deletes the earlier generations
                    # and the file's image refs, in the same transaction.
                    stale = self.db.mark_unsupported(
                        item.file_id,
                        msg,
                        parser_version_for(sf.extension),
                        sf.size_bytes,
                        sf.mtime,
                        item.content_hash,
                    )
                    if stale and stale not in result.domains_touched:
                        result.domains_touched.append(stale)
                    result.files_unsupported += 1
                    result.unsupported_reasons[reason] = (
                        result.unsupported_reasons.get(reason, 0) + 1
                    )
                    continue
                if tag == "parse_error":
                    logger.warning("Parse failed [%s]: %s", sf.relpath, msg)
                    self._mark_failed(item, msg, result)
                    continue
                assert text is not None  # every outcome without text has a tag
                if item.reason in ("changed", "resume_parse"):
                    self.db.archive_generation(item.file_id, keep=keep)
                self.db.update_after_parse(
                    item.file_id,
                    text,
                    parser_version_for(sf.extension),
                    sf.size_bytes,
                    sf.mtime,
                    item.content_hash,
                    ocr_missing=media_stats.ocr_missing > 0,
                )
                # Refs are rewritten on every successful parse (also with an
                # empty list), so a document that lost its screenshots stops
                # claiming them the moment its text no longer marks them.
                self.db.upsert_media_for_file(sf.abspath, media)
                item.full_text = text
                item.parsed = True

        limits = ParseLimits(
            timeout_s=self.settings.parsers.file_timeout_s,
            memory_mb=self.settings.parsers.file_memory_limit_mb,
            log_level=self.settings.logging.level,
        )
        # Children ship their log records back with their results; they are replayed
        # through this process's loggers (file + console). No child starts without work.
        with ParseProcesses(
            worker,
            limits,
            workers=min(max_workers, max(1, total_parse)),
            result_types=(MediaCounters,),
            stop=stop,
        ) as parse_pool:
            _consume(parse_pool.map(tasks))

        summary = result.unsupported_summary_line()
        if summary:
            logger.info(summary)

        # Classify phase (parallel: LLM-bound, Ollama handles concurrency)
        to_classify = [w for w in part.work if w.full_text]
        progress.update("classify", 0, len(to_classify), result.files_failed)
        if to_classify:
            classifier = self._get_classifier()
            # Ends a wait for a busy server. An event of its own, set before the calls are waited
            # for (finally below): Ctrl-C and a failure set no ``stop``, and the wait takes minutes.
            ending = threading.Event()
            classifier.stop = ending
            max_workers = max(1, self.settings.classifier.max_concurrent_classify)
            total_cls = len(to_classify)
            logger.info("Classify phase: %d files (concurrency %d)", total_cls, max_workers)
            method_counts: dict[str, int] = {}
            fallback_domain = self.settings.domains.fallback_domain
            max_failures = max(1, self.settings.classifier.max_failed_classifications)
            given_up = 0
            # Set by the first file whose classifier call could not reach the server, or found it
            # busy to the last attempt. From then on the rest of the run asks no server (each call
            # would wait through the retries first) and those files wait for the next run.
            server_down = threading.Event()

            def _classify(item: _WorkItem) -> tuple[_WorkItem, ClassificationResult | None]:
                sf = item.scanned
                # Set by the parse phase or the resume path for every item here.
                assert item.file_id is not None
                assert item.full_text is not None
                if ending.is_set() or (stop is not None and stop.is_set()):
                    return item, None  # never stored: the loop below stops first
                args = (item.file_id, sf.relpath, Path(sf.abspath).name, item.full_text)
                if server_down.is_set():
                    return item, classifier.classify_without_backend(*args)
                cls = classifier.classify_file(*args)
                if cls.method == "fallback" and (cls.unreachable or cls.busy):
                    server_down.set()
                return item, cls

            def _stop_now() -> None:
                # Recorded before the run waits for the calls under way (finally below).
                if stop is not None and stop.is_set():
                    self._stopped(part, result)
                    raise RunStopped

            def _outcome(
                future: Future[tuple[_WorkItem, ClassificationResult | None]],
            ) -> tuple[_WorkItem, ClassificationResult | None]:
                _stop_now()
                # With a timeout also without ``stop``: on Windows, Ctrl-C does not end a wait
                # without one.
                while not wait((future,), timeout=_STOP_POLL_S).done:
                    _stop_now()
                return future.result()

            announced = False
            calls = _Calls(_classify, to_classify, max_workers)
            try:
                for i, future in enumerate(calls.futures, start=1):
                    item, cls_result = _outcome(future)
                    file_id = item.file_id
                    assert file_id is not None  # checked in _classify
                    if server_down.is_set() and not announced:
                        announced = True
                        logger.warning(
                            "Classifier not reachable or too busy: the remaining files of this "
                            "run are classified by keywords only, the others again on the next run"
                        )
                    pending = cls_result is None or cls_result.method == "fallback"
                    item.classify_stored = True  # both branches below store an outcome
                    if (
                        cls_result is not None
                        and pending
                        and not (cls_result.unreachable or cls_result.busy)
                        and self.db.record_classification_failure(file_id) >= max_failures
                    ):
                        # The server answered, with an error, for this file in run after run:
                        # store the fallback as final rather than ask it again on every run.
                        # A new parse (the file changed) gives it new attempts.
                        pending = False
                        given_up += 1
                    if pending:
                        # Not classified: an error, or skipped while the server was down. Never
                        # stored as a classification, so the next run tries again.
                        domain = self.db.mark_classification_pending(file_id, fallback_domain)
                        result.files_unclassified += 1
                        if (
                            item.reason != "resume_classify"
                            and domain not in result.domains_touched
                        ):
                            result.domains_touched.append(domain)
                        method_counts["unclassified"] = method_counts.get("unclassified", 0) + 1
                        logger.debug(
                            "Classify %d/%d [unclassified] %s -> %s (next run)",
                            i,
                            total_cls,
                            item.scanned.relpath,
                            domain,
                        )
                    else:
                        assert cls_result is not None  # pending otherwise
                        if item.reason == "resume_classify":
                            # Skips a pending row (no classification version): the last real
                            # generation stays the one to roll back to.
                            self.db.archive_generation(file_id, keep=keep)
                        self.db.update_after_classify(file_id, cls_result, CLASSIFICATION_VERSION)
                        if cls_result.domain not in result.domains_touched:
                            result.domains_touched.append(cls_result.domain)
                        key = "cached" if cls_result.cached else cls_result.method
                        method_counts[key] = method_counts.get(key, 0) + 1
                        # confidence is float | None: the model does not always
                        # fill the field in usably, and "%.2f" on None would make
                        # logging drop the whole line with a TypeError.
                        conf = (
                            "n/a"
                            if cls_result.confidence is None
                            else f"{cls_result.confidence:.2f}"
                        )
                        logger.info(
                            "Classify %d/%d [%s] %s -> %s (%s)",
                            i,
                            total_cls,
                            key,
                            item.scanned.relpath,
                            cls_result.domain,
                            conf,
                        )
                    if i % 50 == 0 or i == total_cls:
                        logger.info("Classify: %d/%d %s", i, total_cls, method_counts)
                    progress.update("classify", i, total_cls, result.files_failed)
            finally:
                # After a stop, Ctrl-C or a failure the calls not started yet are dropped, and so
                # are the waits for a busy server; a call under way cannot be interrupted. Its file
                # has no classification, so the next run classifies it.
                ending.set()
                left = calls.end(CALL_GRACE_S)
                if left:
                    logger.warning(
                        "%d classifier call(s) did not end within %.0f s: the run ends without "
                        "their answers",
                        left,
                        CALL_GRACE_S,
                    )

            # How much repairing _resolve_key had to do on the keys this model
            # emitted. A quality signal that needs no gold labels; see log_resolve_stats().
            classifier.log_resolve_stats()

            degraded = result.unclassified_summary_line()
            if degraded:
                logger.warning(degraded)
            if given_up:
                # A count only: the per-file lines above name the files.
                logger.warning(
                    "Classification given up: the classifier failed on %d %s in %d runs in a "
                    "row; stored in the fallback domain until the content changes "
                    "(classifier.max_failed_classifications)",
                    given_up,
                    "file" if given_up == 1 else "files",
                    max_failures,
                )

        result.status = "done"
        self.db.finish_run(result.run_id, result, rebuild_follows=rebuild_follows)
        # One media line per run, always, also when it is all zeroes:
        # "0 harvested" after a run that parsed hundreds of PDFs is exactly the
        # signal that goes unnoticed without it.
        logger.info(result.media.summary_line())
        logger.info(
            "Pipeline done: %s | domains touched: %s",
            result.partition_line(),
            result.domains_touched,
        )
        return result
