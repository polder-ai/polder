"""Base fetcher protocol for Jira content ingestion."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from polder_agent_jira.config import Settings
from polder_agent_jira.storage.database import Database

# Why a harvested image was rejected. Kept as an explicit tuple so the summary
# line always prints every reason, including the ones that scored zero — a
# filter that is silently too strict is exactly what these counters expose.
DROP_REASONS: tuple[str, ...] = (
    "min_bytes",  # smaller than media.min_bytes (icons, spacers)
    "min_dimensions",  # narrower or shorter than media.min_dimensions
    "max_bytes",  # larger than media.max_bytes
    "max_pixels",  # more pixels than media.max_pixels, or a Pillow bomb
    "undecodable",  # raster bytes whose header Pillow cannot read at all
    "allowed_ext",  # an image extension the store has no place for
    "non_image_mime",  # not an image at all (PDF, text, unknown binary, ...)
    "magic_mismatch",  # image name + generic mimetype, but the bytes are not
)


@dataclass
class MediaCounters:
    """Per-run tally of the image harvest.

    One instance lives on the fetcher for the whole run and accumulates over
    every processed backup ZIP; the orchestrator logs `format_summary()` once
    when the run ends.
    """

    harvested: int = 0  # images stored + linked to an issue
    ocr_ran: int = 0  # images actually pushed through Tesseract
    ocr_cache_hits: int = 0  # OCR text reused from the MediaStore sidecar
    members_missing: int = 0  # attachment referenced in XML, absent from ZIP
    store_errors: int = 0  # bytes could not be written to the MediaStore
    dropped: dict[str, int] = field(
        default_factory=lambda: dict.fromkeys(DROP_REASONS, 0),
    )

    def drop(self, reason: str) -> None:
        """Record one rejected image under a `DROP_REASONS` label."""
        if reason not in self.dropped:
            raise ValueError(f"unknown drop reason: {reason!r}")
        self.dropped[reason] += 1

    @property
    def dropped_total(self) -> int:
        return sum(self.dropped.values())

    def format_summary(self) -> str:
        """One-line, log-friendly rendering of the whole tally."""
        breakdown = ", ".join(f"{reason}={self.dropped[reason]}" for reason in DROP_REASONS)
        return (
            f"media harvest: {self.harvested} harvested, "
            f"{self.ocr_ran} OCR'd, {self.ocr_cache_hits} OCR cache hits, "
            f"{self.dropped_total} dropped ({breakdown}), "
            f"{self.members_missing} missing from ZIP, "
            f"{self.store_errors} store errors"
        )


class BaseFetcher(ABC):
    """Abstract base class for Jira content fetchers."""

    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        # Filled in by fetch(); read by the orchestrator after the run.
        self.media_counters = MediaCounters()
        # True when the source yielded nothing while the database already
        # holds issues — an environment error, not a legitimate empty run.
        self.silent_noop = False
        # Names of the exports that could not be ingested; the run is then "partial".
        self.failed_sources: list[str] = []

    @abstractmethod
    def fetch(self) -> dict[str, int]:
        """Ingest content into the database.

        Returns:
            dict mapping project_key → number of issues ingested/updated.
        """
        ...
