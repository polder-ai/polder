"""Tests for the Windows Start menu shortcut (#234): `polder shortcut` and its doctor check.

No program is started and no COM object is created: a fake writer records each shortcut and
writes a real ``.lnk`` file (built as in ``test_lnk``), which the launcher then reads back with
:mod:`polder_launcher.lnk`. A temporary folder stands in for ``%APPDATA%``, so the user's real
Start menu is never touched. One test, on Windows only, writes a shortcut through COM.

uv run pytest packages/launcher/tests/test_shortcut.py -q
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import os
import sqlite3
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import cli, doctor, layout, lnk, shortcut
from polder_launcher.layout import Installation, LauncherError

from .test_lnk import build_lnk, network_link_info

REPO = Path(__file__).resolve().parents[3]
PROGRAMS = ("Microsoft", "Windows", "Start Menu", "Programs")


class FakeWriter:
    """Records each shortcut it is asked to write and writes a real ``.lnk`` for it.

    ``saves_as`` makes the file start another target instead (a write that did not take);
    ``error`` makes the write fail. ``network`` writes the target only in network form, as
    ``IShellLinkW`` does for a bundle on a mapped drive or a share.
    """

    def __init__(
        self,
        saves_as: str | None = None,
        error: BaseException | None = None,
        *,
        network: bool = False,
    ) -> None:
        self.calls: list[shortcut.Shortcut] = []
        self.saves_as = saves_as
        self.error = error
        self.network = network

    def __call__(self, made: shortcut.Shortcut) -> None:
        self.calls.append(made)
        if self.error is not None:
            raise self.error
        target = str(made.target) if self.saves_as is None else self.saves_as
        made.path.write_bytes(
            build_lnk(
                None if self.network else target,
                link_info=network_link_info(target, "") if self.network else None,
                working_dir=str(made.working_dir),
                icon_location=None if made.icon is None else str(made.icon),
                description=made.description,
            )
        )


def _never_write(made: shortcut.Shortcut) -> None:
    raise AssertionError(f"nothing may write the shortcut here: {made.path}")


def _bundle(root: Path, appdata: Path, *, icon: bool = True) -> Installation:
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    marker = {
        "version": 1,
        "release": "0.1.0b4",
        "os": sys.platform,
        "arch": "x86_64",
        "runtime": {"python": "runtime/python"},
    }
    (root / "bundle.json").write_text(json.dumps(marker), encoding="utf-8")
    (root / "Polder.cmd").write_text("@echo off\r\n", encoding="utf-8")
    if icon:
        (root / "polder.ico").write_bytes(b"\x00\x00\x01\x00")
    appdata.joinpath(*PROGRAMS).mkdir(parents=True)
    env = {"APPDATA": str(appdata), "SystemRoot": str(appdata.parent / "Windows")}
    return Installation(root=root, env=env)


@pytest.fixture
def bundle(tmp_path) -> Installation:
    return _bundle(tmp_path / "Pölder 'bundle'", tmp_path / "AppData" / "Roaming")


def _link(installation: Installation) -> Path:
    return Path(installation.env["APPDATA"]).joinpath(*PROGRAMS, "Polder.lnk")


def _existing(installation: Installation, target: str | Path) -> bytes:
    """An existing ``Polder.lnk`` that starts ``target``; returns its bytes."""
    data = build_lnk(str(target), working_dir=str(Path(target).parent))
    _link(installation).write_bytes(data)
    return data


def test_the_shortcut_starts_polder_cmd_in_the_bundle_folder_with_its_icon(bundle):
    write = FakeWriter()

    made = shortcut.create(bundle, platform="win32", write=write)

    assert write.calls == [made]
    assert made.path == _link(bundle)
    assert made.target == bundle.root / "Polder.cmd"
    assert made.working_dir == bundle.root
    assert made.icon == bundle.root / "polder.ico"
    assert made.description == "Start Polder"
    assert shortcut.read_target(made.path) == bundle.root / "Polder.cmd", "read back"


def test_writing_and_reading_the_shortcut_start_no_program(bundle, tmp_path, monkeypatch):
    """#453: no hidden PowerShell (or any child process) writes or reads ``Polder.lnk``."""

    def refuse(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"a program was started: {args}")

    monkeypatch.setattr(subprocess, "Popen", refuse)
    monkeypatch.setattr(subprocess, "run", refuse)
    shortcut.create(bundle, platform="win32", write=FakeWriter())
    assert shortcut.remove(bundle, platform="win32") == _link(bundle)
    _existing(bundle, _old_bundle(tmp_path))
    assert shortcut.stale_target(bundle, platform="win32") == tmp_path / "polder-old"
    assert doctor._start_menu(bundle, "win32")[0].level == doctor.WARN


