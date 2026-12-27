"""The REST sync only moves ``last_synced`` over pages it really stored (#532).

Every request is mocked; the wiki is ``wiki.example.test``.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from pytest_httpx import HTTPXMock

from polder_agent_confluence.config import ApiConfig, Settings, SpaceConfig
from polder_agent_confluence.fetcher.api_fetcher import ApiFetcher
from polder_agent_confluence.pipeline.orchestrator import Orchestrator
from polder_agent_confluence.storage.database import Database
from polder_agent_confluence.storage.versioning import EXTRACTION_VERSION

BASE = "https://wiki.example.test"
SPACES = f"{BASE}/wiki/api/v2/spaces?limit=250"


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    result = Settings()
    result.api = ApiConfig(
        enabled=True,
        base_url=BASE,
        username="user@example.com",
        token="synthetic",
        max_retries=1,
        request_delay_seconds=0,
    )
    result.media.dir = str(tmp_path / "media")
    return result


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


@pytest.fixture
def fetcher(settings: Settings, db: Database) -> Iterator[ApiFetcher]:
    result = ApiFetcher(settings, db)
    yield result
    result.close()


def _spaces(httpx_mock: HTTPXMock, *keys: str) -> None:
    results = [{"id": f"id-{key}", "key": key, "name": key} for key in keys]
    httpx_mock.add_response(url=SPACES, json={"results": results})


def _listing(httpx_mock: HTTPXMock, space: str, *page_ids: str, following: str = "") -> None:
    pages = [
        {"id": pid, "title": f"Page {pid}", "version": {"createdAt": "2026-12-01T10:00:00Z"}}
        for pid in page_ids
    ]
    links = {"next": f"/wiki/api/v2/pages?cursor={following}"} if following else {}
    httpx_mock.add_response(
        url=re.compile(rf"{BASE}/wiki/api/v2/pages\?space-id=id-{space}&.*"),
        json={"results": pages, "_links": links},
    )


def _page(httpx_mock: HTTPXMock, page_id: str, status: int = 200) -> None:
    body = {"body": {"storage": {"value": f"<p>Text of {page_id}</p>"}}}
    httpx_mock.add_response(
        url=f"{BASE}/wiki/api/v2/pages/{page_id}?body-format=storage",
        status_code=status,
        json=body if status == 200 else {},
    )


def _stored(db: Database, space: str) -> dict[str, str]:
    return {r["page_id"]: r["full_text"] for r in db.get_pages_with_text_for_space(space)}


def test_a_complete_sync_stores_the_time_it_started(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A page edited during the sync, after it was listed, is asked for by the next one."""
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1")
    _page(httpx_mock, "1")
    listed_at: list[datetime] = []
    real = fetcher._get_pages_page

    def _list(**kwargs: object) -> object:
        listed_at.append(datetime.now(UTC))
        return real(**kwargs)

    monkeypatch.setattr(fetcher, "_get_pages_page", _list)

    assert fetcher.fetch() == {"HANDBOOK": 1}

    synced = db.get_space_last_synced("HANDBOOK")
    assert synced is not None
    assert datetime.fromisoformat(synced) <= listed_at[0]
    assert fetcher.failed_sources == []
    assert _stored(db, "HANDBOOK") == {"1": "Text of 1"}


def test_a_page_that_fails_is_asked_for_again(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database
) -> None:
    earlier = "2026-11-01T00:00:00+00:00"
    db.upsert_space("HANDBOOK", source="api")
    db.update_space_synced_at("HANDBOOK", earlier, EXTRACTION_VERSION)
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2", "3")
    _page(httpx_mock, "1")
    _page(httpx_mock, "2", status=500)
    _page(httpx_mock, "3")

    assert fetcher.fetch() == {"HANDBOOK": 2}  # the other pages are stored

    assert sorted(_stored(db, "HANDBOOK")) == ["1", "3"]
    assert db.get_space_last_synced("HANDBOOK") == earlier
    assert fetcher.failed_sources == ["HANDBOOK (REST API)"]

    # The next sync asks for the same period, gets the page, and moves on.
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2", "3")
    for pid in ("1", "2", "3"):
        _page(httpx_mock, pid)
    assert fetcher.fetch() == {"HANDBOOK": 3}

    listings = [r for r in httpx_mock.get_requests() if r.url.path.endswith("/pages")]
    assert [r.url.params["modified-from"] for r in listings] == [earlier, earlier]
    assert sorted(_stored(db, "HANDBOOK")) == ["1", "2", "3"]
    assert db.get_space_last_synced("HANDBOOK") != earlier


def test_a_failure_on_the_first_of_several_list_pages_counts(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database
) -> None:
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", following="abc")
    _page(httpx_mock, "1", status=500)
    _listing(httpx_mock, "HANDBOOK", "2")
    _page(httpx_mock, "2")

    assert fetcher.fetch_space("HANDBOOK") == {"HANDBOOK": 1}

    assert db.get_space_last_synced("HANDBOOK") is None
    assert fetcher.failed_sources == ["HANDBOOK (REST API)"]


