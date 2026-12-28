"""Tests for the ``ocr`` setup job: read scanned documents or not (issue #472).

uv run pytest tools/tests/test_setup_jobs_ocr.py -q
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

import setup_jobs
from polder_sdk import ocr_choice
from setup_jobs import JobContext, JobError

TOOLS_DIR = Path(__file__).resolve().parent.parent


def _ctx(tmp_path: Path) -> JobContext:
    return JobContext(
        root=tmp_path,
        python=(sys.executable,),
        profiles=lambda: [],
        role=lambda _p: "serving",
        tools_dir=TOOLS_DIR,
    )


@pytest.mark.parametrize(("enabled", "option"), [(True, "--on"), (False, "--off")])
def test_the_job_stores_the_choice_and_restarts_the_agent(tmp_path, enabled, option):
    plan = setup_jobs.plan_job("ocr", {"enabled": enabled}, _ctx(tmp_path))
    (step,) = plan.steps
    assert step.argv == (sys.executable, str(TOOLS_DIR / "setup_jobs.py"), "ocr", option)
    assert plan.restart_services_for == "agents/filesystem/config.yaml"
    assert plan.restart_failed_code == "ocr_restart_failed"
    assert "ocr" not in setup_jobs.INSTALLING_KINDS


@pytest.mark.parametrize(
    "args", [{}, {"enabled": "yes"}, {"enabled": 1}, {"enabled": True, "x": 1}]
)
def test_other_arguments_are_refused(tmp_path, args):
    with pytest.raises(JobError):
        setup_jobs.plan_job("ocr", args, _ctx(tmp_path))


def test_the_step_writes_next_to_the_agent_config_and_leaves_the_config_alone(
    tmp_path, monkeypatch, capsys
):
    config = tmp_path / "agent" / "config.yaml"
    config.parent.mkdir()
    config.write_text("language: en\n", encoding="utf-8")
    monkeypatch.setenv("POLDER_FILESYSTEM_CONFIG", str(config))

    for option, enabled in (("--off", False), ("--on", True)):
        assert setup_jobs.main(["ocr", option]) == 0
        assert json.loads(capsys.readouterr().out)["result"] == {"enabled": enabled}
        assert ocr_choice.read_choice(config.with_name("ocr.json")) is enabled
    assert config.read_text(encoding="utf-8") == "language: en\n"
