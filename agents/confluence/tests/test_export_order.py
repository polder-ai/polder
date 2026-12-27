"""Several exports of one space: the newest is the truth, also when it is broken (#532).

All exports are synthetic; modification times are set, never taken from the clock.
"""

from __future__ import annotations

import logging
import os
import zipfile
from collections.abc import Iterator
from pathlib import Path

import pytest

from polder_agent_confluence.config import Settings
from polder_agent_confluence.fetcher.snapshot import Snapshot, SpaceEntry, find_snapshot
from polder_agent_confluence.fetcher.zip_fetcher import ZipFetcher
from polder_agent_confluence.pipeline.orchestrator import Orchestrator
from polder_agent_confluence.storage.database import Database

_PAGE = """
  <object class="Page"><id name="id">{id}</id><property name="title">{title}</property></object>"""


@pytest.fixture
def exports(tmp_path: Path) -> Path:
    path = tmp_path / "exports"
    path.mkdir()
    return path


@pytest.fixture
def db() -> Iterator[Database]:
    database = Database(":memory:")
    database.initialize()
    yield database
    database.close()


def _at(path: Path, age: int) -> Path:
    os.utime(path, (1_800_000_000 + age, 1_800_000_000 + age))
    return path


def _xml(path: Path, age: int, key: str, pages: dict[str, str], *, cut: int = 0) -> Path:
    body = "".join(_PAGE.format(id=pid, title=title) for pid, title in pages.items())
    text = (
        f'<hibernate-generic>\n  <object class="Space"><id name="id">1</id>'
        f'<property name="key">{key}</property></object>{body}\n</hibernate-generic>'
    )
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr("entities.xml", text[: len(text) - cut])
    return _at(path, age)


def _html(path: Path, age: int, *names: str) -> Path:
    with zipfile.ZipFile(path, "w") as zf:
        for name in names:
            zf.writestr(f"{name}.html", f"<html><body><p>Text of {name}</p></body></html>")
    return _at(path, age)


def _broken(path: Path, age: int) -> Path:
    path.write_bytes(b"not a zip")
    return _at(path, age)


def _fetch(exports: Path, db: Database, snapshot: Snapshot | None = None) -> ZipFetcher:
    fetcher = ZipFetcher(
        Settings(), db, exports_dir=exports, media_dir=exports / "media", snapshot=snapshot
    )
    fetcher.fetch()
    return fetcher


def _titles(db: Database, space: str = "HR") -> dict[str, str]:
    rows = db._get_conn().execute("SELECT page_id, title FROM pages WHERE space_key = ?", (space,))
    return {Path(r["page_id"]).name: r["title"] for r in rows}


def test_the_newest_file_wins_not_the_last_name(exports: Path, db: Database) -> None:
    _xml(exports / "z.zip", 1, "HR", {"1": "old", "2": "gone"})
    _xml(exports / "a.zip", 2, "HR", {"1": "new"})

    assert _fetch(exports, db).failed_sources == []

    assert _titles(db) == {"1": "new"}


def test_the_name_decides_between_equal_times(exports: Path, db: Database) -> None:
    _xml(exports / "hr-2.zip", 1, "HR", {"1": "second"})
    _xml(exports / "hr-1.zip", 1, "HR", {"1": "first"})
    _fetch(exports, db)
    assert _titles(db) == {"1": "second"}


def test_a_cut_off_newer_export_leaves_the_space_as_it_was(exports: Path, db: Database) -> None:
    """The reproduced case: the older export put the space back to its older content."""
    old = _xml(exports / "hr-1.zip", 1, "HR", {"1": "old"})
    _xml(exports / "hr-2.zip", 2, "HR", {"1": "new", "2": "added"})
    _fetch(exports, db)
    assert _titles(db) == {"1": "new", "2": "added"}

    _xml(exports / "hr-3.zip", 3, "HR", {"1": "newest"}, cut=20)
    (exports / "hr-2.zip").unlink()
    fetcher = _fetch(exports, db)

    assert old.exists()
    assert _titles(db) == {"1": "new", "2": "added"}
    assert fetcher.failed_sources == ["hr-3.zip"]


