"""The ``uploads:`` configuration section and the follow-up pipeline run (ADR 0020, #251)."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from polder_agent_filesystem.config import Settings, load_config
from polder_agent_filesystem.pipeline.scheduler import PipelineScheduler
from polder_agent_filesystem.storage.database import Database

CONFIG = """
domains:
  fallback_domain: "GENERAL"
  known:
    - key: "GENERAL"
      name: "General"
"""


def _load(tmp_path: Path, extra: str = "") -> Settings:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(CONFIG + extra, encoding="utf-8")
    return load_config(config_path)


def test_without_a_section_the_code_defaults_apply(tmp_path):
    settings = _load(tmp_path)
    assert settings.uploads.subfolder == "Polder uploads"
    assert Path(settings.uploads.dir) == tmp_path / "data" / "uploads"


def test_the_subfolder_is_read_and_backslashes_become_slashes(tmp_path):
    settings = _load(tmp_path, 'uploads:\n  subfolder: "Shared\\\\From chat"\n')
    assert settings.uploads.subfolder == "Shared/From chat"


@pytest.mark.parametrize(
    "value",
    [
        "",
        "/etc",
        "\\\\\\\\server\\\\share",
        "C:/Users",
        "..",
        "a/../../b",
        "a//b",
        "./a",
        "a<b",
        "a?",
        "trailing.",
        "trailing /b",
        "CON",
        "uploads/com1",
        "COM0",
        "uploads/lpt0",
        "LPT\u00b9",
    ],
)
def test_a_subfolder_that_could_leave_the_root_stops_the_process(tmp_path, value):
    with pytest.raises(ValueError, match=r"uploads\.subfolder"):
        _load(tmp_path, f'uploads:\n  subfolder: "{value}"\n')


def test_the_uploads_directory_must_not_lie_in_the_projects_directory(tmp_path):
    with pytest.raises(ValueError, match=r"uploads\.dir"):
        _load(tmp_path, 'uploads:\n  dir: "data/projects/uploads"\n')


@pytest.mark.parametrize("where", ["inside", "contains", "same"])
def test_the_uploads_directory_must_not_overlap_an_enabled_source_root(tmp_path, where):
    root = {"inside": "shared", "contains": "shared/uploads/docs", "same": "shared/uploads"}[where]
    folder = tmp_path / root
    folder.mkdir(parents=True)
    sources = f'sources:\n  roots:\n    - key: "docs"\n      path: "{folder.as_posix()}"\n'
    uploads = f'uploads:\n  dir: "{(tmp_path / "shared" / "uploads").as_posix()}"\n'
    with pytest.raises(ValueError, match=r"uploads\.dir .*source root docs"):
        _load(tmp_path, sources + uploads)


def test_a_disabled_source_root_may_hold_the_uploads_directory(tmp_path):
    (tmp_path / "shared").mkdir()
    sources = (
        f'sources:\n  roots:\n    - key: "docs"\n      path: "{(tmp_path / "shared").as_posix()}"\n'
        "      enabled: false\n"
    )
    uploads = f'uploads:\n  dir: "{(tmp_path / "shared" / "uploads").as_posix()}"\n'
    settings = _load(tmp_path, sources + uploads)
    assert Path(settings.uploads.dir) == tmp_path / "shared" / "uploads"


def test_a_run_requested_during_a_run_follows_it(tmp_path, monkeypatch):
    db = Database(":memory:")
    db.initialize()
    settings = Settings()
    settings.research.auto_rebuild_index_after_pipeline = False
    scheduler = PipelineScheduler(settings, db)
    runs: list[int] = []

    class _Orchestrator:
        def run(self, rebuild_follows: bool = False, retry_failed: bool = False, stop=None):
            runs.append(len(runs) + 1)
            if len(runs) == 1:
                # Two uploads arrive while the first run is going: one follow-up run.
                assert scheduler.request_run() == "follow-up"
                assert scheduler.request_run() == "follow-up"

            class _Result:
                status = "done"

                @staticmethod
                def partition_line() -> str:
                    return ""

            return _Result()

    monkeypatch.setattr(scheduler, "_orchestrator", _Orchestrator())

    async def scenario() -> None:
        assert scheduler.request_run() == "started"
        for _ in range(200):
            await asyncio.sleep(0.01)
            if len(runs) == 2 and not scheduler.is_running:
                break
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
    assert runs == [1, 2]
    assert not scheduler.follow_up_pending
    db.close()
