"""Confluence REST API v2 fetcher: incremental sync.

OFFLINE BY DEFAULT. Only active when api.enabled: true in config.yaml.
Enable it with: polder-confluence-pipeline --sync-api [--space SPACE_KEY]

Uses the Confluence REST API v2:
- GET /wiki/api/v2/spaces
- GET /wiki/api/v2/pages?space-id={id}&status=current&sort=id&cursor={cursor}
- GET /wiki/api/v2/pages/{id}?body-format=storage

Every sync lists all pages of a space, without their text (250 per request), and then fetches only
the pages that are new or whose version differs from the stored one. The list has no documented
filter on the modification date, and it is what tells which pages were deleted. A page that is not
in a complete list is removed when its stored copy came from this API; after a list that failed
halfway nothing is. A copy from an export stays until a newer export: the list only shows what the
account may see.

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

After an EXTRACTION_VERSION bump the next sync of a space fetches all of its pages once, except
those that are already stored with the new version.
"""

import logging
import time
from datetime import UTC, datetime
from typing import TYPE_CHECKING
from urllib.parse import parse_qs, urlparse

from polder_agent_confluence.config import Settings
from polder_agent_confluence.fetcher.base import BaseFetcher
from polder_agent_confluence.processor.content_extractor import extract_page_text
from polder_agent_confluence.storage.database import Database, StoredPage
from polder_agent_confluence.storage.versioning import EXTRACTION_VERSION

if TYPE_CHECKING:
    import httpx

logger = logging.getLogger("confluence.fetcher.api")


