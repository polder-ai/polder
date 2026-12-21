"""Tests for the LibreOffice setup jobs: ``find-libreoffice`` and ``libreoffice`` (#239).

Offline: ``soffice`` is a shell script the test writes into a temporary folder (POSIX only for
the tests that run it); the filesystem config is a temporary file named by
``POLDER_FILESYSTEM_CONFIG``. The step functions run in this process.

    uv run pytest tools/tests/test_setup_jobs_libreoffice.py -q
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

import pytest

import setup_jobs
from polder_sdk import libreoffice
from setup_jobs import JobContext, JobError

TOOLS_DIR = Path(__file__).resolve().parent.parent
PY = (sys.executable,)
posix_only = pytest.mark.skipif(os.name == "nt", reason="the fake soffice is a shell script")


def _ctx(tmp_path: Path) -> JobContext:
    return JobContext(
        root=tmp_path,
        python=PY,
        profiles=lambda: [],
        role=lambda _p: "serving",
        tools_dir=TOOLS_DIR,
    )


def _soffice(folder: Path, name: str = "soffice") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / name
    program.write_text('#!/bin/sh\necho "LibreOffice 24.8.2.1 480(Build:1)"\n', encoding="utf-8")
    program.chmod(0o755)
    return program


@pytest.fixture
def config(tmp_path, monkeypatch) -> Path:
    path = tmp_path / "agent" / "config.yaml"
    path.parent.mkdir()
    path.write_text("language: en\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_FILESYSTEM_CONFIG", str(path))
    return path


#: A network block that adds nothing: the steps start a fake soffice script (ADR 0022).
PASS_THROUGH = libreoffice.Confinement(True, "test", None, ())


@pytest.fixture(autouse=True)
def _confined(monkeypatch):
    """A working network block, whatever this machine has; tests that need none set their own."""
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: PASS_THROUGH)


def _unconfined(monkeypatch) -> None:
    status = libreoffice.Confinement(False, "none", "Windows offers no way to block it")
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: status)


def _result(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    return [line["result"] for line in lines if "result" in line][-1]


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------


def test_the_kinds_are_known_and_change_no_installation():
    assert {"find-libreoffice", "libreoffice"} <= set(setup_jobs.KINDS)
    assert not {"find-libreoffice", "libreoffice"} & set(setup_jobs.INSTALLING_KINDS)


def test_find_libreoffice_is_a_read_only_step_with_a_time_limit(tmp_path):
    plan = setup_jobs.plan_job("find-libreoffice", {}, _ctx(tmp_path))
    assert plan.restart_services_for is None
    (step,) = plan.steps
    assert step.argv == (*PY, str(TOOLS_DIR / "setup_jobs.py"), "find-libreoffice")
    assert step.timeout_s == setup_jobs.FIND_LIBREOFFICE_TIMEOUT_S


def test_switching_on_plans_one_argument_that_is_the_path_and_restarts_the_agent(tmp_path):
    program = tmp_path / "lo" / "program" / "soffice"
    plan = setup_jobs.plan_job(
        "libreoffice", {"enabled": True, "path": str(program)}, _ctx(tmp_path)
    )
    (step,) = plan.steps
    assert step.argv[-3:] == ("libreoffice", "--on", str(program))
    assert plan.restart_services_for == "agents/filesystem/config.yaml"
    assert "LibreOffice" in plan.restart_failed


def test_switching_off_plans_no_path(tmp_path):
    plan = setup_jobs.plan_job("libreoffice", {"enabled": False}, _ctx(tmp_path))
    assert plan.steps[0].argv[-2:] == ("libreoffice", "--off")


@pytest.mark.parametrize(
    "args",
    [
        {},
        {"enabled": "yes", "path": "/opt/lo/program/soffice"},
        {"enabled": True},
        {"enabled": True, "path": ""},
        {"enabled": True, "path": "soffice"},
        {"enabled": True, "path": "program/soffice"},
        {"enabled": True, "path": "/opt/lo/program/bash"},
        {"enabled": True, "path": "/opt/lo/program/soffice.sh"},
        {"enabled": True, "path": "/opt/lo/program/soffice\n--evil"},
        {"enabled": True, "path": "\\\\files.example.test\\share\\soffice.exe"},
        {"enabled": True, "path": "/opt/lo/soffice", "extra": 1},
        {"enabled": False, "path": "/opt/lo/program/soffice"},
    ],
)
def test_a_request_that_could_run_something_else_is_refused(tmp_path, args):
    with pytest.raises(JobError):
        setup_jobs.plan_job("libreoffice", args, _ctx(tmp_path))


def test_find_libreoffice_takes_no_arguments(tmp_path):
    with pytest.raises(JobError):
        setup_jobs.plan_job("find-libreoffice", {"path": "/x"}, _ctx(tmp_path))


# ---------------------------------------------------------------------------
# The steps
# ---------------------------------------------------------------------------


@posix_only
def test_switching_on_stores_the_validated_program_next_to_the_agent_config(config, capsys):
    program = _soffice(config.parent.parent / "lo")
    assert setup_jobs.main(["libreoffice", "--on", str(program)]) == 0
    result = _result(capsys)
    assert result["enabled"] is True
    assert result["version"] == "24.8.2.1"
    stored = libreoffice.read_choice(config.parent / "libreoffice.json")
    assert stored == libreoffice.Choice(True, os.path.realpath(program), "24.8.2.1")
    assert config.read_text(encoding="utf-8") == "language: en\n"  # config.yaml stays untouched


@posix_only
def test_a_program_that_fails_validation_is_not_stored(config, capsys):
    program = _soffice(config.parent.parent / "lo", "not-soffice")
    assert setup_jobs.main(["libreoffice", "--on", str(program)]) == 1
    assert "must be named" in capsys.readouterr().out
    assert not (config.parent / "libreoffice.json").exists()


def test_a_missing_program_fails_with_a_message(config, capsys):
    missing = config.parent / "soffice"
    assert setup_jobs.main(["libreoffice", "--on", str(missing)]) == 1
    assert "no LibreOffice program" in capsys.readouterr().out


def _error_event(capsys: pytest.CaptureFixture[str]) -> dict[str, Any]:
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    return [line for line in lines if "error" in line][-1]


def test_a_refused_program_names_its_reason_as_a_code(config, capsys):
    """The step's error event carries a code, so the page can say it in its language (#261)."""
    missing = config.parent / "soffice"
    assert setup_jobs.main(["libreoffice", "--on", str(missing)]) == 1
    event = _error_event(capsys)
    assert event["error"] == "no LibreOffice program at that path"
    assert event["code"] == "libreoffice_not_found"
    assert event["params"] == {}


