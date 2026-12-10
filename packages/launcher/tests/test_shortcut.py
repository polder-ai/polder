"""Tests for the Windows Start menu shortcut (#234): `polder shortcut` and its doctor check.

PowerShell is never started: a fake runner records the call. A temporary folder stands in for
``%APPDATA%``, so the user's real Start menu is never touched.

uv run pytest packages/launcher/tests/test_shortcut.py -q
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import cli, doctor, shortcut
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
    assert "--remove" in text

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
    assert "Polder.cmd shortcut" in check.fix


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