def test_one_space_with_a_failed_page_does_not_hold_back_another(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database
) -> None:
    _spaces(httpx_mock, "BAD", "GOOD")
    _listing(httpx_mock, "BAD", "1")
    _page(httpx_mock, "1", status=500)
    _listing(httpx_mock, "GOOD", "2")
    _page(httpx_mock, "2")

    assert fetcher.fetch() == {"BAD": 0, "GOOD": 1}

    assert db.get_space_last_synced("BAD") is None
    assert db.get_space_last_synced("GOOD") is not None


def test_the_run_is_partial_when_a_page_failed(
    httpx_mock: HTTPXMock, settings: Settings, db: Database, tmp_path: Path
) -> None:
    """``partial`` is what makes the pipeline command exit with code 1."""
    (tmp_path / "exports").mkdir()
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2")
    _page(httpx_mock, "1", status=500)
    _page(httpx_mock, "2")

    result = Orchestrator(settings, db, project_root=tmp_path).run(
        sync_api=True, exports_dir=tmp_path / "exports"
    )

    assert result.status == "partial"
    assert result.error_message == "Sources not ingested: HANDBOOK (REST API)"
    assert result.pages_ingested == 1


def test_all_pages_of_the_list_of_spaces_are_read(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher
) -> None:
    link = "/wiki/api/v2/spaces?limit=250&cursor=more%3D"
    first = [{"id": f"id-{n}", "key": f"S{n}"} for n in range(250)]
    httpx_mock.add_response(url=SPACES, json={"results": first, "_links": {"next": link}})
    httpx_mock.add_response(
        url=f"{BASE}{link}", json={"results": [{"id": "id-LAST", "key": "LAST"}]}
    )
    _listing(httpx_mock, "LAST", "1")
    _page(httpx_mock, "1")

    assert fetcher.fetch_space("LAST") == {"LAST": 1}
    assert fetcher.failed_sources == []


def test_a_named_space_that_is_not_found_is_a_failure(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher
) -> None:
    _spaces(httpx_mock, "HANDBOOK")
    assert fetcher.fetch_space("HANDBOOKS") == {}
    assert fetcher.failed_sources == ["HANDBOOKS (REST API)"]


def test_a_known_space_that_the_api_does_not_list_is_a_failure(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database, settings: Settings
) -> None:
    """Not one whose pages come from an export: that is how a space without access is indexed."""
    settings.spaces.known = [SpaceConfig(key=key) for key in ("HANDBOOK", "GONE", "FIN", "NEW")]
    for key in ("GONE", "FIN"):
        db.upsert_space(key)
        db.upsert_page(key, f"{key}-1", "Page", "text", EXTRACTION_VERSION)
    db.update_space_synced_at("GONE", "2026-11-01T00:00:00+00:00", EXTRACTION_VERSION)
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK")

    assert fetcher.fetch() == {"HANDBOOK": 0}
    assert fetcher.failed_sources == ["GONE (REST API)", "NEW (REST API)"]


def test_a_space_that_fails_does_not_stop_the_next(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database
) -> None:
    _spaces(httpx_mock, "BAD", "GOOD")
    httpx_mock.add_response(
        url=re.compile(rf"{BASE}/wiki/api/v2/pages\?space-id=id-BAD&.*"), status_code=403
    )
    _listing(httpx_mock, "GOOD", "2")
    _page(httpx_mock, "2")

    assert fetcher.fetch() == {"BAD": 0, "GOOD": 1}
    assert fetcher.failed_sources == ["BAD (REST API)"]
    assert db.get_space_last_synced("BAD") is None


@pytest.mark.parametrize("status", [404, 410])
def test_a_page_that_no_longer_exists_is_removed_and_no_failure(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database, settings: Settings, status: int
) -> None:
    settings.api.max_retries = 3  # one answer is enough
    db.upsert_space("HANDBOOK")
    db.upsert_page("HANDBOOK", "1", "Page", "text", EXTRACTION_VERSION)
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2")
    _page(httpx_mock, "1", status=status)
    _page(httpx_mock, "2")

    assert fetcher.fetch() == {"HANDBOOK": 1}

    assert fetcher.failed_sources == []
    assert db.get_space_last_synced("HANDBOOK") is not None
    assert sorted(_stored(db, "HANDBOOK")) == ["2"]
    assert db.get_shard_stale("HANDBOOK") == 1


def test_one_full_sync_follows_a_new_extraction_version(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database
) -> None:
    synced = "2026-12-20T00:00:00+00:00"  # after the date of every page in the list
    db.upsert_space("HANDBOOK", source="api")
    db.upsert_page("HANDBOOK", "1", "Page", "old", EXTRACTION_VERSION - 1, source="api")
    # Read by a run with the new version that missed another page.
    db.upsert_page("HANDBOOK", "2", "Page", "current", EXTRACTION_VERSION, source="api")
    db.update_space_synced_at("HANDBOOK", synced, EXTRACTION_VERSION - 1)
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2")
    _page(httpx_mock, "1")

    assert fetcher.fetch() == {"HANDBOOK": 1}
    assert _stored(db, "HANDBOOK") == {"1": "Text of 1", "2": "current"}

    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK")
    assert fetcher.fetch() == {"HANDBOOK": 0}
    listings = [r for r in httpx_mock.get_requests() if r.url.path.endswith("/pages")]
    assert ["modified-from" in r.url.params for r in listings] == [False, True]
