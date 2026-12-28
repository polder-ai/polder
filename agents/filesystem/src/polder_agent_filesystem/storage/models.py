"""Dataclasses mirroring the filesystem-agent SQLite schema."""

from dataclasses import dataclass, field


@dataclass
class ScannedFile:
    """A file found on disk by the scanner (no content read yet)."""

    root_key: str
    abspath: str
    relpath: str
    extension: str  # lowercase, no leading dot
    size_bytes: int
    mtime: float
    created: float | None = None  # filesystem creation time (birthtime), if known
    # Set when the scanner found the file but deliberately will not parse it
    # (currently only "oversized"). Such a file still gets a DB row so it stays
    # visible and can be reconsidered later, rather than silently vanishing.
    skip_reason: str | None = None


@dataclass
class ClassificationResult:
    """Outcome of domain classification for one file."""

    domain: str
    # None = the model returned no usable confidence. That is a third state next
    # to "sure" and "unsure": with structured output the model must fill a
    # required numeric field, and it regularly fills it with 0, a wild value or
    # inf rather than a judgement. Storing that as 0.0 would be a lie the
    # confidence gate then acts on. NULL in the database.
    confidence: float | None
    # "fallback" means the backend raised: NO classification took place, and the pipeline stores
    # the file as still to be classified. A model that answers with the fallback domain (low
    # confidence, a key outside the taxonomy) gives "llm" with the fallback domain: final.
    method: str = "llm"  # "keyword" | "llm" | "fallback"
    suggested_new_domain: str | None = None
    rationale: str = ""
    cached: bool = False
    input_hash: str | None = None
    # With method "fallback": the backend could not be reached at all (connection refused or
    # timed out), so the pipeline stops sending it files for the rest of the run.
    unreachable: bool = False
    # With method "fallback": the backend was still busy (HTTP 429 or 503) after the waits of
    # DomainClassifier. The pipeline treats it as unreachable: no failure of this file.
    busy: bool = False


@dataclass
class MediaCounters:
    """Per-run tally of the embedded-image harvest.

    Lives here rather than in the parser so it can travel: the parse phase runs
    in separate parse processes that have no database connection, so
    each worker fills its own instance and returns it alongside the media
    metadata; the main process merges them into the run result.

    ``dropped`` is keyed by filter reason (see DROP_REASONS) because "how many
    images did we lose?" is unanswerable without knowing WHICH filter took
    them — that is the difference between "min_dimensions is too strict" and
    "these documents genuinely only hold decoration".
    """

    harvested: int = 0
    ocred: int = 0  # images actually sent through the OCR engine
    ocr_cache_hits: int = 0  # images whose OCR text came from the store
    # Pages and pictures without a text layer that OCR would have read, had it been available. The
    # pipeline remembers per file whether there were any, and reads those files again with OCR.
    ocr_missing: int = 0
    dropped: dict[str, int] = field(default_factory=dict)

    # Fixed order, so the summary line reads the same from run to run.
    DROP_REASONS = (
        "min_bytes",
        "max_bytes",
        "max_pixels",
        "min_dimensions",
        "allowed_ext",
        "undecodable",
        "max_per_doc",
    )

    def drop(self, reason: str, count: int = 1) -> None:
        """Tally ``count`` rejected images under one filter reason."""
        if reason not in self.DROP_REASONS:
            raise ValueError(f"unknown media drop reason: {reason}")
        self.dropped[reason] = self.dropped.get(reason, 0) + count

    def merge(self, other: "MediaCounters") -> None:
        """Fold another worker's tally into this one."""
        self.harvested += other.harvested
        self.ocred += other.ocred
        self.ocr_cache_hits += other.ocr_cache_hits
        self.ocr_missing += other.ocr_missing
        for reason, count in other.dropped.items():
            self.dropped[reason] = self.dropped.get(reason, 0) + count

    @property
    def total_dropped(self) -> int:
        return sum(self.dropped.values())

    def summary_line(self) -> str:
        """The one INFO line per run.

        Only non-zero reasons are listed: a filter that took nothing is not
        the filter anyone is looking for.
        """
        reasons = ", ".join(
            f"{reason} {self.dropped[reason]}"
            for reason in self.DROP_REASONS
            if self.dropped.get(reason)
        )
        line = (
            f"Media: {self.harvested} harvested, {self.ocred} OCR'd, "
            f"{self.ocr_cache_hits} OCR cache hits, "
            f"{self.total_dropped} dropped"
        )
        return f"{line} ({reasons})" if reasons else line


