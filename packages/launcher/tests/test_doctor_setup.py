"""Tests for `polder doctor`'s setup advice: a bundle points to the browser setup (#48).

In a packaged installation (``bundle.json``) the first start opens the setup wizard, so every
fix that sends a checkout to ``python3 tools/setup.py --profile auto`` names the bundle's
double-click entry instead. A checkout keeps its advice word for word.

uv run pytest packages/launcher/tests/test_doctor_setup.py -q
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from polder_launcher import doctor
from polder_launcher.layout import Installation
from polder_sdk import paths
from polder_sdk.model_fit import DOES_NOT_FIT, FitResult

SETUP_AUTO = "python3 tools/setup.py --profile auto"
IN_BROWSER = "and finish the setup in the browser"


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _installation(root: Path, data: Path, *, bundled: bool) -> Installation:
    _write(root / "tools" / "run-all.py", "# stub\n")
    if bundled:
        marker = {
            "version": 1,
            "release": "0.1.0b1",
            "os": sys.platform,
            "arch": "x86_64",
            "runtime": {
                "python": "runtime/python",
                "node": "runtime/node",
                "llama_cpp": "runtime/llama.cpp",
            },
        }
        _write(root / "bundle.json", json.dumps(marker))
    else:
        (root / ".venv").mkdir(parents=True)
    paths.ensure_private_dir(data)  # owner-only, also on Windows (a protected access list)
    return Installation(root=root, env={"POLDER_DATA_DIR": str(data)})


@pytest.fixture
def bundle(tmp_path) -> Installation:
    return _installation(tmp_path / "Polder", tmp_path / "data", bundled=True)


@pytest.fixture
def checkout(tmp_path, monkeypatch) -> Installation:
    # The advice below is the POSIX wording; the Windows one has its own tests at the end.
    monkeypatch.setattr(doctor, "_is_windows", lambda: False)
    return _installation(tmp_path / "polder", tmp_path / "data", bundled=False)


def _run(*services: dict[str, Any]):
    report = {"profile": None, "gateway_url": "http://127.0.0.1:3000/", "services": list(services)}

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(report), stderr="")

    return run


def _svc(name: str, **extra: Any) -> dict[str, Any]:
    return {
        "name": name,
        "port": 3000,
        "skipped": "",
        "prereqs": [],
        "busy": False,
        "owner": None,
        **extra,
    }


def _checks(installation: Installation, *services: dict[str, Any], detect=None):
    return doctor.run_checks(
        installation, [], run=_run(*services), which=lambda _name: None, detect=detect
    )


def _record_profile(installation: Installation) -> None:
    installation.state_file.write_text(
        json.dumps({"profile": {"id": "cpu-16gb", "chosen": "auto"}}), encoding="utf-8"
    )


def _no_probe():
    raise RuntimeError("no probe in a test")


# --- the entry ----------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("windows", "entry"), [(True, r".\Polder.cmd"), (False, "./Polder.command")]
)
def test_a_bundle_names_its_double_click_entry(bundle, windows, entry):
    assert doctor.bundle_entry(bundle, windows=windows) == entry


def test_a_checkout_has_no_entry(checkout):
    assert doctor.bundle_entry(checkout, windows=True) is None
    assert doctor.bundle_entry(checkout, windows=False) is None


# --- a bundle points to the browser ------------------------------------------------------


def test_no_profile_in_a_bundle_points_to_the_browser_setup(bundle):
    entry = doctor.bundle_entry(bundle)

    [check] = [c for c in _checks(bundle) if "No profile is recorded" in c.text]

    assert check.level == doctor.WARN
    assert check.fix == (
        f"Start Polder with `{entry}` and finish the setup in the browser; it recommends the "
        "profile that fits this hardware."
    )


def test_an_unreadable_profile_in_a_bundle_is_removed_then_set_up_in_the_browser(bundle):
    bundle.state_file.write_text("{not json", encoding="utf-8")
    entry = doctor.bundle_entry(bundle)

    [check] = [c for c in _checks(bundle) if c.level == doctor.PROBLEM and "Remove" in c.fix]

    assert (
        check.fix == f"Remove {bundle.state_file}, then start Polder with `{entry}` {IN_BROWSER}."
    )


def test_a_hardware_warning_in_a_bundle_says_how_to_set_up_again_in_the_browser(bundle):
    _record_profile(bundle)
    entry = doctor.bundle_entry(bundle)

    [check] = [c for c in _checks(bundle, detect=_no_probe) if "could not be checked" in c.text]

    assert check.level == doctor.WARN
    assert check.fix.startswith(f"Stop Polder (`{entry} stop`), remove {bundle.state_file}, ")
    assert IN_BROWSER in check.fix


def test_a_missing_data_dir_in_a_bundle_is_created_by_a_start(bundle):
    data = Path(bundle.env["POLDER_DATA_DIR"])
    data.rmdir()
    entry = doctor.bundle_entry(bundle)

    [check] = [c for c in _checks(bundle) if "does not exist" in c.text]

    assert check.fix == f"Start Polder with `{entry}`; it creates the folder."


def test_a_missing_prerequisite_in_a_bundle_points_to_the_browser_setup(bundle):
    entry = doctor.bundle_entry(bundle)
    service = _svc("inference", prereqs=["model missing (qwen): run the downloader"])

    [check] = [c for c in _checks(bundle, service) if c.text.startswith("inference:")]

    assert check.level == doctor.PROBLEM
    assert check.fix == (
        f"Start Polder with `{entry}` {IN_BROWSER}; if Polder is set up already, install Polder "
        "again."
    )


def test_a_skipped_agent_without_advice_in_a_bundle_points_to_a_start(bundle):
    entry = doctor.bundle_entry(bundle)
    service = _svc("jira-agent", skipped="agents/jira/config.yaml does not exist")

    [check] = [c for c in _checks(bundle, service) if c.text.startswith("jira-agent")]

    assert check.level == doctor.WARN
    assert f"start Polder with `{entry}`" in check.fix
    assert IN_BROWSER in check.fix


def test_no_advice_in_a_bundle_names_the_setup_script(bundle):
    _record_profile(bundle)
    services = (
        _svc("inference", prereqs=["model missing (qwen)"]),
        _svc("jira-agent", skipped="agents/jira/config.yaml does not exist"),
    )

    lines, _code = doctor.render(_checks(bundle, *services, detect=_no_probe))

    assert not [line for line in lines if "setup.py" in line]


# --- a checkout keeps its advice ---------------------------------------------------------


def test_a_checkout_keeps_the_setup_script_advice_word_for_word(checkout):
    services = (
        _svc("inference", prereqs=["model missing (qwen)"]),
        _svc("jira-agent", skipped="agents/jira/config.yaml does not exist"),
    )

    fixes = {c.fix for c in _checks(checkout, *services)}

    assert f"Run `{SETUP_AUTO}` once; it picks the profile that fits this hardware." in fixes
    assert f"Run setup again to install what is missing: `{SETUP_AUTO}`." in fixes
    assert (
        f"Only needed if you use it; the filesystem agent's config is created by `{SETUP_AUTO}`."
        in fixes
    )
    assert not [fix for fix in fixes if IN_BROWSER in fix]


def test_a_checkout_keeps_its_hardware_and_data_dir_advice(checkout):
    _record_profile(checkout)
    data = Path(checkout.env["POLDER_DATA_DIR"])

    fixes = {c.fix for c in _checks(checkout, detect=_no_probe)}
    assert f"Run `{SETUP_AUTO}` to choose a profile for this hardware." in fixes

    checkout.state_file.unlink()
    data.rmdir()
    fixes = {c.fix for c in _checks(checkout)}
    assert f"Run `{SETUP_AUTO}` with POLDER_DATA_DIR set, or create the folder." in fixes


# --- the setup command is the one that runs on this platform (#261) ----------------------------

SETUP_AUTO_WINDOWS = "py -3 tools/setup.py --profile auto"


@pytest.mark.parametrize(("windows", "command"), [(False, SETUP_AUTO), (True, SETUP_AUTO_WINDOWS)])
def test_setup_auto_names_the_command_of_the_platform(windows, command):
    assert doctor.setup_auto(windows) == command


@pytest.mark.parametrize(
    ("windows", "command"),
    [
        (False, "python3 tools/setup.py --profile cpu-16gb"),
        (True, "py -3 tools/setup.py --profile cpu-16gb"),
    ],
)
def test_setup_command_names_the_profile_and_the_platform(windows, command):
    assert doctor.setup_command("cpu-16gb", windows) == command


@pytest.mark.parametrize(
    ("is_windows", "command"), [(False, SETUP_AUTO), (True, SETUP_AUTO_WINDOWS)]
)
def test_setup_auto_follows_the_running_platform_by_default(monkeypatch, is_windows, command):
    monkeypatch.setattr(doctor, "_is_windows", lambda: is_windows)

    assert doctor.setup_auto() == command


@pytest.mark.parametrize(
    ("is_windows", "command"), [(False, SETUP_AUTO), (True, SETUP_AUTO_WINDOWS)]
)
def test_every_setup_fix_of_a_checkout_names_the_command_of_its_platform(
    checkout, monkeypatch, is_windows, command
):
    monkeypatch.setattr(doctor, "_is_windows", lambda: is_windows)
    (checkout.root / ".venv").rmdir()  # the missing environment names setup too
    services = (
        _svc("inference", prereqs=["model missing (qwen)"]),
        _svc("jira-agent", skipped="agents/jira/config.yaml does not exist"),
    )

    fixes = [c.fix for c in _checks(checkout, *services)]
    does_not_fit = FitResult(profile_id="cpu-16gb", status=DOES_NOT_FIT, models=(), pools=())
    monkeypatch.setattr(doctor, "check_profile_fit", lambda *_a, **_k: does_not_fit)
    fixes.append(doctor._model_fit(checkout, "cpu-16gb", object(), None).fix)

    assert f"Run setup once: `{command}`." in fixes
    assert f"Run `{command}` once; it picks the profile that fits this hardware." in fixes
    assert f"Run setup again to install what is missing: `{command}`." in fixes
    assert (
        f"Only needed if you use it; the filesystem agent's config is created by `{command}`."
        in fixes
    )
    prefix = command.removesuffix(" auto")
    assert any(fix.endswith(f"Run `{prefix} <id>` to choose another profile.") for fix in fixes)
    other = SETUP_AUTO if is_windows else SETUP_AUTO_WINDOWS
    assert not [fix for fix in fixes if other.removesuffix(" auto") in fix]


@pytest.mark.parametrize(
    ("is_windows", "command"), [(False, SETUP_AUTO), (True, SETUP_AUTO_WINDOWS)]
)
def test_the_fixes_for_a_broken_profile_and_data_folder_name_the_command_of_the_platform(
    checkout, monkeypatch, is_windows, command
):
    monkeypatch.setattr(doctor, "_is_windows", lambda: is_windows)
    checkout.state_file.write_text("{not json", encoding="utf-8")
    missing = Installation(root=checkout.root, env={"POLDER_DATA_DIR": str(checkout.root / "gone")})

    broken = _checks(checkout)
    no_data = _checks(missing)

    assert f"Remove {checkout.state_file} and run `{command}` again." in [c.fix for c in broken]
    assert any(c.fix.startswith(f"Run `{command}` with POLDER_DATA_DIR set") for c in no_data)


def test_a_bundle_still_points_to_the_browser_on_windows(tmp_path, monkeypatch):
    monkeypatch.setattr(doctor, "_is_windows", lambda: True)
    bundle = _installation(tmp_path / "Polder", tmp_path / "data", bundled=True)

    lines, _code = doctor.render(_checks(bundle, _svc("inference", prereqs=["model missing"])))

    assert not [line for line in lines if "setup.py" in line]