@posix_only
def test_a_refusal_without_a_network_block_names_why_as_a_code(config, capsys, monkeypatch):
    status = libreoffice.Confinement(False, "none", "Windows offers no way", problem_code="windows")
    monkeypatch.setattr(libreoffice, "confinement_status", lambda **_k: status)
    program = _soffice(config.parent.parent / "lo")
    assert setup_jobs.main(["libreoffice", "--on", str(program)]) == 1
    event = _error_event(capsys)
    assert "cannot be switched on" in event["error"]
    assert event["code"] == "libreoffice_unconfined"
    assert event["params"] == {"problem_code": "windows"}


def test_switching_off_stores_off(config, capsys):
    assert setup_jobs.main(["libreoffice", "--off"]) == 0
    assert _result(capsys)["enabled"] is False
    assert libreoffice.read_choice(config.parent / "libreoffice.json") == libreoffice.Choice(False)


def test_find_libreoffice_lists_what_is_found_with_its_version_and_the_choice(
    config, capsys, monkeypatch
):
    broken = config.parent / "broken"
    broken.mkdir()
    program = broken / "soffice"
    program.write_text("#!/bin/sh\necho nothing\n", encoding="utf-8")
    program.chmod(0o755)
    monkeypatch.setattr(libreoffice, "detect", lambda *a, **k: [str(program)])
    libreoffice.disable(config.parent / "libreoffice.json")
    assert setup_jobs.main(["find-libreoffice"]) == 0
    result = _result(capsys)
    if os.name != "nt":
        assert result["installations"] == [
            {
                "path": str(program),
                "version": None,
                "error": "the program did not answer like LibreOffice",
                # The reason as a code, for the page language (#261).
                "error_code": "libreoffice_not_libreoffice",
                "error_params": {},
            }
        ]
    assert result["current"]["enabled"] is False


def test_find_libreoffice_reports_a_damaged_choice_instead_of_failing(config, capsys, monkeypatch):
    monkeypatch.setattr(libreoffice, "detect", lambda *a, **k: [])
    (config.parent / "libreoffice.json").write_text("{", encoding="utf-8")
    assert setup_jobs.main(["find-libreoffice"]) == 0
    result = _result(capsys)
    assert result["installations"] == []
    assert result["current"] is None
    assert "not a valid LibreOffice choice" in result["problem"]
    assert result["problem_code"] == "libreoffice_choice_damaged"
    assert result["problem_params"] == {"path": str(config.parent / "libreoffice.json")}


def test_find_libreoffice_gives_no_problem_code_when_the_choice_reads(config, capsys, monkeypatch):
    monkeypatch.setattr(libreoffice, "detect", lambda *a, **k: [])
    assert setup_jobs.main(["find-libreoffice"]) == 0
    result = _result(capsys)
    assert "problem" not in result
    assert "problem_code" not in result


def test_find_libreoffice_reports_whether_the_network_can_be_blocked(config, capsys, monkeypatch):
    monkeypatch.setattr(libreoffice, "detect", lambda *a, **k: [])
    assert setup_jobs.main(["find-libreoffice"]) == 0
    assert _result(capsys)["confinement"] == {"enforced": True, "method": "test"}
    _unconfined(monkeypatch)
    assert setup_jobs.main(["find-libreoffice"]) == 0
    assert _result(capsys)["confinement"] == {
        "enforced": False,
        "method": "none",
        "problem": "Windows offers no way to block it",
    }


@posix_only
def test_without_a_network_block_nothing_is_started_or_stored(config, capsys, monkeypatch):
    _unconfined(monkeypatch)
    marker = config.parent / "ran"
    program = _soffice(config.parent.parent / "lo")
    program.write_text(
        f'#!/bin/sh\ntouch {marker}\necho "LibreOffice 24.8.2.1 480(Build:1)"\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(libreoffice, "detect", lambda *a, **k: [str(program)])
    assert setup_jobs.main(["find-libreoffice"]) == 0
    (found,) = _result(capsys)["installations"]
    assert found["version"] is None
    assert "cannot block LibreOffice's network access" in found["error"]
    assert setup_jobs.main(["libreoffice", "--on", str(program)]) == 1
    assert "cannot be switched on" in capsys.readouterr().out
    assert not marker.exists()
    assert not (config.parent / "libreoffice.json").exists()


def test_the_choice_does_not_make_the_filesystem_config_look_edited(config, tmp_path):
    """root_state recognizes an untouched config by its bytes: the choice must not touch them."""
    example = (TOOLS_DIR.parent / setup_jobs.FILESYSTEM_EXAMPLE).read_bytes()
    config.write_bytes(example)
    libreoffice.disable(config.parent / "libreoffice.json")
    state, _ = setup_jobs.root_state(config.read_bytes(), example)
    assert state == "sample"
