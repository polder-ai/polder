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
    method: str = "llm"  # "keyword" | "llm" | "fallback"
    suggested_new_domain: str | None = None
    rationale: str = ""
    cached: bool = False
    input_hash: str | None = None


@dataclass
class MediaCounters:
    """Per-run tally of the embedded-image harvest.

    Lives here rather than in the parser so it can travel: the parse phase runs
    in a ProcessPoolExecutor and the workers have no database connection, so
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
    files_missing: int = 0
    files_failed: int = 0
    files_oversized: int = 0
    domains_touched: list[str] = field(default_factory=list)
    error_message: str = ""
    media: MediaCounters = field(default_factory=MediaCounters)

    def partition_line(self) -> str:
        line = (
            f"Partition: {self.files_new} new, {self.files_changed} changed, "
            f"{self.files_resumed} resume, {self.files_skipped} skipped, "
            f"{self.files_missing} missing"
        )
        if self.files_oversized:
            line += f", {self.files_oversized} oversized"
        return line
