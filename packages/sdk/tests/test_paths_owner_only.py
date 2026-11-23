"""Owner-only folders on Windows (#53): ensure_private_dir sets a protected access list.

No test runs ``icacls`` for real: the Windows path goes through a fake runner or a fake
``restrict_to_owner``. Folders are temporary.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from polder_sdk import paths, runfile

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="access lists are Windows-only")
FAKE_SID = "S-1-5-21-1000-1000-1000-1001"


@pytest.fixture(autouse=True)
def _fresh_record(monkeypatch):
    monkeypatch.setattr(paths, "_UNRESTRICTED", {})


def test_every_folder_it_creates_is_restricted_outermost_first(tmp_path):
    calls: list[Path] = []
    target = tmp_path / "data" / "logs" / "api"

    paths.ensure_private_dir(target, windows=True, restrict=lambda p: calls.append(p) or "")

    assert target.is_dir()
    assert calls == [tmp_path / "data", tmp_path / "data" / "logs", target]


def test_an_existing_folder_is_left_as_it_is(tmp_path):
    calls: list[Path] = []

    paths.ensure_private_dir(tmp_path, windows=True, restrict=lambda p: calls.append(p) or "")

    assert calls == []


def test_without_the_sdk_the_folder_is_reported_not_silently_left_open(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "polder_sdk.runfile", None)

    problem = paths._restrict_to_owner(tmp_path)

    assert "could not make" in problem
    assert "not importable" in problem


@windows_only
def test_a_failure_is_reported_through_private_dir_problems(tmp_path):
    target = tmp_path / "data"

    paths.ensure_private_dir(target, restrict=lambda p: f"could not make {p} private to you")

    assert paths.private_dir_problems(target) == [f"could not make {target} private to you"]
    # The folder pytest made is not one this process failed on (its access list is not read).
    assert paths.private_dir_problems(tmp_path, read_acl=lambda _p: []) == []


@windows_only
def test_the_data_directory_and_its_folders_get_icacls_with_inheritance_removed(
    tmp_path, monkeypatch
):
    seen: list[list[str]] = []
    original = runfile.restrict_to_owner

    def fake_run(argv, **_kwargs):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "", "")

    monkeypatch.setattr(
        runfile,
        "restrict_to_owner",
        lambda path, **kw: original(path, sid=FAKE_SID, run=fake_run, **kw),
    )
    data = tmp_path / "Polder"

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)})

    targets = [Path(argv[1]) for argv in seen]
    assert targets == [data, *(data / name for name in paths.TOP_LEVEL_DIRS)]
    for argv in seen:
        assert argv[0] == runfile.system_icacls()
        assert argv[2:] == [
            "/inheritance:r",
            "/remove:g",
            "*S-1-5-18",
            "*S-1-5-32-544",
            "*S-1-3-4",
            "/grant:r",
            f"*{FAKE_SID}:(OI)(CI)F",
        ]
    # icacls did not really run: only the record of failures is checked here.
    assert paths.private_dir_problems(data, read_acl=lambda _p: []) == []


@windows_only
def test_an_icacls_failure_becomes_a_warning(tmp_path, monkeypatch):
    original = runfile.restrict_to_owner

    def failing_run(argv, **_kwargs):
        return subprocess.CompletedProcess(argv, 5, "", "Access is denied.")

    monkeypatch.setattr(
        runfile,
        "restrict_to_owner",
        lambda path, **kw: original(path, sid=FAKE_SID, run=failing_run, **kw),
    )
    data = tmp_path / "Polder"

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)})

    config = data / paths.CONFIG_DIR_NAME
    assert paths.private_dir_problems(config) == [
        f"could not make {config} private to you (icacls exit code 5)"
    ]


# ---------------------------------------------------------------------------
# private_dir_problems reads the access list on Windows (#52, W1)
# ---------------------------------------------------------------------------


def test_on_windows_an_access_list_open_to_others_is_reported(tmp_path):
    seen: list[Path] = []

    def read_acl(path: Path) -> list[str]:
        seen.append(path)
        return [f"{path} is also open to SYSTEM"]

    problems = paths.private_dir_problems(tmp_path, windows=True, read_acl=read_acl)

    assert problems == [f"{tmp_path} is also open to SYSTEM"]
    assert seen == [tmp_path]


def test_on_windows_a_missing_folder_has_no_problems_and_is_not_read(tmp_path):
    def read_acl(path: Path) -> list[str]:
        raise AssertionError(f"read {path}")

    assert paths.private_dir_problems(tmp_path / "missing", windows=True, read_acl=read_acl) == []


def test_on_windows_a_failed_restriction_is_reported_before_the_access_list(tmp_path):
    target = tmp_path / "data"
    paths.ensure_private_dir(target, windows=True, restrict=lambda p: f"could not make {p} private")

    problems = paths.private_dir_problems(target, windows=True, read_acl=lambda _p: ["other"])

    assert problems == [f"could not make {target} private"]


def test_on_windows_the_access_list_is_read_through_the_sdk(tmp_path, monkeypatch):
    monkeypatch.setattr(runfile, "folder_access_problems", lambda path: [f"{path}: open"])

    assert paths.private_dir_problems(tmp_path, windows=True) == [f"{tmp_path}: open"]


def test_on_windows_without_the_sdk_the_access_list_is_not_read(tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "polder_sdk.runfile", None)

    assert paths.private_dir_problems(tmp_path, windows=True) == []


# ---------------------------------------------------------------------------
# ensure_data_dir repairs Python's default access list, nothing else (#52, W1)
# ---------------------------------------------------------------------------


def _data_folders(data: Path) -> list[Path]:
    return [data, *(data / name for name in paths.TOP_LEVEL_DIRS)]


def _existing_data_dir(tmp_path: Path) -> Path:
    data = tmp_path / "Polder"
    for folder in _data_folders(data):
        folder.mkdir(parents=True)
    return data


def test_on_windows_every_existing_data_folder_is_offered_for_repair(tmp_path):
    data = _existing_data_dir(tmp_path)
    seen: list[Path] = []

    paths.ensure_data_dir(
        {paths.ENV_DATA_DIR: str(data)},
        windows=True,
        repair=lambda p: seen.append(p) or "",
        check=lambda _p: [],
    )

    assert seen == _data_folders(data)


def test_a_folder_created_now_is_not_offered_for_repair(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "_restrict_to_owner", lambda _p: "")
    data = tmp_path / "Polder"
    data.mkdir()
    seen: list[Path] = []

    paths.ensure_data_dir(
        {paths.ENV_DATA_DIR: str(data)},
        windows=True,
        repair=lambda p: seen.append(p) or "",
        check=lambda _p: [],
    )

    assert seen == [data]


def test_a_failed_repair_is_reported(tmp_path):
    data = _existing_data_dir(tmp_path)
    config = data / paths.CONFIG_DIR_NAME

    paths.ensure_data_dir(
        {paths.ENV_DATA_DIR: str(data)},
        windows=True,
        repair=lambda p: f"could not make {p} private to you" if p == config else "",
        check=lambda _p: [],
    )

    no_acl = {"windows": True, "read_acl": lambda _p: []}
    assert paths.private_dir_problems(config, **no_acl) == [
        f"could not make {config} private to you"
    ]
    assert paths.private_dir_problems(data, **no_acl) == []


def test_outside_windows_nothing_is_repaired(tmp_path):
    data = _existing_data_dir(tmp_path)

    def repair(path: Path) -> str:
        raise AssertionError(f"repaired {path}")

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)}, windows=False, repair=repair)


def test_the_repair_goes_through_the_sdk(tmp_path, monkeypatch):
    data = _existing_data_dir(tmp_path)
    seen: list[Path] = []
    monkeypatch.setattr(runfile, "repair_python_default", lambda p: seen.append(p) or "")

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)}, windows=True, check=lambda _p: [])

    assert seen == _data_folders(data)


def test_without_the_sdk_nothing_is_repaired_or_reported(tmp_path, monkeypatch):
    data = _existing_data_dir(tmp_path)
    monkeypatch.setitem(sys.modules, "polder_sdk.runfile", None)

    assert paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)}, windows=True) == data
    assert paths._UNRESTRICTED == {}


# ---------------------------------------------------------------------------
# ... and the folders under config/, such as config/agents/<id>/ from setup (#52, W1)
# ---------------------------------------------------------------------------


def _link_folder(target: Path, link: Path) -> None:
    """A junction on Windows (no privilege needed), a symbolic link elsewhere."""
    if sys.platform == "win32":
        import _winapi

        _winapi.CreateJunction(str(target), str(link))
    else:
        link.symlink_to(target, target_is_directory=True)


def _offered(data: Path, **kwargs) -> list[Path]:
    seen: list[Path] = []
    paths.ensure_data_dir(
        {paths.ENV_DATA_DIR: str(data)},
        windows=True,
        repair=lambda p: seen.append(p) or "",
        **{"check": lambda _p: [], **kwargs},
    )
    return seen


def test_on_windows_the_folders_under_config_are_offered_too_but_no_files(tmp_path):
    data = _existing_data_dir(tmp_path)
    config = data / paths.CONFIG_DIR_NAME
    (config / "agents" / "filesystem").mkdir(parents=True)
    (config / "agents" / "web").mkdir()
    (config / "agents" / "filesystem" / "config.yaml").write_text("x: 1\n", encoding="utf-8")
    (config / "polder.yaml").write_text("x: 1\n", encoding="utf-8")

    seen = _offered(data)

    assert seen == [
        *_data_folders(data),
        config / "agents",
        config / "agents" / "filesystem",
        config / "agents" / "web",
    ]


def test_links_and_junctions_under_config_are_not_followed(tmp_path):
    data = _existing_data_dir(tmp_path)
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    _link_folder(outside, data / paths.CONFIG_DIR_NAME / "linked")

    seen = _offered(data)

    assert seen == _data_folders(data)


def test_a_linked_config_folder_is_not_walked(tmp_path):
    data = tmp_path / "Polder"
    for folder in _data_folders(data):
        if folder.name != paths.CONFIG_DIR_NAME:
            folder.mkdir(parents=True)
    outside = tmp_path / "outside"
    (outside / "inner").mkdir(parents=True)
    _link_folder(outside, data / paths.CONFIG_DIR_NAME)

    seen = _offered(data)

    assert outside / "inner" not in seen
    assert data / paths.CONFIG_DIR_NAME / "inner" not in seen


def test_the_walk_under_config_stops_at_its_depth(tmp_path):
    data = _existing_data_dir(tmp_path)
    config = data / paths.CONFIG_DIR_NAME
    deep = config.joinpath(*(f"d{n}" for n in range(paths.CONFIG_WALK_DEPTH + 2)))
    deep.mkdir(parents=True)

    seen = _offered(data)

    under_config = [p for p in seen if p.is_relative_to(config) and p != config]
    assert len(under_config) == paths.CONFIG_WALK_DEPTH
    assert deep not in seen


def test_the_walk_under_config_stops_at_its_count(tmp_path, monkeypatch):
    monkeypatch.setattr(paths, "CONFIG_WALK_LIMIT", 3)
    data = _existing_data_dir(tmp_path)
    config = data / paths.CONFIG_DIR_NAME
    for name in ("a", "b", "c", "d", "e"):
        (config / name).mkdir()

    seen = _offered(data)

    assert seen[len(_data_folders(data)) :] == [config / "a", config / "b", config / "c"]


def test_a_top_level_folder_that_is_a_link_is_not_repaired(tmp_path):
    data = tmp_path / "Polder"
    for folder in _data_folders(data):
        if folder.name != paths.INDEX_DIR_NAME:
            folder.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    _link_folder(outside, data / paths.INDEX_DIR_NAME)

    seen = _offered(data)

    assert seen == [f for f in _data_folders(data) if f.name != paths.INDEX_DIR_NAME]


@pytest.mark.parametrize("open_folder", ["data", "config"])
def test_the_folders_under_config_wait_until_data_and_config_are_private(tmp_path, open_folder):
    data = _existing_data_dir(tmp_path)
    config = data / paths.CONFIG_DIR_NAME
    (config / "agents" / "filesystem").mkdir(parents=True)
    still_open = data if open_folder == "data" else config
    checked: list[Path] = []

    def check(path: Path) -> list[str]:
        checked.append(path)
        return [f"{path} is also open to Users"] if path == still_open else []

    seen = _offered(data, check=check)

    # An open <data> also holds back its own folders; an open config only the ones below it.
    assert seen == ([data] if open_folder == "data" else _data_folders(data))
    assert still_open in checked


def test_the_folders_under_config_are_walked_once_data_and_config_are_private(tmp_path):
    data = _existing_data_dir(tmp_path)
    config = data / paths.CONFIG_DIR_NAME
    (config / "agents").mkdir()
    checked: list[Path] = []

    seen = _offered(data, check=lambda p: checked.append(p) or [])

    assert checked == [data, config]
    assert seen == [*_data_folders(data), config / "agents"]


def test_on_windows_a_linked_folder_is_checked_where_it_points(tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    link = tmp_path / "index"
    _link_folder(outside, link)
    seen: list[Path] = []

    def read_acl(path: Path) -> list[str]:
        seen.append(path)
        return [f"{path} is also open to Users"]

    problems = paths.private_dir_problems(link, windows=True, read_acl=read_acl)

    assert seen == [outside.resolve()]
    assert problems == [f"{outside.resolve()} is also open to Users"]


def test_the_top_level_folders_wait_until_data_itself_is_private(tmp_path):
    data = _existing_data_dir(tmp_path)
    events: list[str] = []

    def repair(path: Path) -> str:
        events.append(f"repair {path.name}")
        return ""

    def check(path: Path) -> list[str]:
        events.append(f"check {path.name}")
        return [f"{path} is also open to Users"] if path == data else []

    paths.ensure_data_dir({paths.ENV_DATA_DIR: str(data)}, windows=True, repair=repair, check=check)

    assert events == [f"repair {data.name}", f"check {data.name}"]


def test_a_data_folder_that_is_a_link_holds_back_its_folders(tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    data = tmp_path / "Polder"
    _link_folder(outside, data)
    for folder in _data_folders(data)[1:]:
        folder.mkdir()

    seen = _offered(data)

    assert seen == []
