"""Tests for `polder start` on a fresh install: setup mode and the wizard's sign-in link (#48).

Nothing is started: run-all's preflight, the admin-link tool, and the detached start are fakes,
and the run file and state file live in a temporary data directory.

    uv run pytest packages/launcher/tests/test_cli_setup.py -q
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path
from typing import Any

import pytest

from control_channel import ControlChannel
from polder_launcher import cli, runall
from polder_launcher.cli import Context
from polder_launcher.layout import Installation
from polder_sdk.runfile import RunInfo, write_run_file

GATEWAY = "http://127.0.0.1:3000/"
CLAIM = f"{GATEWAY}admin/claim?code=v1.1700000000.bm9uY2U.c2lnbmF0dXJl"


@pytest.fixture
def installation(tmp_path) -> Installation:
    root = tmp_path / "polder"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    (root / runall.ADMIN_URL_TOOL).write_text("# stub\n", encoding="utf-8")
    return Installation(root=root, env={"POLDER_DATA_DIR": str(tmp_path / "data")})


def _record(installation: Installation) -> None:
    state = installation.state_file
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"profile": {"id": "cpu-16gb"}}), encoding="utf-8")


class Recorder:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.opened: list[str] = []
        self.runs: list[list[str]] = []
        self.spawned: list[list[str]] = []

    @property
    def text(self) -> str:
        return "\n".join(self.lines)


def _context(installation: Installation, recorder: Recorder, claim: str = CLAIM) -> Context:
    def run(cmd, **kwargs):
        recorder.runs.append(cmd)
        if "--preflight" in cmd:
            report = {
                "profile": "",
                "gateway_url": GATEWAY,
                "services": [{"name": "api", "port": 3000, "prereqs": [], "busy": False}],
                "launch_id": True,
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")
        assert str(installation.root / runall.ADMIN_URL_TOOL) in cmd
        return subprocess.CompletedProcess(cmd, 0, stdout=f"{claim}\n", stderr="")

    class Spawned:
        pid = os.getpid()

        def poll(self) -> int | None:
            return None

    def popen(cmd, **kwargs):
        recorder.spawned.append(cmd)
        launch_id = cmd[cmd.index("--launch-id") + 1]
        write_run_file(
            installation.run_file, RunInfo(pid=os.getpid(), port=1, token="t", launch_id=launch_id)
        )
        return Spawned()

    return Context(
        load=lambda: installation,
        run=run,
        popen=popen,
        open_browser=lambda url: recorder.opened.append(url) or True,
        clock=lambda: 0.0,
        sleep=lambda seconds: None,
        out=recorder.lines.append,
    )


@pytest.fixture(autouse=True)
def _gateway_answers(monkeypatch):
    monkeypatch.setattr(cli, "gateway_ready", lambda url: True)


def _profile_args(cmd: list[str]) -> list[str]:
    return cmd[cmd.index("--profile") : cmd.index("--profile") + 2] if "--profile" in cmd else []


def test_the_first_start_runs_setup_mode_and_opens_the_wizard(installation):
    recorder = Recorder()

    assert cli.main(["start"], _context(installation, recorder)) == cli.EXIT_OK

    preflight = next(cmd for cmd in recorder.runs if "--preflight" in cmd)
    assert _profile_args(preflight) == ["--profile", "auto"]
    assert _profile_args(recorder.spawned[0]) == ["--profile", "auto"]
    assert recorder.opened == [f"{CLAIM}&next=/setup"]
    assert "setup" in recorder.text.lower()


def test_a_later_start_opens_the_app_without_the_wizard(installation):
    _record(installation)
    recorder = Recorder()

    assert cli.main(["start"], _context(installation, recorder)) == cli.EXIT_OK

    assert _profile_args(recorder.spawned[0]) == ["--profile", "auto"]
    assert recorder.opened == [CLAIM]


def test_a_machine_profile_is_left_in_charge_but_the_wizard_still_opens(installation):
    installation.env["POLDER_PROFILE"] = "cpu-16gb"
    recorder = Recorder()

    assert cli.main(["start"], _context(installation, recorder)) == cli.EXIT_OK

    assert _profile_args(recorder.spawned[0]) == []
    assert recorder.opened == [f"{CLAIM}&next=/setup"]


def test_an_explicit_profile_is_passed_on(installation):
    recorder = Recorder()

    assert cli.main(["start", "--profile", "cpu-16gb"], _context(installation, recorder)) == 0

    assert _profile_args(recorder.spawned[0]) == ["--profile", "cpu-16gb"]


def test_without_a_sign_in_link_the_plain_address_opens(installation):
    (installation.root / runall.ADMIN_URL_TOOL).unlink()
    recorder = Recorder()

    assert cli.main(["start"], _context(installation, recorder)) == cli.EXIT_OK

    assert recorder.opened == [GATEWAY]


def test_no_browser_opens_nothing_on_the_first_start(installation):
    recorder = Recorder()

    assert cli.main(["start", "--no-browser"], _context(installation, recorder)) == cli.EXIT_OK

    assert recorder.opened == []


class _Running:
    """A supervisor that answers its channel (status only)."""

    def status(self) -> tuple[int, dict[str, Any]]:
        return 200, {"mode": "setup"}

    def stop(self, reason: str) -> tuple[int, dict[str, Any]]:
        return 200, {}

    def index(self, retry_failed: bool = False) -> tuple[int, dict[str, Any]]:
        return 409, {}


def test_a_running_setup_opens_the_wizard_again(installation):
    channel = ControlChannel(_Running())
    channel.start()
    try:
        write_run_file(
            installation.run_file,
            RunInfo(
                pid=os.getpid(),
                port=channel.port,
                token=channel.token,
                gateway_url=GATEWAY,
                detached=True,
            ),
        )
        recorder = Recorder()

        assert cli.main(["start"], _context(installation, recorder)) == cli.EXIT_OK
    finally:
        channel.close()

    assert "Polder already runs" in recorder.text
    assert recorder.opened == [f"{CLAIM}&next=/setup"]
    assert recorder.spawned == []


@pytest.mark.parametrize(
    ("target", "expected"),
    [
        (CLAIM, f"{CLAIM}&next=/setup"),
        (f"{CLAIM}&next=/settings", f"{CLAIM}&next=/settings"),
        (GATEWAY, GATEWAY),
        (f"{GATEWAY}admin/claim", f"{GATEWAY}admin/claim"),
        (f"{GATEWAY}claim#token=x", f"{GATEWAY}claim#token=x"),
    ],
    ids=["claim", "has-next", "plain", "claim-without-code", "other"],
)
def test_only_a_claim_link_gets_the_setup_page(target, expected):
    assert cli.with_setup_next(target) == expected


def test_a_broken_state_file_is_no_first_run(installation):
    state = installation.state_file
    state.parent.mkdir(parents=True, exist_ok=True)
    Path(state).write_text("{broken", encoding="utf-8")

    assert cli.first_run(installation) is False