#: Plain-English label per ``UnsupportedFormatError.reason`` for the run summary.
UNSUPPORTED_REASON_LABELS: dict[str, str] = {
    "encrypted": "password-protected",
    "word-6/95": "Word 95 and older",
    "biff-too-old": "Excel 4 and older",
    "rtf": "RTF saved as .doc",
    "html": "HTML saved as .doc or .xls",
}


@dataclass
class PipelineRunResult:
    """Counters for one pipeline run (every scanned file lands in one partition)."""

    status: str = "running"
    # The pipeline_runs row of this run; None for a dry-run, which records nothing.
    run_id: int | None = None
    files_scanned: int = 0
    files_new: int = 0
    files_changed: int = 0
    files_resumed: int = 0
    files_skipped: int = 0
    # Unchanged files that were 'missing' and are present again; log line only, not
    # stored in pipeline_runs.
    files_restored: int = 0
    files_missing: int = 0
    files_failed: int = 0
    files_oversized: int = 0
    # Files that BECAME unsupported in this run (newly parsed and refused), by
    # reason code. Unchanged files that stay unsupported are skipped, not counted.
    # In-memory only: the pipeline_runs table has no column for it.
    files_unsupported: int = 0
    unsupported_reasons: dict[str, int] = field(default_factory=dict)
    # Files left without a classification this run because the classifier was unreachable, busy
    # or failed. They keep their earlier domain (a new file: the fallback domain) and are classified
    # again on the next run. Stored in pipeline_runs when the run ends.
    files_unclassified: int = 0
    domains_touched: list[str] = field(default_factory=list)
    error_message: str = ""
    media: MediaCounters = field(default_factory=MediaCounters)

    def partition_line(self) -> str:
        line = (
            f"Partition: {self.files_new} new, {self.files_changed} changed, "
            f"{self.files_resumed} resume, {self.files_skipped} skipped, "
            f"{self.files_restored} restored, {self.files_missing} missing"
        )
        if self.files_oversized:
            line += f", {self.files_oversized} oversized"
        if self.files_unsupported:
            line += f", {self.files_unsupported} unsupported"
        if self.files_unclassified:
            line += f", {self.files_unclassified} unclassified"
        return line

    def unsupported_summary_line(self) -> str:
        """The one log line for files that became unsupported this run ("" when none).

        Names the reasons (counts only, never a path or a document's words) and
        says they will not be retried, so a reader knows why the same files do
        not come back next run. The LibreOffice hint is left out when every file
        is password-protected: no converter opens those without the password.
        """
        if not self.files_unsupported:
            return ""
        parts = ", ".join(
            f"{count} {UNSUPPORTED_REASON_LABELS.get(reason, reason or 'unsupported format')}"
            for reason, count in sorted(
                self.unsupported_reasons.items(), key=lambda item: (-item[1], item[0])
            )
        )
        one = self.files_unsupported == 1
        line = (
            f"{self.files_unsupported} {'file' if one else 'files'} in an unsupported format "
            f"could not be read ({parts}). "
            f"{'It is' if one else 'They are'} not tried again until "
            f"{'it changes' if one else 'they change'}."
        )
        if any(reason != "encrypted" for reason in self.unsupported_reasons):
            line += (
                f" LibreOffice may read {'it' if one else 'them'}"
                " (parsers.extensions.<ext>.method: libreoffice)."
            )
        return line

    def unclassified_summary_line(self) -> str:
        """The one log line for files this run could not classify ("" when none).

        A count only, never a path: the per-file detail is at debug level.
        """
        n = self.files_unclassified
        if not n:
            return ""
        one = n == 1
        return (
            f"Classification degraded: {n} {'file' if one else 'files'} could not be classified "
            "because the classifier was unreachable, too busy or failed. "
            f"{'It keeps its' if one else 'They keep their'} earlier domain (a new file: the "
            f"fallback domain) and {'is' if one else 'are'} classified again on the next run."
        )
