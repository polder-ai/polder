"""`polder doctor` on an optional service run-all skips because it is not installed (#51).

Polder runs without Ollama: a missing optional program is fine, so the doctor reports it as OK,
says what it is for, and gives no fix.

    uv run pytest packages/launcher/tests/test_doctor_optional.py -q
"""

from __future__ import annotations

import json
import subprocess
from typing import Any

import pytest

from polder_launcher import doctor
from polder_launcher.layout import Installation
from polder_sdk import paths

REASON = "only needed for `classifier.backend: ollama` or vision OCR"


@pytest.fixture
def installation(tmp_path) -> Installation:
    root = tmp_path / "polder"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    (root / ".venv").mkdir()
    data = tmp_path / "data"
    paths.ensure_private_dir(data)  # owner-only, also on Windows (a protected access list)
    return Installation(root=root, env={"POLDER_DATA_DIR": str(data)})


def _preflight(*services: dict[str, Any]):
    report = {
        "profile": "cpu-16gb",
        "gateway_url": "http://127.0.0.1:3000/",
        "services": list(services),
    }

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")

    return run


def _svc(name: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "port": None,
        "skipped": "",
        "skip_kind": "",
        "prereqs": [],
        "busy": False,
        "owner": None,
        **extra,
    }


def _tools(name: str) -> str | None:
    return {"uv": "/usr/bin/uv", "node": "/usr/bin/node", "pnpm": "/usr/bin/pnpm"}.get(name)


def test_a_missing_optional_service_is_ok_and_says_what_it_is_for(installation):
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(
            _svc("ollama", skipped=f"not installed; {REASON}", skip_kind="optional"),
            _svc("api", port=3000),
        ),
        which=_tools,
    )
    lines, _ = doctor.render(checks)

    [check] = [c for c in checks if c.text.startswith("ollama")]
    assert check.level == doctor.OK
    assert check.text == f"ollama: not installed; {REASON}."
    assert check.fix == ""
    [shown] = [i for i, line in enumerate(lines) if "ollama" in line]
    assert "Fix:" not in lines[shown + 1]
    assert "setup.py" not in "\n".join(lines[shown : shown + 2])


def test_an_optional_skip_without_a_reason_is_still_ok(installation):
    # `optional: true` in run-all.yaml sends no reason.
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(_svc("ollama", skipped="not installed", skip_kind="optional")),
        which=_tools,
    )

    [check] = [c for c in checks if c.text.startswith("ollama")]
    assert (check.level, check.text, check.fix) == (doctor.OK, "ollama: not installed.", "")
    assert not [c for c in checks if c.level == doctor.PROBLEM]
