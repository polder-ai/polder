"""The REST sync: which pages it fetches, which it removes, and when a sync counts as complete.

``last_synced`` only moves over pages that were really stored (#532). What is new, changed or
deleted follows from the complete list of the pages of a space, not from a filter in the request.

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


LISTED = "2026-12-01T10:00:00.000Z"


def _listing(
    httpx_mock: HTTPXMock,
    space: str,
    *page_ids: str,
    following: str = "",
    modified: str | None = LISTED,
) -> None:
    pages = [
        {"id": pid, "title": f"Page {pid}", "version": {"createdAt": modified} if modified else {}}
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
    db.update_space_synced_at("HANDBOOK", earlier)
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2", "3")
    _page(httpx_mock, "1")
    _page(httpx_mock, "2", status=500)
    _page(httpx_mock, "3")

    assert fetcher.fetch() == {"HANDBOOK": 2}  # the other pages are stored

    assert sorted(_stored(db, "HANDBOOK")) == ["1", "3"]
    assert db.get_space_last_synced("HANDBOOK") == earlier
    assert fetcher.failed_sources == ["HANDBOOK (REST API)"]

    # The next sync gets that page only, and moves on.
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2", "3")
    _page(httpx_mock, "2")
    assert fetcher.fetch() == {"HANDBOOK": 1}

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
    db.update_space_synced_at("GONE", "2026-11-01T00:00:00+00:00")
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
    db.upsert_page("HANDBOOK", "1", "Page", "text", EXTRACTION_VERSION, source="api")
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
    db.upsert_space("HANDBOOK", source="api")
    versions = {"1": EXTRACTION_VERSION - 1, "2": EXTRACTION_VERSION}  # an unfinished sync read 2
    for page_id, version in versions.items():
        db.upsert_page("HANDBOOK", page_id, "Page", "old", version, "", LISTED, "api")
    db.update_space_synced_at("HANDBOOK", "2026-12-20T00:00:00+00:00")
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2")
    _page(httpx_mock, "1")

    assert fetcher.fetch() == {"HANDBOOK": 1}
    assert _stored(db, "HANDBOOK") == {"1": "Text of 1", "2": "old"}

    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2")
    assert fetcher.fetch() == {"HANDBOOK": 0}


# --- which pages are fetched: from the list, whatever the server does with a filter -------------


def _page_requests(httpx_mock: HTTPXMock) -> list[str]:
    return [
        r.url.path.rsplit("/", 1)[1] for r in httpx_mock.get_requests() if "/pages/" in r.url.path
    ]


def test_only_documented_parameters_are_sent(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database
) -> None:
    """``modified-from`` is none: a server may ignore it (every page) or refuse it (no page)."""
    db.upsert_space("HANDBOOK", source="api")
    db.update_space_synced_at("HANDBOOK", "2026-11-01T00:00:00+00:00")
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", following="abc")
    _listing(httpx_mock, "HANDBOOK", "2")
    for page_id in ("1", "2"):
        _page(httpx_mock, page_id)

    fetcher.fetch()

    listings = [r for r in httpx_mock.get_requests() if r.url.path.endswith("/pages")]
    assert [set(r.url.params) for r in listings] == [
        {"space-id", "limit", "status", "sort"},
        {"space-id", "limit", "status", "sort", "cursor"},
    ]


@pytest.mark.parametrize(
    ("source", "modified", "listed", "fetched"),
    [
        ("api", LISTED, LISTED, False),
        # Another version, also one that is older by its date: a version that was put back.
        ("api", LISTED, "2026-12-24T10:00:00.000Z", True),
        ("api", LISTED, "2026-10-01T10:00:00.000Z", True),
        # From an export, whose dates have another form or are missing.
        ("zip", "2026-12-01 11:00:00.000", LISTED, False),
        ("zip", "", "2026-12-24T10:00:00.000Z", True),
        # Without a date there is nothing to compare.
        ("api", "", None, True),
        ("zip", "", None, True),
    ],
)
def test_a_page_is_fetched_when_its_version_changed(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database, source, modified, listed, fetched
) -> None:
    db.upsert_space("HANDBOOK")
    db.upsert_page("HANDBOOK", "1", "Page", "old", EXTRACTION_VERSION, "", modified, source)
    db.update_space_synced_at("HANDBOOK", "2026-12-20T00:00:00+00:00")
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", modified=listed)
    if fetched:
        _page(httpx_mock, "1")

    assert fetcher.fetch() == {"HANDBOOK": int(fetched)}
    assert _page_requests(httpx_mock) == ["1"] * fetched


def test_a_page_the_database_missed_is_fetched_whatever_its_date(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, db: Database
) -> None:
    """For example a page that this account may see since today."""
    db.upsert_space("HANDBOOK", source="api")
    db.update_space_synced_at("HANDBOOK", "2026-12-20T00:00:00+00:00")
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", modified="2025-01-01T00:00:00.000Z")
    _page(httpx_mock, "1")

    assert fetcher.fetch() == {"HANDBOOK": 1}


# --- pages that were deleted in Confluence ------------------------------------------------------


@pytest.fixture
def three_pages(db: Database) -> Database:
    """Pages 1 and 2 from a sync and an export, and one of an HTML export (its id is a path)."""
    db.upsert_space("HANDBOOK")
    for page_id, source in (("1", "api"), ("2", "zip"), ("/exports/Old page.html", "zip")):
        db.upsert_page("HANDBOOK", page_id, "P", "text", EXTRACTION_VERSION, "", LISTED, source)
    db.update_space_synced_at("HANDBOOK", "2026-12-20T00:00:00+00:00")
    return db


def test_a_synced_page_that_is_no_longer_listed_is_removed(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, three_pages: Database
) -> None:
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", following="abc")
    _listing(httpx_mock, "HANDBOOK", "2")  # on the second page of the list

    assert fetcher.fetch() == {"HANDBOOK": 0}

    assert sorted(_stored(three_pages, "HANDBOOK")) == ["/exports/Old page.html", "2"]
    assert three_pages.get_shard_stale("HANDBOOK") == 1  # its chunks leave with the next rebuild
    assert fetcher.failed_sources == []


def test_a_page_from_an_export_stays_when_the_account_cannot_see_it(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, three_pages: Database
) -> None:
    """The same export would not bring it back: it is not read twice."""
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1")

    assert fetcher.fetch() == {"HANDBOOK": 0}

    assert len(_stored(three_pages, "HANDBOOK")) == 3
    assert fetcher.failed_sources == []


def test_a_page_from_an_export_stays_when_its_text_is_refused(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, three_pages: Database
) -> None:
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", "2", modified="2026-12-24T10:00:00.000Z")
    _page(httpx_mock, "1")
    _page(httpx_mock, "2", status=404)

    assert fetcher.fetch() == {"HANDBOOK": 1}

    assert _stored(three_pages, "HANDBOOK")["2"] == "text"
    assert fetcher.failed_sources == []


@pytest.fixture
def forty_pages(db: Database) -> Database:
    db.upsert_space("HANDBOOK", source="api")
    for n in range(40):
        db.upsert_page("HANDBOOK", str(n), "P", "text", EXTRACTION_VERSION, "", LISTED, "api")
    db.update_space_synced_at("HANDBOOK", "2026-12-20T00:00:00+00:00")
    return db


def test_a_sync_that_would_remove_many_pages_at_once_removes_none(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, forty_pages: Database
) -> None:
    """More likely an account that lost access. What is new is still stored."""
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", *map(str, range(20)), "new")
    _page(httpx_mock, "new")

    assert fetcher.fetch() == {"HANDBOOK": 1}

    assert len(_stored(forty_pages, "HANDBOOK")) == 41
    assert fetcher.failed_sources == ["HANDBOOK (REST API)"]
    assert forty_pages.get_space_last_synced("HANDBOOK") == "2026-12-20T00:00:00+00:00"


@pytest.mark.parametrize(("left", "share"), [(30, 0.25), (1, 1.0)])
def test_pages_within_the_limit_are_removed(
    httpx_mock: HTTPXMock,
    fetcher: ApiFetcher,
    forty_pages: Database,
    settings: Settings,
    left: int,
    share: float,
) -> None:
    settings.api.max_removed_share = share
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", *map(str, range(left)))

    assert fetcher.fetch() == {"HANDBOOK": 0}

    assert len(_stored(forty_pages, "HANDBOOK")) == left
    assert fetcher.failed_sources == []


def test_text_requests_that_are_all_refused_remove_nothing(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, forty_pages: Database
) -> None:
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", *map(str, range(40)), modified="2026-12-24T10:00:00.000Z")
    httpx_mock.add_response(
        url=re.compile(rf"{BASE}/wiki/api/v2/pages/\d+\?.*"), status_code=404, is_reusable=True
    )

    assert fetcher.fetch() == {"HANDBOOK": 0}

    assert len(_stored(forty_pages, "HANDBOOK")) == 40
    assert fetcher.failed_sources == ["HANDBOOK (REST API)"]


@pytest.mark.parametrize(
    "answer",
    [
        {"results": [{"id": "9"}], "_links": {"next": "/wiki/api/v2/pages?limit=250"}},
        {"message": "try again later"},
        {"results": None},
    ],
    ids=["next page without a cursor", "no results", "empty results"],
)
def test_an_incomplete_list_removes_nothing(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, three_pages: Database, answer: dict
) -> None:
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "9", following="abc")
    httpx_mock.add_response(url=re.compile(r".*[?&]cursor=abc.*"), json=answer)

    assert fetcher.fetch() == {"HANDBOOK": 0}

    assert len(_stored(three_pages, "HANDBOOK")) == 3
    assert fetcher.failed_sources == ["HANDBOOK (REST API)"]


def test_an_incomplete_list_of_spaces_fails_the_run(
    httpx_mock: HTTPXMock, settings: Settings, db: Database, tmp_path: Path
) -> None:
    (tmp_path / "exports").mkdir()
    httpx_mock.add_response(url=SPACES, json={"message": "try again later"})

    result = Orchestrator(settings, db, project_root=tmp_path).run(
        sync_api=True, exports_dir=tmp_path / "exports"
    )

    assert result.error_message == "Sources not ingested: REST API"


def test_a_list_that_fails_halfway_removes_nothing(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, three_pages: Database
) -> None:
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK", "1", following="abc")
    httpx_mock.add_response(url=re.compile(r".*[?&]cursor=abc.*"), status_code=500)

    assert fetcher.fetch() == {"HANDBOOK": 0}

    assert len(_stored(three_pages, "HANDBOOK")) == 3
    assert fetcher.failed_sources == ["HANDBOOK (REST API)"]
    assert three_pages.get_space_last_synced("HANDBOOK") == "2026-12-20T00:00:00+00:00"


def test_a_list_that_repeats_its_page_is_no_complete_list(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, three_pages: Database
) -> None:
    """A server or proxy that ignores the cursor would keep the sync going for ever."""
    _spaces(httpx_mock, "HANDBOOK")
    for _ in range(2):
        _listing(httpx_mock, "HANDBOOK", "1", following="abc")

    assert fetcher.fetch() == {"HANDBOOK": 0}

    assert len(_stored(three_pages, "HANDBOOK")) == 3
    assert fetcher.failed_sources == ["HANDBOOK (REST API)"]


def test_an_empty_list_does_not_empty_a_space(
    httpx_mock: HTTPXMock, fetcher: ApiFetcher, three_pages: Database
) -> None:
    _spaces(httpx_mock, "HANDBOOK")
    _listing(httpx_mock, "HANDBOOK")

    assert fetcher.fetch() == {"HANDBOOK": 0}

    assert len(_stored(three_pages, "HANDBOOK")) == 3
    assert fetcher.failed_sources == ["HANDBOOK (REST API)"]


def test_a_list_of_spaces_that_repeats_its_cursor_stops(monkeypatch):
    fetcher = object.__new__(ApiFetcher)
    monkeypatch.setattr(fetcher, "_get_spaces_page", lambda cursor: ([], "same"), raising=False)
    with pytest.raises(RuntimeError, match="does not end"):
        fetcher._get_all_spaces()