def test_without_an_icon_file_the_shortcut_names_none(tmp_path):
    installation = _bundle(tmp_path / "b", tmp_path / "AppData", icon=False)
    write = FakeWriter()

    shortcut.create(installation, platform="win32", write=write)

    assert write.calls[0].icon is None
    link = lnk.read(_link(installation))
    assert link is not None
    assert link.icon_location is None


LOGO_ID = "0123456789abcdef0123456789abcdef"


def _png(side: int) -> bytes:
    """The header of a square PNG: what the launcher checks (the gateway checked the rest)."""
    body = b"IHDR" + struct.pack(">IIBBBBB", side, side, 8, 6, 0, 0, 0)
    ihdr = struct.pack(">I", 13) + body + struct.pack(">I", zlib.crc32(body))
    iend = struct.pack(">I", 0) + b"IEND" + struct.pack(">I", zlib.crc32(b"IEND"))
    return b"\x89PNG\r\n\x1a\n" + ihdr + iend


def _with_logo(installation: Installation, data_dir: Path, *, valid: bool = True) -> Installation:
    """The bundle with a data directory where the gateway stored an uploaded logo."""
    (data_dir / "db").mkdir(parents=True)
    with contextlib.closing(sqlite3.connect(data_dir / "db" / "threads.db")) as conn:
        conn.execute("CREATE TABLE app_settings (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("INSERT INTO app_settings VALUES ('branding.logo', ?)", (f'"{LOGO_ID}"',))
        conn.commit()
    folder = data_dir / "branding" / LOGO_ID
    folder.mkdir(parents=True)
    (folder / "favicon-16.png").write_bytes(_png(16 if valid else 32))
    (folder / "favicon-32.png").write_bytes(_png(32))
    (folder / "icon-192.png").write_bytes(_png(192))
    env = {**installation.env, "POLDER_DATA_DIR": str(data_dir)}
    return Installation(root=installation.root, env=env)


def test_the_shortcut_shows_an_uploaded_logo(bundle, tmp_path):
    installation = _with_logo(bundle, tmp_path / "data")
    folder = tmp_path / "data" / "launcher"
    folder.mkdir()
    (folder / f"logo-{'f' * 32}.ico").write_bytes(b"an earlier logo")
    write = FakeWriter()

    made = shortcut.create(installation, platform="win32", write=write)

    icon = folder / f"logo-{LOGO_ID}.ico"
    assert made.icon == icon
    assert write.calls[0].icon == icon
    assert icon.read_bytes()[:4] == b"\x00\x00\x01\x00"
    assert sorted(p.name for p in folder.iterdir()) == [icon.name], "the earlier icon is gone"


def test_a_passing_failure_keeps_the_icon_of_the_current_logo(bundle, tmp_path, monkeypatch):
    installation = _with_logo(bundle, tmp_path / "data")
    write = FakeWriter()
    first = shortcut.create(installation, platform="win32", write=write)
    assert first.icon is not None
    assert first.icon.is_file()
    (tmp_path / "data" / "launcher" / f"logo-{'f' * 32}.ico").write_bytes(b"an earlier logo")
    monkeypatch.setattr(shortcut.logo, "logo_icon", lambda data_dir: None)  # fails this time

    made = shortcut.create(installation, platform="win32", write=write)

    assert made.icon == bundle.root / "polder.ico"
    assert first.icon.is_file(), "the current logo's icon is not deleted"
    assert (first.icon.parent / f"logo-{'f' * 32}.ico").is_file(), "nothing is cleaned up"


def test_a_logo_that_fails_the_check_leaves_polder_ico(bundle, tmp_path):
    installation = _with_logo(bundle, tmp_path / "data", valid=False)
    write = FakeWriter()

    shortcut.create(installation, platform="win32", write=write)

    assert write.calls[0].icon == bundle.root / "polder.ico"


def test_a_failed_write_is_reported(bundle):
    with pytest.raises(LauncherError, match="could not be written: denied"):
        shortcut.create(bundle, platform="win32", write=FakeWriter(error=OSError("denied")))
    failed = LauncherError("the Start menu shortcut could not be written: Save (0x80070005)")
    with pytest.raises(LauncherError, match=r"Save \(0x80070005\)"):
        shortcut.create(bundle, platform="win32", write=FakeWriter(error=failed))


@pytest.mark.parametrize(
    "error",
    [
        pytest.param(ctypes.ArgumentError("argument 2: wrong type"), id="ctypes"),
        pytest.param(ImportError("no COM here"), id="import"),
        pytest.param(RuntimeError(), id="no-message"),
    ],
)
def test_any_failure_of_the_writer_is_a_launcher_error(bundle, error):
    with pytest.raises(LauncherError, match="could not be written: ") as caught:
        shortcut.create(bundle, platform="win32", write=FakeWriter(error=error))

    assert caught.value.__cause__ is error
    assert (str(error) or type(error).__name__) in str(caught.value)


def test_a_writer_that_cannot_be_loaded_is_a_launcher_error(bundle, monkeypatch, capsys):
    def missing() -> shortcut.Writer:
        raise ImportError("the Start menu shortcut is written only on Windows")

    monkeypatch.setattr(shortcut, "windows_writer", missing)

    with pytest.raises(LauncherError, match=r"could not be written: .*only on Windows"):
        shortcut.create(bundle, platform="win32")
    code, _text = _cli(bundle, ["shortcut"], None)

    assert code == cli.EXIT_FAILED
    err = capsys.readouterr().err
    assert "polder: the Start menu shortcut could not be written" in err
    assert "Traceback" not in err


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_only_windows_gets_a_shortcut(bundle, platform):
    with pytest.raises(LauncherError, match="only on Windows"):
        shortcut.create(bundle, platform=platform, write=_never_write)


def test_a_checkout_gets_no_shortcut(tmp_path):
    root = tmp_path / "checkout"
    (root / "tools").mkdir(parents=True)
    installation = Installation(root=root, env={"APPDATA": str(tmp_path)})

    with pytest.raises(LauncherError, match="bundle"):
        shortcut.create(installation, platform="win32", write=_never_write)


def test_remove_deletes_the_shortcut_and_nothing_else(bundle):
    folder = _link(bundle).parent
    (folder / "Other.lnk").write_bytes(b"other")
    shortcut.create(bundle, platform="win32", write=FakeWriter())

    assert shortcut.remove(bundle, platform="win32") == _link(bundle)

    assert sorted(p.name for p in folder.iterdir()) == ["Other.lnk"]
    assert shortcut.remove(bundle, platform="win32") is None


def test_remove_leaves_a_shortcut_that_starts_another_folder(bundle, tmp_path):
    other = tmp_path / "other Polder" / "Polder.cmd"
    _existing(bundle, other)

    with pytest.raises(LauncherError, match="left in place") as caught:
        shortcut.remove(bundle, platform="win32")

    assert str(other) in str(caught.value)
    assert r"run `.\Polder.cmd shortcut` here first" in str(caught.value)
    assert _link(bundle).is_file()


def test_remove_leaves_a_shortcut_it_cannot_read(bundle):
    _link(bundle).write_bytes(b"lnk")

    with pytest.raises(LauncherError, match="could not be read"):
        shortcut.remove(bundle, platform="win32")

    assert _link(bundle).is_file()


def test_remove_ignores_case_in_the_target(bundle):
    target = str(bundle.root / "Polder.cmd")
    if sys.platform == "win32":
        target = target.upper()
    _existing(bundle, target)

    assert shortcut.remove(bundle, platform="win32")
    assert not _link(bundle).exists()


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_remove_runs_only_on_windows(bundle, platform):
    _link(bundle).write_bytes(b"lnk")

    with pytest.raises(LauncherError, match="only on Windows"):
        shortcut.remove(bundle, platform=platform)


def test_remove_runs_only_for_a_bundle(tmp_path):
    root = tmp_path / "checkout"
    (root / "tools").mkdir(parents=True)
    installation = Installation(root=root, env={"APPDATA": str(tmp_path)})

    with pytest.raises(LauncherError, match="bundle"):
        shortcut.remove(installation, platform="win32")


def test_create_fails_when_the_saved_shortcut_starts_something_else(bundle, tmp_path):
    elsewhere = str(tmp_path / "elsewhere" / "Polder.cmd")

    with pytest.raises(LauncherError, match="does not start") as caught:
        shortcut.create(bundle, platform="win32", write=FakeWriter(saves_as=elsewhere))

    assert elsewhere in str(caught.value)


def test_create_fails_when_the_saved_file_is_not_a_shortcut(bundle):
    def garbage(made: shortcut.Shortcut) -> None:
        made.path.write_bytes(b"lnk")

    with pytest.raises(LauncherError, match="nothing that could be read"):
        shortcut.create(bundle, platform="win32", write=garbage)


# ---------------------------------------------------------------------------
# A bundle on a mapped drive or a share: IShellLinkW writes only the network form
# ---------------------------------------------------------------------------


def test_a_shortcut_written_in_network_form_is_accepted(bundle):
    write = FakeWriter(network=True)

    made = shortcut.create(bundle, platform="win32", write=write)

    assert shortcut.read_target(made.path) is None, "no local path to look at"
    assert shortcut.read_started(made.path) == str(bundle.root / "Polder.cmd")
    assert doctor._start_menu(bundle, "win32")[0].level == doctor.OK
    assert shortcut.remove(bundle, platform="win32") == made.path
    assert not made.path.exists()


def test_a_network_form_that_starts_elsewhere_is_left_and_named(bundle):
    elsewhere = r"Z:\Polder\Polder.cmd"  # hygiene: allow
    _link(bundle).write_bytes(build_lnk(None, link_info=network_link_info(elsewhere, "")))

    with pytest.raises(LauncherError, match="left in place") as caught:
        shortcut.remove(bundle, platform="win32")
    (check,) = doctor._start_menu(bundle, "win32")

    assert elsewhere in str(caught.value)
    assert _link(bundle).is_file()
    assert check.level == doctor.WARN
    assert elsewhere in check.text
    with pytest.raises(LauncherError, match="does not start"):
        shortcut.create(bundle, platform="win32", write=FakeWriter(elsewhere, network=True))


@pytest.mark.parametrize("device", [None, "Z:"], ids=["unc-share", "mapped-drive"])
def test_a_network_form_is_never_taken_over_or_probed(bundle, tmp_path, monkeypatch, device):
    share = r"\\host.example.test\share"
    data = build_lnk(None, link_info=network_link_info(share, r"old\Polder.cmd", device=device))
    _link(bundle).write_bytes(data)
    probed: list[str] = []
    real_exists = Path.exists

    def exists(self: Path, *args: Any, **kwargs: Any) -> bool:
        if not str(self).startswith(str(tmp_path)):
            probed.append(str(self))
        return real_exists(self, *args, **kwargs)

    with monkeypatch.context() as during:
        during.setattr(Path, "exists", exists)
        assert shortcut.stale_target(bundle, platform="win32") is None
        assert shortcut.follow(bundle, platform="win32", write=_never_write) is None
    assert probed == []


def test_a_start_menu_folder_on_a_share_is_not_looked_at(bundle, tmp_path, monkeypatch):
    """``APPDATA`` redirected to a UNC share: no shortcut check at a start or in the tray."""
    from polder_launcher import tray

    appdata = r"\\host.example.test\profiles\me\AppData\Roaming"
    redirected = Installation(root=bundle.root, env={**bundle.env, "APPDATA": appdata})
    looked: list[str] = []
    real_is_file = Path.is_file

    def is_file(self: Path) -> bool:
        if "host.example.test" in str(self):
            looked.append(str(self))
        return real_is_file(self)

    with monkeypatch.context() as during:
        during.setattr(Path, "is_file", is_file)
        assert shortcut.stale_target(redirected, platform="win32") is None
        assert not tray.other_folders(redirected, lambda: _NoRegistry(), "win32")
    assert looked == []


class _NoRegistry:
    def get(self) -> str | None:
        return None

    def set(self, command: str) -> None:
        raise AssertionError("nothing may write the Run value here")

    def delete(self) -> None:
        raise AssertionError("nothing may delete the Run value here")


def _cli(installation: Installation, argv: list[str], write: Any) -> tuple[int, str]:
    out: list[str] = []
    ctx = cli.Context(
        load=lambda: installation, out=out.append, platform="win32", write_shortcut=write
    )
    return cli.main(argv, ctx), "\n".join(out)


def test_the_cli_adds_and_removes_the_shortcut(bundle):
    write = FakeWriter()
    code, text = _cli(bundle, ["shortcut"], write)
    assert code == 0
    assert _link(bundle).is_file()
    assert "Start menu" in text
    # Pasted into PowerShell in the bundle folder, a bare Polder.cmd is not found (#393).
    assert r"To remove it: .\Polder.cmd shortcut --remove" in text

    code, text = _cli(bundle, ["shortcut", "--remove"], _never_write)
    assert code == 0
    assert not _link(bundle).exists()
    assert "Removed" in text


def test_the_bundle_entry_passes_shortcut_to_the_launcher():
    script = (REPO / "deploy" / "bundle" / "Polder.cmd").read_text(encoding="utf-8")

    commands = next(line for line in script.splitlines() if line.startswith("for %%c in ("))
    assert " shortcut)" in commands, "without it, `Polder.cmd shortcut` would start Polder"


def test_the_cli_points_a_shortcut_of_another_folder_here(bundle, tmp_path):
    """The explicit `polder shortcut` still rewrites the shortcut for this folder (#453)."""
    _existing(bundle, _old_bundle(tmp_path))
    write = FakeWriter()

    code, _text = _cli(bundle, ["shortcut"], write)

    assert code == 0
    assert len(write.calls) == 1
    assert shortcut.read_target(_link(bundle)) == bundle.root / "Polder.cmd"


def test_doctor_warns_when_the_shortcut_starts_another_folder(bundle, tmp_path):
    moved = tmp_path / "old place" / "Polder.cmd"
    _existing(bundle, moved)

    checks = doctor._start_menu(bundle, "win32")

    (check,) = checks
    assert check.level == doctor.WARN
    assert str(moved) in check.text
    assert r"`.\Polder.cmd shortcut`" in check.fix


def test_doctor_warns_when_the_shortcut_cannot_be_read(bundle):
    _link(bundle).write_bytes(b"lnk")

    (check,) = doctor._start_menu(bundle, "win32")

    assert check.level == doctor.WARN
    assert "could not be read" in check.text


def test_doctor_accepts_a_shortcut_to_this_bundle(bundle):
    _existing(bundle, bundle.root / "Polder.cmd")

    (check,) = doctor._start_menu(bundle, "win32")

    assert check.level == doctor.OK


def test_doctor_says_nothing_without_a_shortcut_or_off_windows(bundle):
    assert doctor._start_menu(bundle, "win32") == []
    _link(bundle).write_bytes(b"lnk")
    assert doctor._start_menu(bundle, "linux") == []


# ---------------------------------------------------------------------------
# A shortcut that still starts an older install folder (#283): found by reading only, and
# pointed here only on the user's choice (#453)
# ---------------------------------------------------------------------------


def _old_bundle(tmp_path: Path, release: str | None = "0.1.0b3", name: str = "polder-old") -> Path:
    """The install folder of another Polder (default: the version before an update); returns
    its ``Polder.cmd``."""
    old = tmp_path / name
    old.mkdir()
    marker: dict[str, Any] = {
        "version": 1,
        "os": sys.platform,
        "arch": "x86_64",
        "runtime": {"python": "runtime/python"},
    }
    if release is not None:
        marker["release"] = release
    (old / "bundle.json").write_text(json.dumps(marker), encoding="utf-8")
    (old / "Polder.cmd").write_text("@echo off\r\n", encoding="utf-8")
    return old / "Polder.cmd"


@pytest.mark.parametrize("gone", [False, True], ids=["old-folder-still-there", "old-folder-gone"])
def test_the_stale_target_is_the_old_install_folder_and_only_read(bundle, tmp_path, gone):
    old = _old_bundle(tmp_path) if not gone else tmp_path / "deleted" / "Polder.cmd"
    before = _existing(bundle, old)

    assert shortcut.stale_target(bundle, platform="win32") == old.parent

    assert _link(bundle).read_bytes() == before, "looking never changes the shortcut"


@pytest.mark.parametrize("gone", [False, True], ids=["old-folder-still-there", "old-folder-gone"])
def test_follow_points_a_shortcut_of_the_old_install_folder_here(bundle, tmp_path, gone):
    old = _old_bundle(tmp_path) if not gone else tmp_path / "deleted" / "Polder.cmd"
    _existing(bundle, old)
    write = FakeWriter()

    assert shortcut.follow(bundle, platform="win32", write=write) == old.parent

    (written,) = write.calls
    assert written.path == _link(bundle)
    assert written.target == bundle.root / "Polder.cmd"
    assert written.working_dir == bundle.root
    assert shortcut.stale_target(bundle, platform="win32") is None, "nothing more to do"


def test_follow_never_makes_a_shortcut(bundle):
    assert shortcut.stale_target(bundle, platform="win32") is None
    assert shortcut.follow(bundle, platform="win32", write=_never_write) is None
    assert not _link(bundle).exists()


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("{here}", id="this-folder"),
        pytest.param("{other}/notepad.exe", id="not-polder-cmd"),
        pytest.param("{plain}/Polder.cmd", id="folder-without-bundle-json"),
        pytest.param("{broken}/Polder.cmd", id="folder-with-a-marker-that-cannot-be-used"),
        pytest.param("{same}/Polder.cmd", id="live-install-of-the-same-release"),
        pytest.param("{newer}/Polder.cmd", id="live-install-of-a-newer-release"),
        pytest.param("{unreleased}/Polder.cmd", id="live-install-without-a-release"),
        pytest.param("{odd}/Polder.cmd", id="live-install-with-an-odd-release"),
        pytest.param("Polder.cmd", id="relative"),
    ],
)
def test_a_shortcut_that_does_not_start_another_polder_is_not_taken_over(bundle, tmp_path, target):
    other = _old_bundle(tmp_path).parent
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "Polder.cmd").write_text("@echo off\r\n", encoding="utf-8")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "bundle.json").write_text("{}", encoding="utf-8")
    (broken / "Polder.cmd").write_text("@echo off\r\n", encoding="utf-8")
    value = target.format(
        here=bundle.root / "Polder.cmd",
        other=other,
        plain=plain,
        broken=broken,
        same=_old_bundle(tmp_path, "0.1.0b4", "same").parent,
        newer=_old_bundle(tmp_path, "0.1.0-rc.1", "newer").parent,
        unreleased=_old_bundle(tmp_path, None, "unreleased").parent,
        odd=_old_bundle(tmp_path, "nightly", "odd").parent,
    )
    _existing(bundle, str(Path(value)))

    assert shortcut.stale_target(bundle, platform="win32") is None
    assert shortcut.follow(bundle, platform="win32", write=_never_write) is None


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("//host.example.test/share/polder/Polder.cmd", id="unc-slashes"),
        pytest.param(r"\\host.example.test\share\Polder.cmd", id="unc"),
        pytest.param(r"\\?\UNC\host.example.test\share\Polder.cmd", id="unc-long"),
        pytest.param(r"\\.\C:\polder\Polder.cmd", id="device"),  # hygiene: allow
    ],
)
def test_a_network_path_is_left_alone_without_probing_it(bundle, tmp_path, monkeypatch, target):
    probed: list[str] = []
    real_exists = Path.exists
    real_detect = layout.detect_bundle

    def exists(self: Path, *args: Any, **kwargs: Any) -> bool:
        if not str(self).startswith(str(tmp_path)):
            probed.append(str(self))
        return real_exists(self, *args, **kwargs)

    def detect(root: Path, **kwargs: Any) -> Any:
        if not str(root).startswith(str(tmp_path)):
            probed.append(str(root))
        return real_detect(root, **kwargs)

    _link(bundle).write_bytes(build_lnk(target))
    with monkeypatch.context() as during:  # undone before pytest's own clean-up looks around
        during.setattr(Path, "exists", exists)
        during.setattr(layout, "detect_bundle", detect)
        assert shortcut.stale_target(bundle, platform="win32") is None
        assert shortcut.follow(bundle, platform="win32", write=_never_write) is None
    assert probed == []


