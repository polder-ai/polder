"""#437: the shard's modified_at and created_at days are local days, not UTC days."""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import datetime

import pytest

from polder_agent_filesystem.cli.rebuild_index import _iso


@pytest.fixture
def amsterdam(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is not available (Windows)")
    monkeypatch.setenv("TZ", "Europe/Amsterdam")
    time.tzset()
    yield
    monkeypatch.undo()
    time.tzset()


def test_a_file_saved_just_after_new_year_belongs_to_the_new_year(amsterdam: None) -> None:
    ts = datetime(2026, 1, 1, 0, 30).timestamp()  # local 00:30 is 23:30 UTC on 31 December
    assert _iso(ts) == "2026-01-01"


def test_no_time_gives_an_empty_day() -> None:
    assert _iso(None) == ""
    assert _iso(0) == ""


def test_the_day_matches_the_local_clock() -> None:
    ts = time.time()
    assert _iso(ts) == datetime.fromtimestamp(ts).date().isoformat()
