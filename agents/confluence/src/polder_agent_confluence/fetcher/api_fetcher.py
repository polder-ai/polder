"""Confluence REST API v2 fetcher: incremental sync.

OFFLINE BY DEFAULT. Only active when api.enabled: true in config.yaml.
Enable it with: polder-confluence-pipeline --sync-api [--space SPACE_KEY]

Uses the Confluence REST API v2:
- GET /wiki/api/v2/spaces
- GET /wiki/api/v2/pages?space-id={id}&modified-from={date}&cursor={cursor}
- GET /wiki/api/v2/pages/{id}?body-format=storage

Auth: Basic auth with api.username and api.token from config.yaml (typically the
${POLDER_CONFLUENCE_API_USER} and ${POLDER_CONFLUENCE_API_TOKEN} environment references).
Retries: tenacity exponential backoff (api.max_retries attempts).

KNOWN LIMITATION: this path harvests no images at all.
    Unlike ZipFetcher, this fetcher calls ``extract_page_text(html)`` WITHOUT an image
    lookup, and it never downloads attachments. Pages synced through the REST API
    therefore get:
      - no image markers (``[image: …]``) in ``full_text``,
      - no bytes in the MediaStore and no ``media`` / ``media_refs`` rows,
      - consequently an empty ``images[]`` in ``/v1/ask`` sources.
    Since ``api.enabled`` is false by default this is harmless, but enabling it would
    silently produce image-less pages, and re-syncing a page that a ZIP export had already
    enriched would overwrite its ``full_text``, dropping the markers it did have.
    Closing this gap means fetching ``/wiki/api/v2/pages/{id}/attachments``, harvesting the
    image bytes through the MediaStore (as ``ZipFetcher._prepare_attachment`` does) and
    passing the resulting lookup into ``extract_page_text``. That changes ``full_text``, so
    it belongs in a bundled EXTRACTION_VERSION bump, never on its own.
"""

import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from polder_agent_confluence.config import Settings
from polder_agent_confluence.fetcher.base import BaseFetcher
from polder_agent_confluence.processor.content_extractor import extract_page_text
from polder_agent_confluence.storage.database import Database
from polder_agent_confluence.storage.versioning import EXTRACTION_VERSION

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger("confluence.fetcher.api")