class _PageGoneError(Exception):
    """Confluence answered 404 or 410: the page was deleted, or this account may not see it."""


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
        """Sync all spaces. Returns {space_key: pages_synced}.

        A space that fails does not stop the others; it is reported in ``failed_sources``. So is a
        space of ``spaces.known`` that the API does not list and that has no pages from an export.
        """
        spaces = self._get_all_spaces()
        self._report_missing({s["key"] for s in spaces})
        if not spaces:
            logger.warning("No spaces found via Confluence API")
            return {}

        totals: dict[str, int] = {}
        for space in spaces:
            space_key = space["key"]
            space_name = space.get("name", space_key)
            logger.info("Syncing space: %s (%s)", space_key, space_name)
            try:
                totals[space_key] = self.sync_space(space_key, space["id"], space_name)
            except Exception as exc:  # one failing space must not stop the others
                logger.error("Space %s: sync failed: %s", space_key, exc, exc_info=True)
                self.failed_sources.append(f"{space_key} (REST API)")
                totals[space_key] = 0

        return totals

    def _report_missing(self, listed: set[str]) -> None:
        """Report the configured spaces that the API does not list."""
        stored = set(self.db.get_all_known_spaces())
        for key in dict.fromkeys(space.key for space in self.settings.spaces.known):
            if key in listed:
                continue
            if key in stored and self.db.get_space_last_synced(key) is None:
                logger.info("Space %s: not in the API, its pages come from an export", key)
                continue
            logger.error("Space %s of spaces.known was not found via the API", key)
            self.failed_sources.append(f"{key} (REST API)")

    def fetch_space(self, space_key: str) -> dict[str, int]:
        """Sync a single space by key. Returns {space_key: pages_synced}."""
        spaces = self._get_all_spaces()
        match = next((s for s in spaces if s["key"] == space_key), None)
        if not match:
            logger.error("Space '%s' not found via API", space_key)
            self.failed_sources.append(f"{space_key} (REST API)")
            return {}
        count = self.sync_space(space_key, match["id"], match.get("name", space_key))
        return {space_key: count}

    def sync_space(self, space_key: str, space_id: str, space_name: str = "") -> int:
        """Bring one space up to date. Returns the number of pages fetched and stored.

        Pages that are no longer in the space are removed, see :meth:`_remove_deleted`.
        ``last_synced`` only moves when every changed page was stored, and then to the time this
        sync started (#532). With a page missing it stays, the next sync fetches that page again,
        and the space is reported in ``failed_sources``. So it is when too many pages are gone. A
        page that no longer exists is no failure.
        """
        started_at = datetime.now(UTC).isoformat()
        self.db.upsert_space(space_key, name=space_name, source="api")
        last_synced = self.db.get_space_last_synced(space_key)

        listed = self._list_pages(space_id)  # complete, or it raises and nothing is touched
        stored = self.db.get_stored_pages(space_key)
        gone = set(stored) - set(listed)
        changed = [
            page
            for page_id, page in listed.items()
            if _needs_fetch(stored.get(page_id), _modified(page), last_synced)
        ]
        logger.info(
            "Space %s: last_synced=%s, %d pages, fetching %d new or changed",
            space_key,
            last_synced or "never",
            len(listed),
            len(changed),
        )

        pages_synced = 0
        pages_failed = 0
        for page in changed:
            page_id = str(page["id"])
            try:
                full_content = self._get_page_content(page_id)
            except _PageGoneError:
                logger.info("Page %s no longer exists", page_id)
                gone.add(page_id)
                continue
            if full_content is None:
                logger.warning("Could not fetch content for page %s", page_id)
                pages_failed += 1
                continue

            self.db.upsert_page(
                space_key=space_key,
                page_id=page_id,
                title=page.get("title", "(no title)"),
                full_text=extract_page_text(full_content),
                extraction_version=EXTRACTION_VERSION,
                last_modified=_modified(page),
                source="api",
            )
            pages_synced += 1
            time.sleep(self.settings.api.request_delay_seconds)

        removed = self._remove_deleted(space_key, gone, bool(listed))
        if pages_failed or not removed:
            self.failed_sources.append(f"{space_key} (REST API)")
        if pages_failed:
            logger.error(
                "Space %s: %d page(s) could not be fetched; %d stored. The next sync tries them "
                "again",
                space_key,
                pages_failed,
                pages_synced,
            )
        if pages_failed or not removed:
            return pages_synced

        self.db.update_space_synced_at(space_key, started_at)
        logger.info("Space %s synced: %d pages", space_key, pages_synced)
        return pages_synced

    def _list_pages(self, space_id: str) -> dict[str, dict]:
        """All current pages of a space by id, without their text. Raises when a request fails."""
        listed: dict[str, dict] = {}
        cursor: str | None = None
        followed: set[str] = set()
        while True:
            batch, cursor = self._get_pages_page(space_id=space_id, cursor=cursor)
            listed.update((str(page["id"]), page) for page in batch)
            if not cursor:
                return listed
            if cursor in followed:
                raise RuntimeError("the list of pages does not end: its next page is the same")
            followed.add(cursor)

    def _remove_deleted(self, space_key: str, gone: set[str], listed_any: bool) -> bool:
        """Remove the stored pages in ``gone`` whose copy came from the API.

        Returns False when that would be too many at once: they all stay then. That is more likely
        an account that lost access than a cleanup, and so is an empty list, because every space
        has a home page. ``api.max_removed_share`` and ``api.max_removed_pages`` set the limit.
        """
        cfg = self.settings.api
        synced = {
            p for p, page in self.db.get_stored_pages(space_key).items() if page.source == "api"
        }
        stale = sorted(gone & synced)
        limit = max(cfg.max_removed_pages, cfg.max_removed_share * len(synced))
        if stale and (not listed_any or len(stale) > limit):
            logger.error(
                "Space %s: Confluence no longer shows %d of the %d page(s) that came from it. "
                "Nothing removed: check what the account in api.username may see. If they were "
                "really deleted, raise api.max_removed_share for one sync",
                space_key,
                len(stale),
                len(synced),
            )
            return False
        for page_id in stale:
            self.db.delete_page(space_key, page_id)
        if stale:
            logger.info("Space %s: %d page(s) gone in Confluence, removed", space_key, len(stale))
        return True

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
        """Fetch all spaces from Confluence API, following the pages of the list."""
        spaces: list[dict] = []
        followed: set[str] = set()
        cursor: str | None = None
        while True:
            batch, cursor = self._get_spaces_page(cursor)
            spaces += batch
            if not cursor:
                return spaces
            if cursor in followed:
                raise RuntimeError("the list of spaces does not end: its next page is the same")
            followed.add(cursor)

    def _get_spaces_page(self, cursor: str | None) -> tuple[list[dict], str | None]:
        """Fetch one page of the list of spaces. Returns (spaces, next_cursor_or_None)."""
        from tenacity import retry, stop_after_attempt, wait_exponential

        @retry(
            stop=stop_after_attempt(self.settings.api.max_retries),
            wait=wait_exponential(min=1, max=10),
            reraise=True,
        )
        def _fetch():
            client = self._get_client()
            params: dict = {"limit": 250}
            if cursor:
                params["cursor"] = cursor
            r = client.get("/wiki/api/v2/spaces", params=params)
            r.raise_for_status()
            data = r.json()
            return _results(data), _next_cursor(data)

        return _fetch()

    def _get_pages_page(
        self,
        space_id: str,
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
            # In a fixed order: a page that is edited meanwhile then keeps its place in the list.
            params: dict = {
                "space-id": space_id,
                "limit": 250,
                "status": "current",
                "sort": "id",
            }
            if cursor:
                params["cursor"] = cursor

            r = client.get("/wiki/api/v2/pages", params=params)
            r.raise_for_status()
            data = r.json()
            return _results(data), _next_cursor(data)

        return _fetch()

    def _get_page_content(self, page_id: str) -> str | None:
        """Fetch full page body in storage format; None when that failed.

        Raises :class:`_PageGoneError` when the page does not exist (any more).
        """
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
            if r.status_code in (404, 410):  # asking again gives the same answer
                return None
            r.raise_for_status()
            return r.json()

        try:
            data = _fetch()
        except Exception as exc:
            logger.error("Failed to fetch content for page %s: %s", page_id, exc)
            return None
        if data is None:
            raise _PageGoneError(page_id)
        return data.get("body", {}).get("storage", {}).get("value")

    def close(self) -> None:
        if self._client is not None:
            self._client.close()
            self._client = None


def _results(data: dict) -> list[dict]:
    """The items of one page of a list. Raises without them: that is no empty list."""
    results = data.get("results")
    if not isinstance(results, list):
        raise ValueError("a list from Confluence has no results")
    return results


def _next_cursor(data: dict) -> str | None:
    """The cursor in the link to the next page of a list, or None on the last page.

    Raises when there is a link without a cursor: the list is not complete then.
    """
    link = (data.get("_links") or {}).get("next")
    if not link:
        return None
    cursor = parse_qs(urlparse(link).query).get("cursor")
    if not cursor:
        raise ValueError("the link to the next page of a list from Confluence has no cursor")
    return cursor[0]


def _modified(page: dict) -> str:
    """When the version of a listed page was made; "" when the list does not say."""
    return str((page.get("version") or {}).get("createdAt") or "")


def _needs_fetch(stored: StoredPage | None, modified: str, last_synced: str | None) -> bool:
    """Whether the text of a listed page has to be fetched.

    A page from an earlier sync has the time of its version as Confluence gave it, so any other
    time is another version. A page from an export has a time of another form, or none: it is
    fetched when it changed after the last sync, or when there was none.
    """
    if stored is None or stored.extraction_version != EXTRACTION_VERSION or not modified:
        return True
    if stored.source == "api":
        return stored.last_modified != modified
    return not _is_before(modified, last_synced)


def _is_before(moment: str, limit: str | None) -> bool:
    """Whether an ISO 8601 time lies before another; False when one of them is unreadable."""
    try:
        return datetime.fromisoformat(moment) < datetime.fromisoformat(limit or "")
    except (TypeError, ValueError):
        return False
