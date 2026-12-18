"""The command a checkout runs for setup, as the profile messages name it (per platform)."""

from __future__ import annotations

import pytest

from polder_sdk import profile as profile_mod
from polder_sdk.hardware import CpuInfo, HardwareReport, MemoryInfo
from polder_sdk.profile import (
    ProfileState,
    check_recorded_profile,
    setup_command,
    setup_invocation,
)

POSIX = "python3 tools/setup.py"
WINDOWS = "py -3 tools/setup.py"
GIB = 1024**3


@pytest.mark.parametrize(("windows", "command"), [(False, POSIX), (True, WINDOWS)])
def test_setup_invocation_and_command_name_the_platform(windows, command):
    assert setup_invocation(windows) == command
    assert setup_command("cpu-16gb", windows) == f"{command} --profile cpu-16gb"


@pytest.mark.parametrize(("os_name", "command"), [("posix", POSIX), ("nt", WINDOWS)])
def test_the_platform_defaults_to_the_one_this_runs_on(monkeypatch, os_name, command):
    monkeypatch.setattr(profile_mod.os, "name", os_name)

    assert setup_invocation() == command
    assert setup_command("auto") == f"{command} --profile auto"


def _report(memory_gb: int) -> HardwareReport:
    return HardwareReport(
        os="linux",
        platform="Linux",
        arch="x86_64",
        cpu=CpuInfo(name="Example CPU"),
        memory=MemoryInfo(visible_bytes=memory_gb * GIB, installed_bytes=memory_gb * GIB),
    )


@pytest.mark.parametrize(("windows", "command"), [(False, POSIX), (True, WINDOWS)])
def test_the_hardware_change_warning_names_the_setup_command(monkeypatch, windows, command):
    monkeypatch.setattr(profile_mod, "_is_windows", lambda: windows)
    old, new = _report(16), _report(64)
    state = ProfileState(
        profile_id="example-serving",
        chosen="auto",
        fingerprint=profile_mod.hardware_fingerprint(old),
        hardware=profile_mod.hardware_summary(old),
    )

    warning = check_recorded_profile("example-serving", new, state)

    assert warning is not None
    assert f"`{command} --profile auto` to choose again." in warning


@pytest.mark.parametrize(("windows", "command"), [(False, POSIX), (True, WINDOWS)])
def test_the_select_command_names_the_setup_command_for_the_recommendation(
    monkeypatch, capsys, windows, command
):
    monkeypatch.setattr(profile_mod, "_is_windows", lambda: windows)
    selection = profile_mod.Selection(
        profile_id="cpu-16gb",
        reason="Recommended: cpu-16gb.",
        current_profile_id="cpu-8gb",
        needs_confirmation=True,
    )

    profile_mod._print_selection(selection, None)

    assert f"To use the recommendation: {command} --profile cpu-16gb" in capsys.readouterr().out
