"""Tests for the Windows Start menu shortcut (#234): `polder shortcut` and its doctor check.

PowerShell is never started: a fake runner records the call. A temporary folder stands in for
``%APPDATA%``, so the user's real Start menu is never touched.

uv run pytest packages/launcher/tests/test_shortcut.py -q
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
import struct
import subprocess
import sys
import zlib
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import cli, doctor, layout, shortcut
from polder_launcher.layout import Installation, LauncherError

REPO = Path(__file__).resolve().parents[3]
PROGRAMS = ("Microsoft", "Windows", "Start Menu", "Programs")


class FakePowerShell:
    """Records each call and answers the read script with ``target``.

    The write script creates the file and remembers its target, as a real shortcut would;
    ``saves_as`` makes it remember another target instead (a write that did not take).
    """

    def __init__(self, target: str = "", returncode: int = 0, saves_as: str | None = None) -> None:
        self.calls: list[tuple[list[str], dict[str, str]]] = []
        self.target = target
        self.returncode = returncode
        self.saves_as = saves_as

    def __call__(self, command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        env = kwargs["env"]
        self.calls.append((command, env))
        if self.returncode == 0 and "Save()" in command[-1]:
            Path(env["POLDER_LNK"]).write_bytes(b"lnk")
            self.target = env["POLDER_LNK_TARGET"] if self.saves_as is None else self.saves_as
        return subprocess.CompletedProcess(
            command, self.returncode, stdout=f"{self.target}\r\n", stderr="denied\n"
        )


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


def test_the_shortcut_starts_polder_cmd_in_the_bundle_folder_with_its_icon(bundle):
    run = FakePowerShell()

    made = shortcut.create(bundle, platform="win32", run=run)

    (command, env), (_read, read_env) = run.calls
    assert read_env["POLDER_LNK"] == str(_link(bundle)), "create reads back what it wrote"
    assert command[0] == str(
        Path(bundle.env["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
    )
    assert command[1:4] == ["-NoProfile", "-NonInteractive", "-Command"]
    assert env["POLDER_LNK"] == str(_link(bundle)) == str(made.path)
    assert env["POLDER_LNK_TARGET"] == str(bundle.root / "Polder.cmd")
    assert env["POLDER_LNK_DIR"] == str(bundle.root)
    assert env["POLDER_LNK_ICON"] == str(bundle.root / "polder.ico")
    # Paths reach PowerShell as data, never inside the script: a quote cannot change it.
    assert str(bundle.root) not in command[-1]
    assert "WScript.Shell" in command[-1]


def test_without_an_icon_file_the_shortcut_names_none(tmp_path):
    installation = _bundle(tmp_path / "b", tmp_path / "AppData", icon=False)
    run = FakePowerShell()

    shortcut.create(installation, platform="win32", run=run)

    assert run.calls[0][1]["POLDER_LNK_ICON"] == ""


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
    run = FakePowerShell()

    made = shortcut.create(installation, platform="win32", run=run)

    icon = folder / f"logo-{LOGO_ID}.ico"
    assert made.icon == icon
    assert run.calls[0][1]["POLDER_LNK_ICON"] == str(icon)
    assert icon.read_bytes()[:4] == b"\x00\x00\x01\x00"
    assert sorted(p.name for p in folder.iterdir()) == [icon.name], "the earlier icon is gone"


def test_a_passing_failure_keeps_the_icon_of_the_current_logo(bundle, tmp_path, monkeypatch):
    installation = _with_logo(bundle, tmp_path / "data")
    run = FakePowerShell()
    first = shortcut.create(installation, platform="win32", run=run)
    assert first.icon is not None
    assert first.icon.is_file()
    (tmp_path / "data" / "launcher" / f"logo-{'f' * 32}.ico").write_bytes(b"an earlier logo")
    monkeypatch.setattr(shortcut.logo, "logo_icon", lambda data_dir: None)  # fails this time

    made = shortcut.create(installation, platform="win32", run=run)

    assert made.icon == bundle.root / "polder.ico"
    assert first.icon.is_file(), "the current logo's icon is not deleted"
    assert (first.icon.parent / f"logo-{'f' * 32}.ico").is_file(), "nothing is cleaned up"


def test_a_logo_that_fails_the_check_leaves_polder_ico(bundle, tmp_path):
    installation = _with_logo(bundle, tmp_path / "data", valid=False)
    run = FakePowerShell()

    shortcut.create(installation, platform="win32", run=run)

    assert run.calls[0][1]["POLDER_LNK_ICON"] == str(bundle.root / "polder.ico")


def test_a_failed_powershell_call_is_reported(bundle):
    with pytest.raises(LauncherError, match="could not be written: denied"):
        shortcut.create(bundle, platform="win32", run=FakePowerShell(returncode=1))


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_only_windows_gets_a_shortcut(bundle, platform):
    with pytest.raises(LauncherError, match="only on Windows"):
        shortcut.create(bundle, platform=platform, run=FakePowerShell())


def test_a_checkout_gets_no_shortcut(tmp_path):
    root = tmp_path / "checkout"
    (root / "tools").mkdir(parents=True)
    installation = Installation(root=root, env={"APPDATA": str(tmp_path)})

    with pytest.raises(LauncherError, match="bundle"):
        shortcut.create(installation, platform="win32", run=FakePowerShell())


def test_remove_deletes_the_shortcut_and_nothing_else(bundle):
    folder = _link(bundle).parent
    (folder / "Other.lnk").write_bytes(b"other")
    run = FakePowerShell()
    shortcut.create(bundle, platform="win32", run=run)

    assert shortcut.remove(bundle, platform="win32", run=run) == _link(bundle)

    assert sorted(p.name for p in folder.iterdir()) == ["Other.lnk"]
    assert shortcut.remove(bundle, platform="win32", run=run) is None


def test_remove_leaves_a_shortcut_that_starts_another_folder(bundle, tmp_path):
    _link(bundle).write_bytes(b"lnk")
    other = tmp_path / "other Polder" / "Polder.cmd"

    with pytest.raises(LauncherError, match="left in place") as caught:
        shortcut.remove(bundle, platform="win32", run=FakePowerShell(target=str(other)))

    assert str(other) in str(caught.value)
    assert r"run `.\Polder.cmd shortcut` here first" in str(caught.value)
    assert _link(bundle).is_file()


def test_remove_leaves_a_shortcut_it_cannot_read(bundle):
    _link(bundle).write_bytes(b"lnk")

    with pytest.raises(LauncherError, match="could not be read"):
        shortcut.remove(bundle, platform="win32", run=FakePowerShell(returncode=1))

    assert _link(bundle).is_file()


def test_remove_ignores_case_in_the_target(bundle):
    _link(bundle).write_bytes(b"lnk")
    target = str(bundle.root / "Polder.cmd")
    if sys.platform == "win32":
        target = target.upper()

    assert shortcut.remove(bundle, platform="win32", run=FakePowerShell(target=target))
    assert not _link(bundle).exists()


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_remove_runs_only_on_windows(bundle, platform):
    _link(bundle).write_bytes(b"lnk")

    with pytest.raises(LauncherError, match="only on Windows"):
        shortcut.remove(bundle, platform=platform, run=FakePowerShell())


def test_remove_runs_only_for_a_bundle(tmp_path):
    root = tmp_path / "checkout"
    (root / "tools").mkdir(parents=True)
    installation = Installation(root=root, env={"APPDATA": str(tmp_path)})

    with pytest.raises(LauncherError, match="bundle"):
        shortcut.remove(installation, platform="win32", run=FakePowerShell())


def test_create_fails_when_the_saved_shortcut_starts_something_else(bundle, tmp_path):
    elsewhere = str(tmp_path / "elsewhere" / "Polder.cmd")

    with pytest.raises(LauncherError, match="does not start") as caught:
        shortcut.create(bundle, platform="win32", run=FakePowerShell(saves_as=elsewhere))

    assert elsewhere in str(caught.value)


def test_powershell_does_not_get_the_module_path_of_powershell_7(bundle):
    env = {**bundle.env, "PSModulePath": r"PowerShell\7\Modules", "KEEP": "1"}
    installation = Installation(root=bundle.root, env=env)
    run = FakePowerShell()

    shortcut.create(installation, platform="win32", run=run)

    for _command, call_env in run.calls:
        assert not any(key.upper() == "PSMODULEPATH" for key in call_env)
        assert call_env["KEEP"] == "1"


def _cli(installation: Installation, argv: list[str], run: FakePowerShell) -> tuple[int, str]:
    out: list[str] = []
    ctx = cli.Context(load=lambda: installation, run=run, out=out.append, platform="win32")
    return cli.main(argv, ctx), "\n".join(out)


def test_the_cli_adds_and_removes_the_shortcut(bundle):
    run = FakePowerShell()
    code, text = _cli(bundle, ["shortcut"], run)
    assert code == 0
    assert _link(bundle).is_file()
    assert "Start menu" in text
    # Pasted into PowerShell in the bundle folder, a bare Polder.cmd is not found (#393).
    assert r"To remove it: .\Polder.cmd shortcut --remove" in text

    code, text = _cli(bundle, ["shortcut", "--remove"], run)
    assert code == 0
    assert not _link(bundle).exists()
    assert "Removed" in text


def test_the_bundle_entry_passes_shortcut_to_the_launcher():
    script = (REPO / "deploy" / "bundle" / "Polder.cmd").read_text(encoding="utf-8")

    commands = next(line for line in script.splitlines() if line.startswith("for %%c in ("))
    assert " shortcut)" in commands, "without it, `Polder.cmd shortcut` would start Polder"


def test_doctor_warns_when_the_shortcut_starts_another_folder(bundle, tmp_path):
    _link(bundle).write_bytes(b"lnk")
    moved = tmp_path / "old place" / "Polder.cmd"

    checks = doctor._start_menu(bundle, FakePowerShell(target=str(moved)), "win32")

    (check,) = checks
    assert check.level == doctor.WARN
    assert str(moved) in check.text
    assert r"`.\Polder.cmd shortcut`" in check.fix


def test_doctor_accepts_a_shortcut_to_this_bundle(bundle):
    _link(bundle).write_bytes(b"lnk")
    run = FakePowerShell(target=str(bundle.root / "Polder.cmd"))

    (check,) = doctor._start_menu(bundle, run, "win32")

    assert check.level == doctor.OK
    assert run.calls[0][1]["POLDER_LNK"] == str(_link(bundle))


def test_doctor_says_nothing_without_a_shortcut_or_off_windows(bundle):
    def never(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("PowerShell must not run")

    assert doctor._start_menu(bundle, never, "win32") == []
    _link(bundle).write_bytes(b"lnk")
    assert doctor._start_menu(bundle, never, "linux") == []


# ---------------------------------------------------------------------------
# A start from a new install folder points an existing shortcut at it (#283)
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
def test_follow_points_a_shortcut_of_the_old_install_folder_here(bundle, tmp_path, gone):
    old = _old_bundle(tmp_path) if not gone else tmp_path / "deleted" / "Polder.cmd"
    _link(bundle).write_bytes(b"lnk")
    run = FakePowerShell(target=str(old))

    assert shortcut.follow(bundle, platform="win32", run=run) == old.parent

    written = next(env for command, env in run.calls if "Save()" in command[-1])
    assert written["POLDER_LNK"] == str(_link(bundle))
    assert written["POLDER_LNK_TARGET"] == str(bundle.root / "Polder.cmd")
    assert written["POLDER_LNK_DIR"] == str(bundle.root)


def test_follow_never_makes_a_shortcut(bundle):
    run = FakePowerShell()

    assert shortcut.follow(bundle, platform="win32", run=run) is None

    assert run.calls == [], "without Polder.lnk not even PowerShell runs"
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
def test_follow_leaves_a_shortcut_that_does_not_start_another_polder(bundle, tmp_path, target):
    other = _old_bundle(tmp_path).parent
    plain = tmp_path / "plain"
    plain.mkdir()
    (plain / "Polder.cmd").write_text("@echo off\r\n", encoding="utf-8")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "bundle.json").write_text("{}", encoding="utf-8")
    (broken / "Polder.cmd").write_text("@echo off\r\n", encoding="utf-8")
    _link(bundle).write_bytes(b"lnk")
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
    run = FakePowerShell(target=str(Path(value)))

    assert shortcut.follow(bundle, platform="win32", run=run) is None

    assert not any("Save()" in command[-1] for command, _env in run.calls)


@pytest.mark.parametrize(
    "target",
    [
        pytest.param("//host.example.test/share/polder/Polder.cmd", id="unc-slashes"),
        pytest.param(r"\\host.example.test\share\Polder.cmd", id="unc"),
        pytest.param(r"\\?\UNC\host.example.test\share\Polder.cmd", id="unc-long"),
        pytest.param(r"\\.\C:\polder\Polder.cmd", id="device"),  # hygiene: allow
    ],
)
def test_follow_leaves_a_network_path_alone_without_probing_it(
    bundle, tmp_path, monkeypatch, target
):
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

    _link(bundle).write_bytes(b"lnk")
    run = FakePowerShell(target=target)
    with monkeypatch.context() as during:  # undone before pytest's own clean-up looks around
        during.setattr(Path, "exists", exists)
        during.setattr(layout, "detect_bundle", detect)
        assert shortcut.follow(bundle, platform="win32", run=run) is None
    assert probed == []
    assert not any("Save()" in command[-1] for command, _env in run.calls)


def test_two_live_installs_do_not_take_the_shortcut_back_and_forth(tmp_path):
    older = _bundle(tmp_path / "older", tmp_path / "AppData" / "Roaming")
    newer = _old_bundle(tmp_path, "0.1.0-rc.1", "newer").parent
    _link(older).write_bytes(b"lnk")
    run = FakePowerShell(target=str(newer / "Polder.cmd"))

    assert shortcut.follow(older, platform="win32", run=run) is None, (
        "an older one never takes back"
    )

    new = _bundle(tmp_path / "new", tmp_path / "AppData2" / "Roaming")
    (new.root / "bundle.json").write_text(
        (newer / "bundle.json").read_text(encoding="utf-8"), encoding="utf-8"
    )
    _link(new).write_bytes(b"lnk")
    run = FakePowerShell(target=str(older.root / "Polder.cmd"))
    assert shortcut.follow(new, platform="win32", run=run) == older.root, "a newer one takes over"


def test_follow_leaves_a_shortcut_it_cannot_read(bundle):
    _link(bundle).write_bytes(b"lnk")
    run = FakePowerShell(returncode=1)

    assert shortcut.follow(bundle, platform="win32", run=run) is None
    assert len(run.calls) == 1, "only the read"


@pytest.mark.parametrize("platform", ["darwin", "linux"])
def test_follow_runs_only_on_windows(bundle, tmp_path, platform):
    _link(bundle).write_bytes(b"lnk")
    run = FakePowerShell(target=str(_old_bundle(tmp_path)))

    assert shortcut.follow(bundle, platform=platform, run=run) is None
    assert run.calls == []


def test_follow_runs_only_for_a_bundle(tmp_path):
    root = tmp_path / "checkout"
    (root / "tools").mkdir(parents=True)
    appdata = tmp_path / "AppData"
    appdata.joinpath(*PROGRAMS).mkdir(parents=True)
    installation = Installation(root=root, env={"APPDATA": str(appdata)})
    _link(installation).write_bytes(b"lnk")
    run = FakePowerShell(target=str(_old_bundle(tmp_path)))

    assert shortcut.follow(installation, platform="win32", run=run) is None
    assert run.calls == []


def _start_while_running(installation: Installation, run: Any) -> tuple[int, list[str]]:
    """``polder start`` on Windows while Polder runs: only what follows a start runs."""
    from .test_cli import FakeSupervisor
    from .test_tray_macos import FakePopen as StartPopen

    out: list[str] = []
    supervisor = FakeSupervisor(installation.run_file)
    try:
        ctx = cli.Context(
            load=lambda: installation,
            run=run,
            popen=StartPopen(),
            out=out.append,
            platform="win32",
        )
        code = cli.main(["start", "--no-browser"], ctx)
    finally:
        supervisor.close()
    return code, out


def test_a_windows_start_points_the_old_shortcut_at_this_folder(bundle, tmp_path):
    _link(bundle).write_bytes(b"lnk")
    run = FakePowerShell(target=str(_old_bundle(tmp_path)))

    code, out = _start_while_running(bundle, run)

    assert code == cli.EXIT_OK
    assert run.target == str(bundle.root / "Polder.cmd")
    assert f"The Start menu shortcut now starts Polder from {bundle.root}." in out
    icon = "The Polder icon is in the notification area of the taskbar."
    assert out.index(icon) < out.index(
        f"The Start menu shortcut now starts Polder from {bundle.root}."
    )


def test_a_shortcut_that_cannot_be_rewritten_never_fails_the_start(bundle, tmp_path):
    _link(bundle).write_bytes(b"lnk")
    old = str(_old_bundle(tmp_path))
    run = FakePowerShell(target=old, saves_as=old)  # the write does not take

    code, out = _start_while_running(bundle, run)

    assert code == cli.EXIT_OK
    note = next(line for line in out if line.startswith("Note: the Start menu shortcut"))
    assert r"`.\Polder.cmd shortcut` tries again" in note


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
