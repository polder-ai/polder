"""The setup wizard's Start menu shortcut job (#234): offered and planned only for a Windows bundle.

The job takes no arguments, so nothing from the request reaches the command line; its step runs
the launcher's own shortcut code for this installation. Offline: synthetic folders, the
launcher's ``create`` replaced by a recorder, no COM call and no other program.

    uv run pytest tools/tests/test_setup_jobs_shortcut.py -q
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

import setup_jobs
from polder_launcher import shortcut
from polder_launcher.layout import Installation, LauncherError
from setup_jobs import JobContext, JobError

PY = ("/usr/bin/python3", "-E", "-s")


def _root(tmp_path: Path, *, bundle_os: str | None) -> Path:
    root = tmp_path / "Polder"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    if bundle_os is not None:
        marker = {
            "version": 1,
            "release": "0.1.0b4",
            "os": bundle_os,
            "arch": "x86_64",
            "runtime": {"python": "runtime/python"},
        }
        (root / "bundle.json").write_text(json.dumps(marker), encoding="utf-8")
    return root


def _ctx(root: Path, platform: str) -> JobContext:
    return JobContext(
        root=root,
        python=PY,
        profiles=lambda: [],
        role=lambda profile: "serving",
        platform=platform,
    )


def test_a_windows_bundle_plans_one_step_without_arguments(tmp_path):
    root = _root(tmp_path, bundle_os="win32")
    plan = setup_jobs.plan_job("start-menu-shortcut", {}, _ctx(root, "win32"))
    assert [step.name for step in plan.steps] == ["start-menu-shortcut"]
    (step,) = plan.steps
    assert step.argv == (*PY, str(root / "tools" / "setup_jobs.py"), "start-menu-shortcut")
    assert step.timeout_s == setup_jobs.SHORTCUT_TIMEOUT_S
    assert plan.restart_services_for is None


@pytest.mark.parametrize("args", [{"path": "/elsewhere"}, {"target": "x"}, ["x"]])
def test_the_job_takes_no_arguments(tmp_path, args):
    root = _root(tmp_path, bundle_os="win32")
    with pytest.raises(JobError):
        setup_jobs.plan_job("start-menu-shortcut", args, _ctx(root, "win32"))


@pytest.mark.parametrize(
    ("bundle_os", "platform"),
    [(None, "win32"), ("darwin", "darwin"), ("linux", "linux")],
)
def test_a_checkout_or_another_os_is_refused(tmp_path, bundle_os, platform):
    root = _root(tmp_path, bundle_os=bundle_os)
    with pytest.raises(JobError, match="only for a Polder bundle on Windows"):
        setup_jobs.plan_job("start-menu-shortcut", {}, _ctx(root, platform))


@pytest.mark.parametrize(
    ("bundle_os", "platform", "offered"),
    [("win32", "win32", True), (None, "win32", False), ("darwin", "darwin", False)],
)
def test_the_status_says_whether_the_wizard_may_offer_it(tmp_path, bundle_os, platform, offered):
    root = _root(tmp_path, bundle_os=bundle_os)
    assert setup_jobs.start_menu_offered(root, platform) is offered


def test_the_status_names_it(tmp_path, monkeypatch):
    monkeypatch.setenv("POLDER_DATA_DIR", str(tmp_path / "data"))
    root = _root(tmp_path, bundle_os="win32")
    repo_tools = Path(setup_jobs.__file__).resolve().parent
    status = setup_jobs.setup_status(
        root,
        {"POLDER_DATA_DIR": str(tmp_path / "data")},
        tools_dir=repo_tools,
        platform="win32",
    )
    assert status["start_menu_shortcut"] is True


def test_the_step_writes_the_shortcut_of_this_installation(tmp_path, monkeypatch, capsys):
    root = _root(tmp_path, bundle_os="win32")
    calls: list[tuple[Installation, str]] = []

    def create(
        installation: Installation, *, platform: str, write: Any = None
    ) -> shortcut.Shortcut:
        calls.append((installation, platform))
        return shortcut.Shortcut(
            path=tmp_path / "Polder.lnk",
            target=root / "Polder.cmd",
            working_dir=root,
            icon=root / "polder.ico",
        )

    monkeypatch.setattr(shortcut, "create", create)
    monkeypatch.setattr(setup_jobs, "ROOT", root)
    assert setup_jobs.main(["start-menu-shortcut"]) == 0
    assert [installation.root for installation, _ in calls] == [root]
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line == {"result": {"path": str(tmp_path / "Polder.lnk"), "icon": True}}


def test_a_failed_shortcut_fails_the_step_with_its_reason(tmp_path, monkeypatch, capsys):
    root = _root(tmp_path, bundle_os="win32")

    def create(
        installation: Installation, *, platform: str, write: Any = None
    ) -> shortcut.Shortcut:
        raise LauncherError("the Start menu folder does not exist: X")

    monkeypatch.setattr(shortcut, "create", create)
    monkeypatch.setattr(setup_jobs, "ROOT", root)
    assert setup_jobs.main(["start-menu-shortcut"]) == 1
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line == {"error": "the Start menu folder does not exist: X"}


def test_a_coded_launcher_error_reaches_the_step_with_its_code_and_values(
    tmp_path, monkeypatch, capsys
):
    root = _root(tmp_path, bundle_os="win32")

    def create(
        installation: Installation, *, platform: str, write: Any = None
    ) -> shortcut.Shortcut:
        raise LauncherError(
            "the Start menu folder does not exist: X", "shortcut_folder_missing", path="X"
        )

    monkeypatch.setattr(shortcut, "create", create)
    monkeypatch.setattr(setup_jobs, "ROOT", root)
    assert setup_jobs.main(["start-menu-shortcut"]) == 1
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line == {
        "error": "the Start menu folder does not exist: X",
        "code": "shortcut_folder_missing",
        "params": {"path": "X"},
    }


def test_the_refusal_of_a_checkout_has_a_code(tmp_path):
    root = _root(tmp_path, bundle_os=None)
    with pytest.raises(JobError) as refused:
        setup_jobs.plan_job("start-menu-shortcut", {}, _ctx(root, "win32"))
    assert refused.value.code == "start_menu_not_offered"