def test_a_failure_after_the_space_is_known_holds_back_that_space_only(
    exports: Path, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    _xml(exports / "hr-1.zip", 1, "HR", {"1": "old"})
    _xml(exports / "it-1.zip", 1, "IT", {"5": "it, old"})
    _fetch(exports, db)
    _xml(exports / "it-1.zip", 2, "IT", {"5": "it, new"})
    _xml(exports / "hr-1.zip", 2, "HR", {"1": "still older than the broken one"})
    _xml(exports / "hr-2.zip", 3, "HR", {"1": "newest"})
    real = ZipFetcher._process_xml_export

    def _fail(self: ZipFetcher, entities: str, unzip: Path, key: str, name: str, **kw: str) -> int:
        if name == "hr-2.zip":
            raise OSError("read error")
        return real(self, entities, unzip, key, name, **kw)

    monkeypatch.setattr(ZipFetcher, "_process_xml_export", _fail)
    _fetch(exports, db)

    assert _titles(db) == {"1": "old"}
    assert _titles(db, "IT") == {"5": "it, new"}


def test_a_zip_of_unknown_space_holds_back_older_exports_of_known_spaces(
    exports: Path, db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    _xml(exports / "hr.zip", 1, "HR", {"1": "current"})
    _fetch(exports, db)
    _xml(exports / "hr.zip", 1, "HR", {"1": "older content"})
    _xml(exports / "it.zip", 1, "IT", {"5": "a space without pages yet"})
    _broken(exports / "x.zip", 5)

    with caplog.at_level(logging.WARNING, logger="confluence.fetcher.zip"):
        fetcher = _fetch(exports, db)

    assert fetcher.failed_sources == ["x.zip"]
    assert _titles(db) == {"1": "current"}
    assert _titles(db, "IT") == {"5": "a space without pages yet"}
    assert any("hr.zip" in r.getMessage() for r in caplog.records)

    _xml(exports / "hr.zip", 6, "HR", {"1": "newer than the broken one"})
    _fetch(exports, db)
    assert _titles(db) == {"1": "newer than the broken one"}


def test_a_space_without_pages_is_filled_from_an_older_export(exports: Path, db: Database) -> None:
    _xml(exports / "hr-1.zip", 1, "HR", {"1": "old"})
    _xml(exports / "hr-2.zip", 2, "HR", {"1": "new"}, cut=20)

    fetcher = _fetch(exports, db)

    assert _titles(db) == {"1": "old"}
    assert fetcher.failed_sources == ["hr-2.zip"]


def test_html_exports_add_up_on_top_of_an_older_xml_export(exports: Path, db: Database) -> None:
    _html(exports / "a-HR.zip", 3, "third")
    _html(exports / "b-HR.zip", 2, "second")
    _xml(exports / "c.zip", 1, "HR", {"1": "xml"})
    for _ in range(2):  # and a second run removes nothing it adds again
        _fetch(exports, db)
        assert _titles(db) == {"1": "xml", "second.html": "second", "third.html": "third"}
    assert db.get_shard_stale("HR") == 0


def test_an_xml_export_replaces_the_html_exports_before_it(exports: Path, db: Database) -> None:
    _html(exports / "z-HR.zip", 1, "first")
    _fetch(exports, db)
    _xml(exports / "a.zip", 2, "HR", {"1": "xml"})

    _fetch(exports, db)

    assert _titles(db) == {"1": "xml"}


def test_a_failed_zip_in_a_snapshot_is_held_against_its_space(exports: Path, db: Database) -> None:
    def _snapshot() -> Snapshot:
        entries = [SpaceEntry(k, k, "xml", "ok", 1, exports / k) for k in ("HR", "IT")]
        return Snapshot(root=exports, spaces=entries)

    for key in ("HR", "IT"):
        (exports / key).mkdir()
        _xml(exports / key / "1.zip", 1, key, {"1": "old"})
    _fetch(exports, db, _snapshot())
    _xml(exports / "HR" / "1.zip", 1, "HR", {"1": "older content"})
    _xml(exports / "IT" / "1.zip", 1, "IT", {"1": "new"})
    _broken(exports / "HR" / "0.zip", 2)

    fetcher = _fetch(exports, db, _snapshot())

    assert fetcher.failed_sources == ["HR/0.zip"]
    assert _titles(db) == {"1": "old"}
    assert _titles(db, "IT") == {"1": "new"}


def test_the_run_is_partial_next_to_a_broken_newer_export(
    exports: Path, db: Database, tmp_path: Path
) -> None:
    _xml(exports / "hr-1.zip", 1, "HR", {"1": "old"})
    _broken(exports / "hr-2.zip", 2)
    settings = Settings()
    settings.media.dir = str(tmp_path / "media")

    result = Orchestrator(settings, db, project_root=tmp_path).run(exports_dir=exports)

    assert (result.status, result.pages_ingested) == ("partial", 1)


# --- snapshots ----------------------------------------------------------------------------------


def _directory(exports: Path, name: str, *, manifest: bool) -> None:
    (exports / name).mkdir()
    if manifest:
        (exports / name / "manifest.json").write_text('{"spaces": []}', encoding="utf-8")


@pytest.mark.parametrize("complete", [True, False])
def test_a_newer_snapshot_without_a_manifest_is_reported(
    exports: Path, caplog: pytest.LogCaptureFixture, complete: bool
) -> None:
    _directory(exports, "20251101", manifest=False)  # older: of no interest once there is a newer
    if complete:
        _directory(exports, "20251201", manifest=True)
    _directory(exports, "20251215", manifest=False)
    _directory(exports, "unzipped", manifest=False)

    with caplog.at_level(logging.WARNING, logger="confluence.fetcher.snapshot"):
        snapshot = find_snapshot(exports)

    assert (snapshot is not None) is complete
    (message,) = [r.getMessage() for r in caplog.records]
    assert "20251215" in message
    assert ("20251101" in message) is not complete
    assert "unzipped" not in message.split("not used:")[1]


def test_a_complete_newest_snapshot_is_not_reported(
    exports: Path, caplog: pytest.LogCaptureFixture
) -> None:
    _directory(exports, "20251101", manifest=False)
    _directory(exports, "20251201", manifest=True)
    with caplog.at_level(logging.WARNING, logger="confluence.fetcher.snapshot"):
        find_snapshot(exports)
    assert caplog.records == []
