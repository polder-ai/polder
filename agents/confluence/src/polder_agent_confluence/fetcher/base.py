"""Base fetcher protocol for Confluence content ingestion."""

from abc import ABC, abstractmethod

from polder_agent_confluence.config import Settings
from polder_agent_confluence.processor.content_extractor import configure_tesseract
from polder_agent_confluence.storage.database import Database


class BaseFetcher(ABC):
    """Abstract base class for Confluence content fetchers."""

    def __init__(self, settings: Settings, db: Database):
        self.settings = settings
        self.db = db
        # Names of the exports that could not be ingested; the run is then "partial".
        self.failed_sources: list[str] = []
        configure_tesseract(settings.ocr.tesseract_path, settings.ocr.timeout_s)

    @abstractmethod
    def fetch(self) -> dict[str, int]:
        """Ingest content into the database.

        Returns:
            dict mapping space_key → number of pages ingested/updated.
        """
        ...
