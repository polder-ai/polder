"""Tests for the ``find-packs`` setup job: the model packs the wizard offers to import (#131).

Offline: the install folder, its parent, and the home folder are temporary folders, and every
pack is a few synthetic bytes (the job never opens one).

    uv run pytest tools/tests/test_setup_jobs_find_packs.py -q
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
import yaml

import setup_jobs
from setup_jobs import FindPacksConfig, JobContext, JobError, JobPlan, JobRunner, Step

TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent
PY = (sys.executable,)
SHARE = "\\\\fileserver.example.test\\team\\packs"

PLACES = ["{root}", "{root_parent}", "{home}/Downloads", "{home}/Desktop"]


def _config(**overrides: Any) -> FindPacksConfig:
    raw: dict[str, Any] = {
        "pattern": "polder-models-*.zip",
        "places": PLACES,
        "max_results": 20,
        "max_scanned_per_folder": 5000,
    }
    raw.update(overrides)
    return setup_jobs.parse_find_packs(raw, "test")


@pytest.fixture
def machine(tmp_path: Path) -> dict[str, Path]:
    """An install folder inside an apps folder, and a home folder with Downloads and Desktop."""
    base = tmp_path.resolve()
    folders = {
        "root": base / "apps" / "polder",
        "home": base / "home",
        "downloads": base / "home" / "Downloads",
        "desktop": base / "home" / "Desktop",
    }
    for folder in folders.values():
        folder.mkdir(parents=True, exist_ok=True)
    folders["parent"] = folders["root"].parent
    return folders


def _pack(path: Path, mtime: float = 1_700_000_000.0, size: int = 3) -> Path:
    path.write_bytes(b"x" * size)
    os.utime(path, (mtime, mtime))
    return path


def _find(machine: dict[str, Path], config: FindPacksConfig | None = None, **kw: Any) -> list:
    return setup_jobs.find_packs(
        config or _config(), root=machine["root"], home=machine["home"], **kw
    )


def _names(found: list[dict[str, Any]]) -> list[str]:
    return [Path(pack["path"]).name for pack in found]


# ---------------------------------------------------------------------------
# The job kind
# ---------------------------------------------------------------------------


def test_find_packs_is_a_job_that_installs_nothing():
    assert "find-packs" in setup_jobs.KINDS
    assert "find-packs" not in setup_jobs.INSTALLING_KINDS


def _install(tmp_path: Path, **block: Any) -> JobContext:
    """An installation whose tools/run-all.yaml holds a find_packs block."""
    (tmp_path / "tools").mkdir(exist_ok=True)
    raw = {"setup_jobs": {"find_packs": {**_raw_block(), **block}}}
    (tmp_path / "tools" / "run-all.yaml").write_text(yaml.safe_dump(raw), encoding="utf-8")
    return JobContext(root=tmp_path, python=PY, profiles=lambda: [], role=lambda p: "serving")


def test_find_packs_runs_its_own_step_with_the_configured_time_limit(tmp_path):
    plan = setup_jobs.plan_job("find-packs", {}, _install(tmp_path, timeout_s=7))

    (step,) = plan.steps
    assert step.name == "find-packs"
    assert step.argv == (*PY, str(tmp_path / "tools" / "setup_jobs.py"), "find-packs")
    assert step.timeout_s == 7
    assert step.timeout_error == "the search for model packs did not finish within 7 s"


def test_the_time_limit_defaults_to_twenty_seconds(tmp_path):
    raw = _raw_block()
    del raw["timeout_s"]

    assert setup_jobs.parse_find_packs(raw).timeout_s == 20


def test_planning_refuses_an_installation_without_the_config(tmp_path):
    ctx = JobContext(root=tmp_path, python=PY, profiles=lambda: [], role=lambda p: "serving")

    with pytest.raises((JobError, OSError)):
        setup_jobs.plan_job("find-packs", {}, ctx)


@pytest.mark.parametrize("args", [{"path": "relative"}, {"extra": 1}, []])
def test_find_packs_takes_no_arguments(tmp_path, args):
    ctx = _install(tmp_path)

    with pytest.raises(JobError):
        setup_jobs.plan_job("find-packs", args, ctx)


# ---------------------------------------------------------------------------
# What is found
# ---------------------------------------------------------------------------


def test_the_result_has_exactly_the_contracts_shape(machine):
    pack = _pack(machine["downloads"] / "polder-models-cpu-16gb.zip", 1_700_000_000.0, size=42)

    (entry,) = _find(machine)

    assert entry == {
        "path": str(pack),
        "size": 42,
        "modified": datetime.fromtimestamp(1_700_000_000.0).astimezone().isoformat("T", "seconds"),
        "profile": "cpu-16gb",
    }
    assert datetime.fromisoformat(entry["modified"]).utcoffset() is not None
    assert json.loads(json.dumps(entry)) == entry


def test_every_configured_place_is_searched(machine):
    for key in ("root", "parent", "downloads", "desktop"):
        _pack(machine[key] / f"polder-models-{key}.zip")

    assert sorted(_names(_find(machine))) == sorted(
        f"polder-models-{key}.zip" for key in ("root", "parent", "downloads", "desktop")
    )


@pytest.mark.parametrize(
    "name",
    ["polder-models-cpu-16gb.zip", "polder-models-cpu-16gb.ZIP", "polder-models-x.Zip"],
)
def test_names_that_match(machine, name):
    _pack(machine["downloads"] / name)

    assert _names(_find(machine)) == [name]


@pytest.mark.parametrize(
    "name",
    [
        "polder-models-cpu-16gb.zip.part",
        "polder-models-cpu-16gb.tar.gz",
        "polder-models-cpu-16gb",
        "models-cpu-16gb.zip",
        "Polder-Models-cpu-16gb.zip",
        "my-polder-models-cpu-16gb.zip",
        "polder-models.zip",
    ],
)
def test_names_that_do_not_match(machine, name):
    _pack(machine["downloads"] / name)

    assert _find(machine) == []


def test_only_one_level_deep(machine):
    nested = machine["downloads"] / "packs"
    nested.mkdir()
    _pack(nested / "polder-models-cpu-16gb.zip")

    assert _find(machine) == []


def test_a_folder_named_like_a_pack_is_skipped(machine):
    (machine["downloads"] / "polder-models-cpu-16gb.zip").mkdir()

    assert _find(machine) == []


def test_a_link_is_never_followed(machine, tmp_path):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    target = _pack(elsewhere / "polder-models-cpu-16gb.zip")
    link = machine["downloads"] / "polder-models-cpu-16gb.zip"
    try:
        link.symlink_to(target)
    except (OSError, NotImplementedError):
        pytest.skip("this system cannot create symbolic links")

    assert _find(machine) == []


def test_a_place_on_a_network_share_is_skipped(machine, monkeypatch):
    _pack(machine["downloads"] / "polder-models-cpu-16gb.zip")
    _pack(machine["desktop"] / "polder-models-strix-halo-128gb.zip")
    real = setup_jobs._resolved
    downloads = str(machine["downloads"])

    def resolved(path: Path) -> str:
        return SHARE if str(path).startswith(downloads) else real(path)

    monkeypatch.setattr(setup_jobs, "_resolved", resolved)

    assert _names(_find(machine)) == ["polder-models-strix-halo-128gb.zip"]


@pytest.mark.parametrize(
    ("name", "profile"),
    [
        ("polder-models-cpu-16gb.zip", "cpu-16gb"),
        ("polder-models-apple-silicon-36gb.ZIP", "apple-silicon-36gb"),
        ("polder-models-cpu-16gb (1).zip", None),
        ("polder-models-CPU-16GB.zip", None),
        ("polder-models--cpu.zip", None),
        ("polder-models-.zip", None),
        ("polder-models-" + "a" * 65 + ".zip", None),
    ],
)
def test_the_profile_comes_from_the_name(machine, name, profile):
    _pack(machine["downloads"] / name)

    (entry,) = _find(machine)

    assert entry["profile"] == profile


def test_newest_first_and_at_most_max_results(machine):
    for index in range(25):
        _pack(machine["downloads"] / f"polder-models-p{index:02d}.zip", 1_700_000_000.0 + index)

    found = _find(machine)

    assert len(found) == 20
    assert _names(found) == [f"polder-models-p{index:02d}.zip" for index in range(24, 4, -1)]


def test_the_limit_comes_from_the_config(machine):
    for index in range(5):
        _pack(machine["downloads"] / f"polder-models-p{index}.zip", 1_700_000_000.0 + index)

    assert _names(_find(machine, _config(max_results=2))) == [
        "polder-models-p4.zip",
        "polder-models-p3.zip",
    ]


def test_a_huge_folder_is_listed_only_up_to_the_scan_limit(machine, monkeypatch):
    for index in range(30):
        (machine["downloads"] / f"other-{index:02d}.txt").write_bytes(b"")
    _pack(machine["downloads"] / "polder-models-cpu-16gb.zip")
    real = os.scandir
    read: list[str] = []

    @contextlib.contextmanager
    def by_name(path: Any) -> Iterator[Iterator[Any]]:
        # The listing order is the file system's; by name, the pack comes last.
        with real(path) as entries:
            ordered = sorted(entries, key=lambda entry: entry.name)
        yield (read.append(entry.name) or entry for entry in ordered)

    monkeypatch.setattr(os, "scandir", by_name)

    assert _names(_find(machine, _config(max_scanned_per_folder=31))) == [
        "polder-models-cpu-16gb.zip"
    ]
    read.clear()
    assert _find(machine, _config(max_scanned_per_folder=5)) == []
    # Downloads: five entries, and the sixth it stops at; never the pack.
    assert [name for name in read if name.startswith("other-")] == [
        f"other-{index:02d}.txt" for index in range(6)
    ]


def test_a_pack_reached_through_two_places_is_listed_once(machine):
    # The install folder unpacked into Downloads: {root_parent} is {home}/Downloads.
    root = machine["downloads"] / "polder"
    root.mkdir()
    _pack(machine["downloads"] / "polder-models-cpu-16gb.zip")

    found = setup_jobs.find_packs(_config(), root=root, home=machine["home"])

    assert _names(found) == ["polder-models-cpu-16gb.zip"]


def test_missing_folders_are_skipped(machine, tmp_path):
    found = setup_jobs.find_packs(
        _config(), root=tmp_path / "gone" / "polder", home=tmp_path / "no-home"
    )

    assert found == []


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads anything")
def test_an_unreadable_folder_is_skipped(machine):
    _pack(machine["downloads"] / "polder-models-cpu-16gb.zip")
    _pack(machine["desktop"] / "polder-models-strix-halo-128gb.zip")
    machine["downloads"].chmod(0)
    try:
        found = _find(machine)
    finally:
        machine["downloads"].chmod(0o700)

    assert _names(found) == ["polder-models-strix-halo-128gb.zip"]


def test_a_place_counts_only_on_its_os(machine, tmp_path):
    shared = tmp_path / "Shared"
    shared.mkdir()
    _pack(shared / "polder-models-cpu-16gb.zip")
    config = _config(places=[{"path": str(shared), "os": "darwin"}])

    assert _names(_find(machine, config, platform="darwin")) == ["polder-models-cpu-16gb.zip"]
    assert _find(machine, config, platform="linux") == []


def test_without_a_home_folder_its_places_are_left_out(machine):
    _pack(machine["downloads"] / "polder-models-cpu-16gb.zip")
    _pack(machine["root"] / "polder-models-strix-halo-128gb.zip")

    found = setup_jobs.find_packs(_config(), root=machine["root"], home=None)

    assert _names(found) == ["polder-models-strix-halo-128gb.zip"]


@pytest.mark.skipif(not hasattr(os, "getuid"), reason="POSIX file owners")
def test_a_file_of_another_user_is_skipped(machine, monkeypatch):
    _pack(machine["downloads"] / "polder-models-cpu-16gb.zip")
    assert _names(_find(machine)) == ["polder-models-cpu-16gb.zip"]

    monkeypatch.setattr(os, "getuid", lambda: os.stat(machine["downloads"]).st_uid + 1)

    assert _find(machine) == []


def test_a_future_time_sorts_as_now_and_is_reported_as_it_is(machine, monkeypatch):
    now = 1_800_000_000.0
    future = now + 10_000_000
    monkeypatch.setattr(setup_jobs.time, "time", lambda: now)
    _pack(machine["downloads"] / "polder-models-a-recent.zip", now - 1)
    _pack(machine["downloads"] / "polder-models-b-today.zip", now)
    _pack(machine["downloads"] / "polder-models-z-planted.zip", future)

    found = _find(machine)

    # The planted pack ties with now (then by path), ahead only of the older pack.
    assert _names(found) == [
        "polder-models-b-today.zip",
        "polder-models-z-planted.zip",
        "polder-models-a-recent.zip",
    ]
    assert found[1]["modified"] == (
        datetime.fromtimestamp(future).astimezone().isoformat(timespec="seconds")
    )


def test_a_path_longer_than_the_import_takes_is_left_out(machine, monkeypatch):
    short = _pack(machine["downloads"] / "polder-models-a.zip")
    _pack(machine["downloads"] / "polder-models-a-much-longer-name.zip")
    monkeypatch.setattr(setup_jobs, "MAX_PATH_CHARS", len(str(short)) + 5)

    assert _names(_find(machine)) == ["polder-models-a.zip"]


# ---------------------------------------------------------------------------
# The time limit (the job runner)
# ---------------------------------------------------------------------------


def test_a_step_past_its_time_limit_is_killed_and_the_job_fails(tmp_path):
    marker = tmp_path / "finished"
    slow = tmp_path / "slow.py"
    slow.write_text(
        f"import time\ntime.sleep(30)\nopen({str(marker)!r}, 'w').close()\n", encoding="utf-8"
    )
    step = Step(
        "find-packs",
        (*PY, str(slow)),
        timeout_s=0.5,
        timeout_error="the search for model packs did not finish within 0.5 s",
    )
    runner = JobRunner(
        lambda kind, args: JobPlan(kind, (step,)),
        cwd=tmp_path,
        new_group=True,
        log=lambda line: None,
    )
    started = time.monotonic()

    status, body = runner.submit("find-packs", {})
    assert status == 202
    job = _wait(runner, body["id"])

    assert time.monotonic() - started < 15
    assert job["state"] == "failed"
    assert job["error"] == "the search for model packs did not finish within 0.5 s"
    # The reason as a code for the page language (#261), with the limit.
    assert (job["error_code"], job["error_params"]) == ("timed_out", {"seconds": 0.5})
    assert job["result"] is None
    assert not marker.exists()


def test_a_step_within_its_time_limit_succeeds(tmp_path):
    quick = tmp_path / "quick.py"
    quick.write_text('print(\'{"result": {"packs": []}}\')\n', encoding="utf-8")
    step = Step("find-packs", (*PY, str(quick)), timeout_s=30, timeout_error="too slow")
    runner = JobRunner(
        lambda kind, args: JobPlan(kind, (step,)),
        cwd=tmp_path,
        new_group=True,
        log=lambda line: None,
    )

    job = _wait(runner, runner.submit("find-packs", {})[1]["id"])

    assert (job["state"], job["result"], job["error"]) == ("succeeded", {"packs": []}, None)


def _wait(runner: JobRunner, job_id: str, timeout_s: float = 30.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout_s
    while True:
        status, job = runner.get(job_id)
        assert status == 200
        if job["state"] != "running":
            return job
        if time.monotonic() > deadline:
            raise AssertionError(f"job {job_id} still runs: {job}")
        time.sleep(0.05)


# ---------------------------------------------------------------------------
# The configuration
# ---------------------------------------------------------------------------


def test_the_shipped_config_names_the_agreed_places(tmp_path):
    config = setup_jobs.load_find_packs(REPO_ROOT)
    root, home = tmp_path / "apps" / "polder", tmp_path / "home"

    assert (config.prefix, config.suffix) == ("polder-models-", ".zip")
    assert (config.max_results, config.max_scanned_per_folder) == (20, 5000)
    assert config.timeout_s == 20
    expected = [root, root.parent, home / "Downloads", home / "Desktop"]
    for platform in ("darwin", "linux", "win32"):
        # No folder other users can write to (/Users/Shared): they could plant a pack.
        assert setup_jobs.pack_folders(config, root=root, home=home, platform=platform) == (
            expected
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"pattern": "polder-models.zip"},
        {"pattern": "polder-*-models-*.zip"},
        {"pattern": "polder-models-*.tar"},
        {"pattern": "polder-models.z*ip"},
        {"pattern": "packs/polder-models-*.zip"},
        {"pattern": "polder-models-?*.zip"},
        {"places": "{home}/Downloads"},
        {"places": ["{data}/packs"]},
        {"places": [{"path": "{home}", "when": "darwin"}]},
        {"places": [{"path": "", "os": "darwin"}]},
        {"places": [{"path": "/x", "os": 7}]},
        {"max_results": 0},
        {"max_results": 101},
        {"max_results": True},
        {"max_scanned_per_folder": "5000"},
        {"timeout_s": 0},
        {"timeout_s": 301},
        {"timeout_s": "20"},
        {"timeout_s": True},
        {"extra": 1},
    ],
)
def test_an_invalid_config_is_refused(overrides):
    with pytest.raises(JobError):
        _config(**overrides)


def test_a_config_without_the_block_is_an_error(tmp_path):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "run-all.yaml").write_text("services: {}\n", encoding="utf-8")

    with pytest.raises(JobError, match=r"setup_jobs\.find_packs"):
        setup_jobs.load_find_packs(tmp_path)


# ---------------------------------------------------------------------------
# The step: python tools/setup_jobs.py find-packs
# ---------------------------------------------------------------------------


def test_the_step_emits_the_packs_as_its_result(machine, monkeypatch, capsys):
    tools = machine["root"] / "tools"
    tools.mkdir()
    block = {"setup_jobs": {"find_packs": {**_raw_block(), "places": ["{home}/Downloads"]}}}
    (tools / "run-all.yaml").write_text(yaml.safe_dump(block), encoding="utf-8")
    pack = _pack(machine["downloads"] / "polder-models-cpu-16gb.zip")
    monkeypatch.setattr(setup_jobs, "ROOT", machine["root"])
    monkeypatch.setenv("HOME", str(machine["home"]))
    monkeypatch.setenv("USERPROFILE", str(machine["home"]))

    assert setup_jobs.main(["find-packs"]) == 0

    lines = capsys.readouterr().out.strip().splitlines()
    assert len(lines) == 1
    result = json.loads(lines[0])["result"]
    assert list(result) == ["packs"]
    assert [entry["path"] for entry in result["packs"]] == [str(pack)]


def test_the_step_reports_a_broken_config_as_its_error(tmp_path, monkeypatch, capsys):
    (tmp_path / "tools").mkdir()
    (tmp_path / "tools" / "run-all.yaml").write_text("setup_jobs: [\n", encoding="utf-8")
    monkeypatch.setattr(setup_jobs, "ROOT", tmp_path)

    assert setup_jobs.main(["find-packs"]) == 1

    assert "not valid YAML" in json.loads(capsys.readouterr().out.strip())["error"]


def _raw_block() -> dict[str, Any]:
    return {
        "pattern": "polder-models-*.zip",
        "places": PLACES,
        "max_results": 20,
        "max_scanned_per_folder": 5000,
        "timeout_s": 20,
    }