def test_two_live_installs_do_not_take_the_shortcut_back_and_forth(tmp_path):
    older = _bundle(tmp_path / "older", tmp_path / "AppData" / "Roaming")
    newer = _old_bundle(tmp_path, "0.1.0-rc.1", "newer").parent
    _existing(older, newer / "Polder.cmd")

    assert shortcut.follow(older, platform="win32", write=_never_write) is None, (
        "an older one never takes back"
    )

    new = _bundle(tmp_path / "new", tmp_path / "AppData2" / "Roaming")
    (new.root / "bundle.json").write_text(
        (newer / "bundle.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    _existing(new, older.root / "Polder.cmd")
    write = FakeWriter()
    assert shortcut.follow(new, platform="win32", write=write) == older.root, (
        "a newer one takes over"
    )


def test_a_shortcut_that_cannot_be_read_is_not_taken_over(bundle):
    _link(bundle).write_bytes(b"lnk")

    assert shortcut.stale_target(bundle, platform="win32") is None
    assert shortcut.follow(bundle, platform="win32", write=_never_write) is None


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_a_shortcut_is_taken_over_only_on_windows(bundle, tmp_path, platform):
    _existing(bundle, _old_bundle(tmp_path))

    assert shortcut.stale_target(bundle, platform=platform) is None
    assert shortcut.follow(bundle, platform=platform, write=_never_write) is None


def test_a_shortcut_is_taken_over_only_for_a_bundle(tmp_path):
    root = tmp_path / "checkout"
    (root / "tools").mkdir(parents=True)
    appdata = tmp_path / "AppData"
    appdata.joinpath(*PROGRAMS).mkdir(parents=True)
    installation = Installation(root=root, env={"APPDATA": str(appdata)})
    _existing(installation, _old_bundle(tmp_path))

    assert shortcut.stale_target(installation, platform="win32") is None
    assert shortcut.follow(installation, platform="win32", write=_never_write) is None


def _start_while_running(installation: Installation, *extra: str) -> tuple[int, list[str]]:
    """``polder start`` on Windows while Polder runs: only what follows a start runs."""
    from .test_cli import FakeSupervisor
    from .test_tray_macos import FakePopen as StartPopen

    out: list[str] = []
    supervisor = FakeSupervisor(installation.run_file)
    try:
        ctx = cli.Context(
            load=lambda: installation,
            popen=StartPopen(),
            out=out.append,
            platform="win32",
            write_shortcut=_never_write,
        )
        code = cli.main(["start", "--no-browser", *extra], ctx)
    finally:
        supervisor.close()
    return code, out


def test_a_windows_start_names_the_old_folder_and_leaves_the_shortcut(bundle, tmp_path):
    """#453: a start only reads the shortcut; it says what to choose to point it here."""
    old = _old_bundle(tmp_path)
    before = _existing(bundle, old)

    code, out = _start_while_running(bundle)

    assert code == cli.EXIT_OK
    assert _link(bundle).read_bytes() == before, "the start did not touch the shortcut"
    note = next(line for line in out if line.startswith("Note: the Start menu shortcut"))
    assert f"still starts Polder from {old.parent}." in note
    assert '"Use this folder for the shortcut and autostart"' in note
    assert r"`.\Polder.cmd shortcut`" in note
    assert "--autostart" not in note, "the autostart is not stale here"
    icon = "The Polder icon is in the notification area of the taskbar."
    assert out.index(icon) < out.index(note)


def test_without_the_icon_the_note_gives_the_commands_first(bundle, tmp_path):
    old = _old_bundle(tmp_path)
    _existing(bundle, old)

    code, out = _start_while_running(bundle, "--no-tray")

    assert code == cli.EXIT_OK
    note = next(line for line in out if line.startswith("Note: the Start menu shortcut"))
    assert r"To use this folder, run `.\Polder.cmd shortcut`, or run `.\Polder.cmd tray` " in note
    assert note.endswith(
        'to show the Polder icon and choose "Use this folder for the shortcut and autostart" '
        "in its menu."
    )
    assert "notification area" not in "\n".join(out), "no icon was started"


def test_a_windows_start_says_nothing_when_the_shortcut_starts_this_folder(bundle):
    _existing(bundle, bundle.root / "Polder.cmd")

    code, out = _start_while_running(bundle)

    assert code == cli.EXIT_OK
    assert not any(line.startswith("Note:") for line in out)


def test_a_shortcut_that_cannot_be_read_never_fails_the_start(bundle):
    _link(bundle).write_bytes(b"lnk")

    code, out = _start_while_running(bundle)

    assert code == cli.EXIT_OK
    assert not any(line.startswith("Note:") for line in out)


@pytest.mark.parametrize(
    ("path", "local"),
    [
        (r"C:\Users\me\Polder.cmd", True),  # hygiene: allow
        ("d:/Polder/Polder.cmd", True),
        ("/srv/polder/Polder.cmd", True),
        (r"\\host.example.test\share\Polder.cmd", False),
        ("//host.example.test/share/Polder.cmd", False),
        (r"\\?\UNC\host.example.test\share\Polder.cmd", False),
        (r"\\?\C:\Polder\Polder.cmd", False),  # hygiene: allow
        (r"\\.\C:\Polder\Polder.cmd", False),  # hygiene: allow
    ],
)
def test_only_a_lettered_drive_is_local(path, local):
    assert layout.is_local_drive(path) is local


# ---------------------------------------------------------------------------
# The COM writer, on Windows only (#453)
# ---------------------------------------------------------------------------


def _same_file(a: str | Path | None, b: Path) -> bool:
    return a is not None and os.path.normcase(str(Path(a).resolve())) == os.path.normcase(
        str(b.resolve())
    )


@pytest.mark.skipif(sys.platform != "win32", reason="IShellLinkW exists only on Windows")
@pytest.mark.parametrize(
    "name",
    [
        pytest.param("Pölder 'bundle'", id="ansi-code-page"),
        # No ANSI code page holds Han, Hangul, and Devanagari together, so the Shell writes
        # the Unicode LinkInfo fields, which lnk then reads.
        pytest.param("Polder 文書 바탕 पोल्डर", id="unicode-only"),
    ],
)
def test_the_com_writer_writes_a_shortcut_that_lnk_reads_back(tmp_path, name):
    from polder_launcher import shortcut_win32

    folder = tmp_path / name
    folder.mkdir()
    target = folder / "Polder.cmd"
    target.write_text("@echo off\r\n", encoding="utf-8")
    icon = folder / "polder.ico"
    icon.write_bytes(b"\x00\x00\x01\x00")
    made = shortcut.Shortcut(
        path=tmp_path / "Polder.lnk", target=target, working_dir=folder, icon=icon
    )

    shortcut_win32.write_shortcut(made)

    link = lnk.read(made.path)
    assert link is not None
    assert _same_file(link.target, target)
    assert _same_file(link.working_dir, folder)
    assert link.description == "Start Polder"
    assert link.icon_location is not None
    assert link.icon_location.lower().endswith("polder.ico")
    assert link.icon_index == 0


@pytest.mark.skipif(sys.platform != "win32", reason="IShellLinkW exists only on Windows")
def test_create_writes_and_reads_back_a_real_shortcut_on_windows(bundle):
    made = shortcut.create(bundle, platform="win32")

    assert made.path.is_file()
    assert shortcut.points_here(shortcut.read_target(made.path) or Path(), bundle)
    assert shortcut.remove(bundle, platform="win32") == made.path


# --- codes for the setup wizard (#261) ------------------------------------------------------------


def test_a_failed_write_has_a_code_and_the_reason(bundle):
    with pytest.raises(LauncherError) as caught:
        shortcut.create(bundle, platform="win32", write=FakeWriter(error=OSError("denied")))

    assert caught.value.code == "shortcut_write_failed"
    assert caught.value.params == {"reason": "denied"}


def test_a_shortcut_that_starts_something_else_has_a_code_with_both_places(bundle, tmp_path):
    elsewhere = str(tmp_path / "elsewhere" / "Polder.cmd")

    with pytest.raises(LauncherError) as caught:
        shortcut.create(bundle, platform="win32", write=FakeWriter(saves_as=elsewhere))

    assert caught.value.code == "shortcut_not_pointing_here"
    assert caught.value.params == {
        "target": str(bundle.root / "Polder.cmd"),
        "path": str(_link(bundle)),
    }


def test_a_missing_start_menu_folder_has_a_code_with_its_path(tmp_path):
    root = tmp_path / "bundle"
    installation = _bundle(root, tmp_path / "AppData" / "Roaming")
    folder = _link(installation).parent
    folder.rmdir()

    with pytest.raises(LauncherError) as caught:
        shortcut.create(installation, platform="win32", write=FakeWriter())

    assert caught.value.code == "shortcut_folder_missing"
    assert caught.value.params == {"path": str(folder)}


def test_the_refusals_before_any_write_have_codes(bundle, tmp_path):
    with pytest.raises(LauncherError) as other_os:
        shortcut.create(bundle, platform="linux", write=FakeWriter())
    assert other_os.value.code == "shortcut_windows_only"

    checkout = tmp_path / "checkout"
    (checkout / "tools").mkdir(parents=True)
    with pytest.raises(LauncherError) as not_a_bundle:
        shortcut.create(
            Installation(root=checkout, env={"APPDATA": str(tmp_path)}),
            platform="win32",
            write=FakeWriter(),
        )
    assert not_a_bundle.value.code == "shortcut_not_a_bundle"

    with pytest.raises(LauncherError) as no_appdata:
        shortcut.create(
            Installation(root=bundle.root, env={}), platform="win32", write=FakeWriter()
        )
    assert no_appdata.value.code == "shortcut_no_appdata"


def test_a_launcher_error_without_a_code_has_none():
    error = LauncherError("no installation")

    assert error.code is None
    assert error.params == {}