class ApiFetcher(BaseFetcher):
    """Fetcher that syncs content from the Confluence REST API."""

    def __init__(self, settings: Settings, db: Database):
        if not settings.api.enabled:
            raise RuntimeError(
                "ApiFetcher: api.enabled is false in config.yaml. "
                "Set api.enabled: true to enable Confluence API sync."
            )
        if not (settings.api.username and settings.api.token):
            # Anonymous access is legitimate for a public wiki, but usually a missing secret.
            logger.warning(
                "ApiFetcher: api.username or api.token is empty; requests are sent "
                "anonymously (set POLDER_CONFLUENCE_API_USER and POLDER_CONFLUENCE_API_TOKEN)"
            )
        super().__init__(settings, db)
        self._client: httpx.Client | None = None

    def fetch(self) -> dict[str, int]:
        """Sync all spaces. Returns {space_key: pages_synced}."""
        spaces = self._get_all_spaces()
        if not spaces:
            logger.warning("No spaces found via Confluence API")
            return {}

        totals: dict[str, int] = {}
        for space in spaces:
            space_key = space["key"]
            space_id = space["id"]
            space_name = space.get("name", space_key)
            logger.info("Syncing space: %s (%s)", space_key, space_name)
            count = self.sync_space(space_key, space_id, space_name)
            totals[space_key] = count

        return totals

    def fetch_space(self, space_key: str) -> dict[str, int]:
        """Sync a single space by key. Returns {space_key: pages_synced}."""
        spaces = self._get_all_spaces()
        match = next((s for s in spaces if s["key"] == space_key), None)
        if not match:
            logger.error("Space '%s' not found via API", space_key)
            return {}
        count = self.sync_space(space_key, match["id"], match.get("name", space_key))
        return {space_key: count}

    def sync_space(self, space_key: str, space_id: str, space_name: str = "") -> int:
        """Incrementally sync one space. Returns number of pages synced.

        ``last_synced`` only moves when every changed page was stored, and then to the time this
        sync started (#532). With a page missing it stays, the next sync asks for the same
        period again, and the space is reported in ``failed_sources``.
        """
        started_at = datetime.now(UTC).isoformat()
        self.db.upsert_space(space_key, name=space_name, source="api")
        last_synced = self.db.get_space_last_synced(space_key)

        logger.info(
            "Space %s: last_synced=%s — fetching modified pages",
            space_key,
            last_synced or "never",
        )

        pages_synced = 0
        pages_failed = 0
        cursor = None

        while True:
            page_batch, next_cursor = self._get_pages_page(
                space_id=space_id,
                modified_from=last_synced,
                cursor=cursor,
            )

            for page_stub in page_batch:
                page_id = str(page_stub["id"])
                last_modified = page_stub.get("version", {}).get("createdAt", "")
                title = page_stub.get("title", "(no title)")

                # Check if page is newer than DB
                # For incremental: always fetch full content (API doesn't include body in list)
                full_content = self._get_page_content(page_id)
                if full_content is None:
                    logger.warning("Could not fetch content for page %s", page_id)
                    pages_failed += 1
                    continue

                full_text = extract_page_text(full_content)
                self.db.upsert_page(
                    space_key=space_key,
                    page_id=page_id,
                    title=title,
                    full_text=full_text,
                    extraction_version=EXTRACTION_VERSION,
                    last_modified=last_modified,
                    source="api",
                )
                pages_synced += 1
                time.sleep(self.settings.api.request_delay_seconds)

            if not next_cursor:
                break
            cursor = next_cursor

        if pages_failed:
            self.failed_sources.append(f"{space_key} (REST API)")
            logger.error(
                "Space %s: %d page(s) could not be fetched; %d stored. The next sync asks for "
                "all pages changed since %s again",
                space_key,
                pages_failed,
                pages_synced,
                last_synced or "the beginning",
            )
            return pages_synced

        self.db.update_space_synced_at(space_key, started_at)
        logger.info("Space %s synced: %d pages", space_key, pages_synced)
        return pages_synced

    def _get_client(self):
        """Lazy-initialize httpx client with Basic auth."""
        if self._client is None:
            import httpx

            cfg = self.settings.api
            auth = (cfg.username, cfg.token) if cfg.username and cfg.token else None
            self._client = httpx.Client(
                base_url=cfg.base_url,
                auth=auth,
                timeout=cfg.timeout_seconds,
            )
        return self._client

    def _get_all_spaces(self) -> list[dict]:
        """Fetch all spaces from Confluence API."""
        from tenacity import retry, stop_after_attempt, wait_exponential

        @retry(
            stop=stop_after_attempt(self.settings.api.max_retries),
            wait=wait_exponential(min=1, max=10),
            reraise=True,
        )
        def _fetch():
            client = self._get_client()
            r = client.get("/wiki/api/v2/spaces", params={"limit": 250})
            r.raise_for_status()
            data = r.json()
            return data.get("results", [])

        return _fetch()

    def _get_pages_page(
        self,
        space_id: str,
        modified_from: str | None,
        cursor: str | None,
    ) -> tuple[list[dict], str | None]:
        """Fetch one page of results from the pages endpoint.

        Returns (page_list, next_cursor_or_None).
        """
        from tenacity import retry, stop_after_attempt, wait_exponential

        @retry(
            stop=stop_after_attempt(self.settings.api.max_retries),
            wait=wait_exponential(min=1, max=10),
            reraise=True,
        )
        def _fetch():
            client = self._get_client()
            params: dict = {"space-id": space_id, "limit": 50, "status": "current"}
            if modified_from:
                params["modified-from"] = modified_from
            if cursor:
                params["cursor"] = cursor

            r = client.get("/wiki/api/v2/pages", params=params)
            r.raise_for_status()
            data = r.json()

            results = data.get("results", [])
            next_link = data.get("_links", {}).get("next")
            next_cursor = None
            if next_link:
                # Extract cursor from next link URL
                import urllib.parse

                parsed = urllib.parse.urlparse(next_link)
                qs = urllib.parse.parse_qs(parsed.query)
                cursors = qs.get("cursor", [])
                next_cursor = cursors[0] if cursors else None

            return results, next_cursor

        return _fetch()

    def _get_page_content(self, page_id: str) -> str | None:
        """Fetch full page body in storage format."""
        from tenacity import retry, stop_after_attempt, wait_exponential

        @retry(
            stop=stop_after_attempt(self.settings.api.max_retries),
            wait=wait_exponential(min=1, max=10),
            reraise=True,
        )
        def _fetch():
            client = self._get_client()
            r = client.get(
                f"/wiki/api/v2/pages/{page_id}",
                params={"body-format": "storage"},
            )
            r.raise_for_status()
            data = r.json()
            return data.get("body", {}).get("storage", {}).get("value")

        try:
            return _fetch()
        except Exception as exc:
            logger.error("Failed to fetch content for page %s: %s", page_id, exc)
            return None

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None
