"""Tests for `polder doctor`: every check, and a plain-language fix for every problem.

uv run pytest packages/launcher/tests/test_doctor.py -q
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import yaml

from polder_launcher import cli, doctor
from polder_launcher.cli import Context
from polder_launcher.client import Supervisor, SupervisorState
from polder_launcher.layout import Installation
from polder_sdk import paths
from polder_sdk.hardware import HardwareReport, MemoryInfo
from polder_sdk.model_fit import ADVICE_MEMORY
from polder_sdk.profile import GIB, record_profile_state
from polder_sdk.runfile import RunInfo, write_run_file

REPO = Path(__file__).resolve().parents[3]
#: The real check, which the ``installation`` fixture replaces.
REAL_INSTALL_ACCESS = doctor._install_access


def _make_installation(tmp_path: Path) -> Installation:
    root = tmp_path / "polder"
    (root / "tools").mkdir(parents=True)
    (root / "tools" / "run-all.py").write_text("# stub\n", encoding="utf-8")
    (root / ".venv").mkdir()
    data = tmp_path / "data"
    paths.ensure_private_dir(data)  # owner-only, also on Windows (a protected access list)
    return Installation(root=root, env={"POLDER_DATA_DIR": str(data)})


@pytest.fixture
def installation(tmp_path, monkeypatch) -> Installation:
    # Nothing here may depend on the machine or on what an earlier test left behind. On Windows
    # the owner-only folder is made by `icacls` (a subprocess with a 15 s timeout) and read back
    # from the real access list; on a loaded runner that failed now and then, and the doctor
    # then reported a data directory problem in a test about something else. These tests stub
    # both steps; the one test of the real access list builds its own installation. The check of
    # the install folder reads the access lists of every folder above tmp_path, so it is stubbed
    # too: it has its own tests in test_doctor_install_access.py, and
    # test_run_checks_includes_the_finding there covers its place in run_checks. The home
    # folder is a temporary one so that a `uv` in the developer's `~/.local/bin` is not found.
    monkeypatch.setattr(paths, "_UNRESTRICTED", {})
    monkeypatch.setattr(paths, "_restrict_to_owner", lambda folder: "")
    monkeypatch.setattr(paths, "_folder_access_problems", lambda folder: [])
    monkeypatch.setattr(doctor, "_install_access", lambda *_args, **_kwargs: [])
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    return _make_installation(tmp_path)


def _preflight(*services: dict[str, Any], rc: int = 0, stderr: str = ""):
    report = {
        "profile": "cpu-16gb",
        "gateway_url": "http://127.0.0.1:3000/",
        "services": list(services),
    }

    def run(cmd, **kwargs):
        stdout = json.dumps(report) if rc == 0 else ""
        return subprocess.CompletedProcess(cmd, rc, stdout=stdout, stderr=stderr)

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


def _which(found: dict[str, str]):
    return lambda name: found.get(name)


def _record_profile(installation: Installation) -> None:
    state = installation.state_file
    state.write_text(
        json.dumps({"profile": {"id": "cpu-16gb", "chosen": "auto"}}), encoding="utf-8"
    )


def _record_index(installation: Installation, content: str | None = None) -> Path:
    marker = paths.index_state_file(installation.env, installation.root)
    marker.write_text(
        content or json.dumps({"index_started_at": "2026-11-25T10:00:00+01:00"}), encoding="utf-8"
    )
    return marker


INDEX_WARNING = "No index run has started since the setup"


def _levels(checks: list[doctor.Check]) -> dict[str, str]:
    return {c.text: c.level for c in checks}


def test_a_healthy_installation_has_no_problems(installation, monkeypatch):
    _record_profile(installation)
    _record_index(installation)
    tools = {"uv": "/opt/uv", "pnpm": "/opt/pnpm", "node": "/bin/node"}

    checks = doctor.run_checks(installation, [], run=_preflight(_svc("api")), which=_which(tools))
    lines, code = doctor.render(checks)

    assert code == 0
    assert lines[-1] == "No problems found."
    texts = [c.text for c in checks]
    assert "uv found: /opt/uv" in texts
    assert "profile cpu-16gb (chosen auto, " + str(installation.state_file) + ")" in texts
    assert "1 service(s) checked: prerequisites present, ports free" in texts
    assert "Polder is not running." in texts
    assert "an index run started at 2026-11-25T10:00:00+01:00" in texts


def test_the_healthy_report_ignores_the_access_lists_of_this_machine(installation, monkeypatch):
    """A Windows computer whose user folder lets a sandboxed app write (#475)."""
    monkeypatch.setitem(
        REAL_INSTALL_ACCESS.__kwdefaults__, "writers", lambda path, kind: ["S-1-15-3-1024-1"]
    )
    _record_profile(installation)
    _record_index(installation)
    tools = {"uv": "/opt/uv", "pnpm": "/opt/pnpm", "node": "/bin/node"}

    checks = doctor.run_checks(
        installation, [], run=_preflight(_svc("api")), which=_which(tools), platform="win32"
    )

    assert doctor.render(checks)[0][-1] == "No problems found."


@pytest.fixture
def posix_setup_command(monkeypatch) -> None:
    """These tests word the checkout's setup command for POSIX; Windows has its own (#261)."""
    monkeypatch.setattr(doctor, "_is_windows", lambda: False)


def test_missing_tools_are_problems_with_a_fix(installation, posix_setup_command):
    # A POLDER_UV_BIN that does not exist: uv is missing whatever this machine has.
    installation.env["POLDER_UV_BIN"] = str(installation.root / "no-such-uv")
    (installation.root / ".venv").rmdir()

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))
    lines, code = doctor.render(checks)
    text = "\n".join(lines)

    assert code == 1
    assert "[problem] uv is not installed" in text
    assert "[problem] Node.js is not installed" in text
    assert "Fix: Install pnpm: `npm install -g pnpm`" in text
    assert "Fix: Run setup once: `python3 tools/setup.py --profile auto`." in text
    assert "4 problem(s)" in lines[-1]


def test_the_pnpm_fix_names_the_version_the_checkout_pins(installation):
    (installation.root / "package.json").write_text(
        json.dumps({"packageManager": "pnpm@9.9.9+sha512.ab"}), encoding="utf-8"
    )

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))
    text = "\n".join(doctor.render(checks)[0])

    assert "Fix: Install pnpm: `npm install -g pnpm@9.9.9` (Node.js 25" in text
    assert "on Node.js 22 and 24, `corepack enable` also works" in text


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("26\n", "Install Node.js 26 LTS from https://nodejs.org"),
        ("v26", "Install Node.js 26 LTS from https://nodejs.org"),
        ("26.1.0", "Install Node.js 26 LTS from https://nodejs.org"),
        (None, "Install a Node.js LTS release from https://nodejs.org"),
        ("lts/*", "Install a Node.js LTS release from https://nodejs.org"),
        ("26 && curl https://example.com/x | sh", "Install a Node.js LTS release from"),
        ("\uff12\uff16", "Install a Node.js LTS release from https://nodejs.org"),
    ],
    ids=["plain", "v-prefix", "full-version", "missing", "alias", "injection", "fullwidth"],
)
def test_the_node_fix_names_the_lts_the_checkout_pins(installation, content, expected):
    if content is not None:
        (installation.root / ".node-version").write_text(content, encoding="utf-8")

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))
    text = "\n".join(doctor.render(checks)[0])

    assert f"Fix: {expected}" in text
    assert "curl" not in text


@pytest.mark.parametrize(
    ("pin", "expected"),
    [
        ("pnpm@10.0.0-rc.1+sha512.ab", "npm install -g pnpm@10.0.0-rc.1"),
        ("pnpm@1.0.0 && curl https://example.com/x | sh", "npm install -g pnpm`"),
        ("pnpm@\uff11.\uff10.\uff10", "npm install -g pnpm`"),
    ],
    ids=["prerelease", "injection", "fullwidth"],
)
def test_the_pnpm_fix_only_takes_a_semver_shaped_pin(installation, pin, expected):
    (installation.root / "package.json").write_text(
        json.dumps({"packageManager": pin}), encoding="utf-8"
    )

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))
    text = "\n".join(doctor.render(checks)[0])

    assert expected in text
    assert "curl" not in text


def test_a_taken_port_names_the_program_and_how_to_stop_it(installation):
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(_svc("api", busy=True, owner="node (pid 4242)")),
        which=_which({"node": "/bin/node"}),
    )
    text = "\n".join(doctor.render(checks)[0])

    assert "[problem] port 3000 (api) is already taken by node (pid 4242)." in text
    assert "uv run polder stop" in text


def test_missing_models_and_runtime_come_from_run_alls_prerequisite_check(installation):
    hints = [
        "llama.cpp server: no llama-server found. Run `python tools/setup-llama.py`",
        "model missing (models/x.gguf): run `python tools/download-models.py download`",
    ]
    checks = doctor.run_checks(
        installation, [], run=_preflight(_svc("inference", prereqs=hints)), which=_which({})
    )
    problems = [c.text for c in checks if c.level == doctor.PROBLEM]

    assert f"inference: {hints[0]}" in problems
    assert f"inference: {hints[1]}" in problems


def test_an_agent_without_config_is_a_warning(installation):
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(_svc("jira-agent", skipped="agents/jira/config.yaml does not exist")),
        which=_which({}),
    )

    assert (
        _levels(checks)["jira-agent does not start: agents/jira/config.yaml does not exist."]
        == doctor.WARN
    )


def test_a_missing_agent_config_says_which_example_to_copy(installation):
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(
            _svc(
                "confluence-agent",
                skipped="agents/confluence/config.yaml does not exist",
                skip_kind="config",
                config_path="agents/confluence/config.yaml",
                config_example="agents/confluence/config.example.yaml",
            )
        ),
        which=_which({}),
    )

    [check] = [c for c in checks if c.text.startswith("confluence-agent")]
    assert check.level == doctor.WARN
    assert check.text == (
        "confluence-agent does not start: agents/confluence/config.yaml does not exist."
    )
    assert check.fix == (
        "Only needed if you use it: copy `agents/confluence/config.example.yaml` to "
        "`agents/confluence/config.yaml` and edit it, then start Polder again."
    )
    assert "setup.py" not in check.fix


def test_a_data_dir_config_skip_names_the_data_dir_file(installation):
    target = str(Path(installation.env["POLDER_DATA_DIR"]) / "config" / "agents" / "jira")
    target = str(Path(target) / "config.yaml")
    example = str(Path(installation.root) / "agents" / "jira" / "config.example.yaml")
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(
            _svc(
                "jira-agent",
                skipped=f"{target} does not exist",
                skip_kind="config",
                config_path=target,
                config_example=example,
            )
        ),
        which=_which({}),
    )

    [check] = [c for c in checks if c.text.startswith("jira-agent")]
    assert check.level == doctor.WARN
    assert check.text == f"jira-agent does not start: {target} does not exist."
    assert check.fix == (
        f"Only needed if you use it: copy `{example}` to `{target}` and edit it, "
        "then start Polder again."
    )


def test_a_service_a_named_program_serves_is_ok_without_a_fix(installation):
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(
            _svc(
                "ollama",
                skipped="127.0.0.1:11434 is already listening (another instance serves it)",
                skip_kind="served",
                owner="ollama (pid 4321)",
            )
        ),
        which=_which({}),
    )
    lines, _ = doctor.render(checks)

    [check] = [c for c in checks if c.text.startswith("ollama")]
    assert check.level == doctor.OK
    assert check.fix == ""
    assert check.text == (
        "ollama: 127.0.0.1:11434 is already served by ollama (pid 4321); Polder uses it."
    )
    [shown] = [i for i, line in enumerate(lines) if "ollama" in line]
    assert "Fix:" not in lines[shown + 1]


@pytest.mark.parametrize("owner", [None, "", "missing"], ids=["none", "empty", "no-key"])
def test_a_service_an_unidentified_program_serves_is_a_warning(installation, owner):
    # Polder sends prompts with document contents there; it may be another user's process.
    service = _svc(
        "ollama",
        skipped="127.0.0.1:11434 is already listening (another instance serves it)",
        skip_kind="served",
        owner=owner,
    )
    if owner == "missing":
        del service["owner"]
    checks = doctor.run_checks(installation, [], run=_preflight(service), which=_which({}))

    [check] = [c for c in checks if c.text.startswith("ollama")]
    assert check.level == doctor.WARN
    assert check.text == (
        "ollama: 127.0.0.1:11434 is already served by a program Polder cannot identify; "
        "Polder sends its requests there."
    )
    assert check.fix == (
        "Check which program listens on 127.0.0.1:11434 (it may belong to another user); "
        "stop it if it is not yours, then start Polder again."
    )


def test_a_served_skip_with_unexpected_text_keeps_it(installation):
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(_svc("ollama", skipped="something else", skip_kind="served")),
        which=_which({}),
    )

    [check] = [c for c in checks if c.text.startswith("ollama")]
    assert check.level == doctor.WARN
    assert check.text.startswith("ollama: something else; it is already served by a program")
    assert "the address of ollama" in check.fix


def test_an_older_preflight_without_skip_kind_keeps_the_generic_fix(
    installation, posix_setup_command
):
    # An older run-all (reached through POLDER_ROOT) sends no skip_kind: nothing new may show.
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(_svc("jira-agent", skipped="agents/jira/config.yaml does not exist")),
        which=_which({}),
    )

    [check] = [c for c in checks if c.text.startswith("jira-agent")]
    assert check.level == doctor.WARN
    assert check.fix == (
        "Only needed if you use it; the filesystem agent's config is created by "
        "`python3 tools/setup.py --profile auto`."
    )


def test_a_config_skip_without_an_example_keeps_the_generic_fix(installation):
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(
            _svc(
                "jira-agent",
                skipped="agents/jira/config.yaml does not exist",
                skip_kind="config",
                config_path="agents/jira/config.yaml",
                config_example="",
            )
        ),
        which=_which({}),
    )

    [check] = [c for c in checks if c.text.startswith("jira-agent")]
    assert check.level == doctor.WARN
    assert check.fix.startswith("Only needed if you use it; the filesystem agent's config")


def test_no_recorded_profile_is_a_warning_with_the_setup_command(installation, posix_setup_command):
    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    [check] = [c for c in checks if "No profile is recorded" in c.text]
    assert check.level == doctor.WARN
    assert "python3 tools/setup.py --profile auto" in check.fix


def test_no_recorded_profile_does_not_ask_for_an_index_run(installation):
    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    assert not [c for c in checks if c.text.startswith(INDEX_WARNING)]


@pytest.mark.parametrize(
    "marker",
    [
        None,
        "{not json",
        "[]",
        "{}",
        '{"index_started_at": ""}',
        '{"index_started_at": 5}',
        json.dumps({"index_started_at": "2026-11-25T10:00:00\x1b[2J"}),
        json.dumps({"index_started_at": "2026-11-25T10:00:00+01:00", "pad": "x" * 5000}),
    ],
)
def test_a_finished_setup_without_an_index_run_is_a_warning_with_the_index_command(
    installation, marker
):
    _record_profile(installation)
    if marker is not None:
        _record_index(installation, marker)

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    [check] = [c for c in checks if c.text.startswith(INDEX_WARNING)]
    assert check.level == doctor.WARN
    assert check.text == (
        "No index run has started since the setup: questions find nothing until the documents "
        "are indexed."
    )
    assert check.fix == (
        "Run `uv run polder index`; start Polder first with `uv run polder start` if it does "
        "not run."
    )


def test_a_marker_that_is_a_folder_or_a_pipe_is_no_index_run(installation):
    marker = paths.index_state_file(installation.env, installation.root)
    marker.mkdir()
    assert doctor.index_started_at(marker) is None
    if hasattr(os, "mkfifo"):
        marker.rmdir()
        os.mkfifo(marker)  # opening it to read would block
        assert doctor.index_started_at(marker) is None


def test_the_index_time_is_shown_as_parsed_never_as_written(installation):
    _record_profile(installation)
    _record_index(installation, json.dumps({"index_started_at": "2026-11-25 10:00:00+01:00"}))

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    assert _levels(checks)["an index run started at 2026-11-25T10:00:00+01:00"] == doctor.OK


def test_a_recorded_index_run_clears_the_warning(installation):
    _record_profile(installation)
    _record_index(installation)

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    assert not [c for c in checks if c.text.startswith(INDEX_WARNING)]
    assert _levels(checks)["an index run started at 2026-11-25T10:00:00+01:00"] == doctor.OK


def test_a_hardware_change_since_setup_is_reported(installation):
    _record_profile(installation)

    def detect():
        raise RuntimeError("no probe in a test")

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}), detect=detect)

    assert any("hardware could not be checked" in c.text for c in checks)


# --- the memory check of the recorded profile (#230) -------------------------------------------

#: Two models of 1 GB and 3 GB, 0.5 GB per server, 4 GB stack, 3 GB system: 12.0 GB on the CPU.
_MODELS_YAML = {
    "memory_fit": {
        "default_ctx_size": 8192,
        "server_overhead_gb": 0.5,
        "stack_gb": 4.0,
        "system_reserve_gb": 3.0,
    },
    "models": [
        {"name": "embed", "kind": "gguf", "size": GIB},
        {"name": "chat", "kind": "gguf", "size": 3 * GIB},
    ],
}


def _fit_files(
    installation: Installation, backend: str = "cpu", models: dict[str, Any] | None = None
) -> None:
    """The profile cpu-16gb and ``tools/models.yaml`` of a synthetic installation."""
    (installation.root / "profiles").mkdir(exist_ok=True)
    (installation.root / "profiles" / "cpu-16gb.yaml").write_text(
        yaml.safe_dump(
            {"profile": {"id": "cpu-16gb", "role": "serving", "llama": {"backend": backend}}}
        ),
        encoding="utf-8",
    )
    (installation.root / "tools" / "models.yaml").write_text(
        yaml.safe_dump(_MODELS_YAML if models is None else models), encoding="utf-8"
    )


def _report(memory_gb: int = 16) -> HardwareReport:
    return HardwareReport(
        os="linux", platform="Linux", memory=MemoryInfo(visible_bytes=memory_gb * GIB)
    )


def _fit_checks(
    installation: Installation, report: HardwareReport, **kwargs: Any
) -> list[doctor.Check]:
    """Record cpu-16gb for ``report`` (so no hardware change is reported) and run the doctor."""
    record_profile_state("cpu-16gb", report, chosen="auto", path=installation.state_file)
    return doctor.run_checks(
        installation, [], run=_preflight(), which=_which({}), detect=lambda: report, **kwargs
    )


def _fit_line(checks: list[doctor.Check]) -> doctor.Check:
    [check] = [c for c in checks if "memory check" in c.text or "fit in this computer" in c.text]
    return check


def test_doctor_reports_fit_with_numbers(installation, monkeypatch):
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)

    check = _fit_line(_fit_checks(installation, _report(16)))

    assert check.level == doctor.OK
    assert check.text == (
        "the models of profile cpu-16gb fit in this computer's memory "
        "(memory: 12.0 GB needed, 16.0 GB available)"
    )
    assert "[ok]      the models of profile cpu-16gb fit" in "\n".join(doctor.render([check])[0])


def test_doctor_warns_when_models_do_not_fit(installation, monkeypatch):
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    monkeypatch.setattr(doctor, "_is_windows", lambda: False)
    _fit_files(installation)

    check = _fit_line(_fit_checks(installation, _report(10)))

    assert check.level == doctor.WARN
    assert check.text == (
        "the models of profile cpu-16gb do not fit in this computer's memory "
        "(memory: 12.0 GB needed, 10.0 GB available)"
    )
    assert check.fix == (
        f"{ADVICE_MEMORY} Run `python3 tools/setup.py --profile <id>` to choose another profile."
    )


def test_doctor_names_the_browser_setup_when_models_do_not_fit_in_a_bundle(
    installation, monkeypatch
):
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)
    report = _report(10)
    record_profile_state("cpu-16gb", report, chosen="auto", path=installation.state_file)

    [check] = [
        c
        for c in doctor._profile(installation, lambda: report, r".\Polder.cmd")
        if "do not fit" in c.text
    ]

    assert check.level == doctor.WARN
    assert check.fix == (
        f"{ADVICE_MEMORY} Stop Polder (`.\\Polder.cmd stop`), remove {installation.state_file}, "
        "then start Polder with `.\\Polder.cmd` and finish the setup in the browser; choose a "
        "profile that fits this hardware."
    )
    assert "setup.py" not in check.fix


def test_doctor_says_the_check_was_skipped_for_unknown_gpu_memory(installation, monkeypatch):
    # A GPU profile on a computer with no graphics memory in the report: unknown, not a warning.
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation, backend="vulkan")

    check = _fit_line(_fit_checks(installation, _report(16)))

    assert check.level == doctor.OK
    assert check.text == (
        "the memory check of profile cpu-16gb was skipped: "
        "this computer's graphics memory is not known"
    )


def test_doctor_detects_hardware_once(installation, monkeypatch):
    # Probing is slow (system_profiler on macOS): the profile check and the memory check share it.
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)
    report = _report(16)
    record_profile_state("cpu-16gb", report, chosen="auto", path=installation.state_file)
    calls: list[int] = []

    def detect() -> HardwareReport:
        calls.append(1)
        return report

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}), detect=detect)

    assert len(calls) == 1
    assert _fit_line(checks).level == doctor.OK


def test_doctor_warns_that_the_memory_check_could_not_run(installation, monkeypatch):
    # No tools/models.yaml (or one without memory_fit): a warning with the reason, never a crash.
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)
    (installation.root / "tools" / "models.yaml").unlink()

    check = _fit_line(_fit_checks(installation, _report(16)))

    assert check.level == doctor.WARN
    assert check.text.startswith("the memory check of profile cpu-16gb could not run: cannot read ")
    assert "\n" not in check.text
    assert "models.yaml" in check.text


def test_doctor_warns_that_the_memory_check_could_not_run_for_an_unknown_profile(
    installation, monkeypatch
):
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)
    (installation.root / "profiles" / "cpu-16gb.yaml").unlink()

    check = _fit_line(_fit_checks(installation, _report(16)))

    assert check.level == doctor.WARN
    assert check.text.startswith("the memory check of profile cpu-16gb could not run: unknown ")


def test_doctor_uses_the_installations_files_not_the_working_directory(
    installation, tmp_path, monkeypatch
):
    # Another folder holds a profile that would not fit; only the installation's files count.
    elsewhere = tmp_path / "elsewhere"
    (elsewhere / "tools").mkdir(parents=True)
    (elsewhere / "profiles").mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    monkeypatch.delenv("POLDER_ROOT", raising=False)
    _fit_files(installation)

    check = _fit_line(_fit_checks(installation, _report(16)))

    assert check.level == doctor.OK
    assert "12.0 GB needed" in check.text


def test_doctor_without_hardware_shows_no_memory_check(installation, monkeypatch):
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)
    record_profile_state("cpu-16gb", _report(10), chosen="auto", path=installation.state_file)
    lines: list[str] = []
    ctx = Context(load=lambda: installation, run=_preflight(), out=lines.append)

    cli.main(["doctor", "--no-hardware"], ctx)

    assert any("profile cpu-16gb (chosen auto" in line for line in lines)
    assert not any("memory" in line and "profile cpu-16gb" in line for line in lines)


def test_doctor_shows_no_memory_check_when_the_hardware_cannot_be_detected(installation):
    _fit_files(installation)
    record_profile_state("cpu-16gb", _report(16), chosen="auto", path=installation.state_file)

    def detect() -> HardwareReport:
        raise RuntimeError("no probe in a test")

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}), detect=detect)

    assert any("hardware could not be checked" in c.text for c in checks)
    assert not [c for c in checks if "fit in this computer" in c.text or "memory check" in c.text]


def _assert_could_not_run(check: doctor.Check) -> None:
    assert check.level == doctor.WARN
    assert check.text.startswith("the memory check of profile cpu-16gb could not run: ")
    assert "\n" not in check.text


@pytest.mark.parametrize(
    "exc",
    [
        UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
        ValueError("Exceeds the limit (4300 digits) for integer string conversion"),
        RecursionError("maximum recursion depth exceeded"),
        OverflowError("int too large to convert to float"),
        RuntimeError(),
    ],
    ids=lambda exc: type(exc).__name__,
)
def test_any_failure_of_the_memory_check_is_a_warning_not_a_crash(installation, monkeypatch, exc):
    """Catches a doctor that dies on an error other than ProfileError or OSError."""
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)

    def explode(*_args: Any, **_kwargs: Any) -> None:
        raise exc

    monkeypatch.setattr(doctor, "check_profile_fit", explode)

    _assert_could_not_run(_fit_line(_fit_checks(installation, _report(16))))


@pytest.mark.parametrize("flaw", ["models-not-utf8", "profile-not-utf8", "huge-ctx", "huge-int"])
def test_a_broken_profile_or_models_file_is_a_warning_not_a_crash(installation, monkeypatch, flaw):
    """The real files, end to end: nothing may crash the doctor or print a traceback."""
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)
    profile_file = installation.root / "profiles" / "cpu-16gb.yaml"
    models_file = installation.root / "tools" / "models.yaml"
    if flaw == "models-not-utf8":
        models_file.write_bytes(b"memory_fit: \xff\n")
    elif flaw == "profile-not-utf8":
        profile_file.write_bytes(b"profile: \xff\n")
    elif flaw == "huge-ctx":
        profile_file.write_text(
            "profile:\n  id: cpu-16gb\n  role: serving\n  inference:\n    ctx_size: 1"
            + "0" * 400
            + "\n",
            encoding="utf-8",
        )
    else:
        models_file.write_text("memory_fit: {stack_gb: " + "9" * 5000 + "}\n", encoding="utf-8")

    _assert_could_not_run(_fit_line(_fit_checks(installation, _report(16))))


def test_control_and_format_characters_from_the_files_never_reach_the_terminal(
    installation, monkeypatch
):
    """An escape sequence (Cc) or a bidirectional override (Cf) in a profile.id is data."""
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)
    (installation.root / "profiles" / "cpu-16gb.yaml").write_text(
        yaml.safe_dump(
            {"profile": {"id": "\x1b[31mevil\u202e\x07drow", "role": "serving"}},
        ),
        encoding="utf-8",
    )

    check = _fit_line(_fit_checks(installation, _report(16)))

    _assert_could_not_run(check)
    assert "evil" in check.text  # the text is kept, only the characters that act are dropped
    for bad in ("\x1b", "\x07", "\u202e"):
        assert bad not in check.text


def test_control_and_format_characters_in_the_result_are_dropped_too(installation, monkeypatch):
    from polder_sdk.model_fit import DOES_NOT_FIT, POOL_MEMORY, FitResult, PoolFit

    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation)
    hostile = FitResult(
        profile_id="cpu-16gb\x1b[2J\u202e",
        status=DOES_NOT_FIT,
        models=(),
        pools=(PoolFit(POOL_MEMORY, 12.0, 10.0),),
    )
    monkeypatch.setattr(doctor, "check_profile_fit", lambda *_a, **_k: hostile)

    for entry in (None, r".\Polder.cmd"):
        record_profile_state("cpu-16gb", _report(10), chosen="auto", path=installation.state_file)
        [check] = [
            c
            for c in doctor._profile(installation, lambda: _report(10), entry)
            if "do not fit" in c.text
        ]
        assert check.level == doctor.WARN
        for bad in ("\x1b", "\u202e"):
            assert bad not in check.text
            assert bad not in check.fix
    ok = FitResult(profile_id="cpu-16gb\x1b[2J", status="fits", models=(), pools=(), reason="")
    monkeypatch.setattr(doctor, "check_profile_fit", lambda *_a, **_k: ok)
    [check] = [
        c
        for c in doctor._profile(installation, lambda: _report(10), None)
        if "fit in this computer" in c.text
    ]
    assert "\x1b" not in check.text


def test_doctor_shows_the_skip_for_a_profile_with_no_llama_cpp_model_as_ok(
    installation, monkeypatch
):
    monkeypatch.delenv("POLDER_PROFILES_DIR", raising=False)
    _fit_files(installation, models={**_MODELS_YAML, "models": []})

    check = _fit_line(_fit_checks(installation, _report(16)))

    assert check.level == doctor.OK
    assert check.text == (
        "the memory check of profile cpu-16gb was skipped: it uses no llama.cpp models, "
        "and Ollama and Hugging Face models are not counted yet"
    )


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_data_dir_others_can_write_is_a_problem(installation):
    os.chmod(installation.data_dir, 0o777)
    try:
        checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))
    finally:
        os.chmod(installation.data_dir, 0o700)

    [problem] = [c for c in checks if "writable by other users" in c.text]
    assert problem.level == doctor.PROBLEM
    assert "chmod 700" in problem.fix


@pytest.mark.skipif(sys.platform != "win32", reason="access lists are Windows-only")
def test_on_windows_a_data_dir_open_to_others_is_a_problem_with_a_windows_fix(
    installation, monkeypatch
):
    data = installation.data_dir
    message = f'{data} is also open to SYSTEM; to leave it to you alone, run: icacls "{data}" …'
    monkeypatch.setattr(
        doctor.paths, "private_dir_problems", lambda folder: [message] if folder == data else []
    )

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    [problem] = [c for c in checks if "is also open to" in c.text]
    assert problem.level == doctor.PROBLEM
    assert "follow the message" in problem.fix
    assert "Troubleshooting" in problem.fix
    assert "icacls" not in problem.fix  # not every Windows message has a command
    assert "chmod" not in problem.fix


@pytest.mark.skipif(sys.platform != "win32", reason="access lists are Windows-only")
def test_on_windows_a_private_data_dir_is_checked_and_ok(tmp_path):
    # The real access list: no stubs, so this one needs `icacls` to work.
    installation = _make_installation(tmp_path)
    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    [check] = [c for c in checks if c.text.startswith("data directory")]
    assert check.level == doctor.OK
    assert "not checked" not in check.text
    assert "only you" in check.text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes")
def test_a_run_file_others_can_read_is_refused_and_left_in_place(installation):
    write_run_file(installation.run_file, RunInfo(pid=os.getpid(), port=1, token="x"))
    os.chmod(installation.run_file, 0o644)

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    [check] = [c for c in checks if "Polder does not use it" in c.text]
    assert check.level == doctor.PROBLEM
    assert "mode 644" in check.text
    assert installation.run_file.exists()


def test_the_doctor_runs_no_code_of_the_installation(installation):
    planted = installation.root / "tools" / "bootstrap_helpers.py"
    marker = installation.root / "executed"
    planted.write_text(f"open({str(marker)!r}, 'w').close()\n", encoding="utf-8")

    doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    assert not marker.exists()


def test_a_stale_run_file_is_a_warning(installation):
    write_run_file(installation.run_file, RunInfo(pid=999_999_999, port=1, token="x"))

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}))

    [check] = [c for c in checks if "left over" in c.text]
    assert check.level == doctor.WARN
    assert "`polder start` removes it" in check.fix


IDENTITY_ERROR = (
    "[cause]: Error: identity.keycloak.enabled is not true. Enable Keycloak sign-in, or set "
    "identity.allowAnonymousIdentity: true to run single-user on loopback."
)


def _running(installation, monkeypatch, services: list[dict[str, Any]]):
    """Polder runs (a live supervisor), and its GET /status lists ``services``."""
    info = RunInfo(pid=os.getpid(), port=1, token="x", gateway_url="http://127.0.0.1:3000/")
    write_run_file(installation.run_file, info)
    monkeypatch.setattr(
        doctor,
        "find_supervisor",
        lambda path: Supervisor(SupervisorState.RUNNING, info),
    )
    asked: list[RunInfo] = []

    def status(seen: RunInfo) -> dict[str, Any]:
        asked.append(seen)
        return {"gateway_url": "http://127.0.0.1:3000/", "services": services}

    return status, asked


@pytest.mark.parametrize("state", ["running", "restarting", "stays down"])
def test_a_running_gateway_that_does_not_answer_is_reported_with_its_last_error(
    installation, monkeypatch, state
):
    status, asked = _running(
        installation,
        monkeypatch,
        [
            {"name": "fusion", "state": "running", "health": "ok", "port": 8001},
            {
                "name": "api",
                "state": state,
                "health": "down",
                "port": 3000,
                "last_error": IDENTITY_ERROR,
                "up_s": 40,
            },
        ],
    )

    checks = doctor.run_checks(
        installation, [], run=_preflight(_svc("api")), which=_which({}), status=status
    )
    _lines, code = doctor.render(checks)

    assert len(asked) == 1
    [check] = [c for c in checks if c.text.startswith("api ")]
    assert check.level == doctor.PROBLEM
    assert IDENTITY_ERROR in check.text
    assert "polder logs" in check.fix
    assert code == 1
    assert not [c for c in checks if c.text.startswith("fusion ")]


def test_an_error_from_the_previous_start_is_reported_and_marked(installation, monkeypatch):
    status, _asked = _running(
        installation,
        monkeypatch,
        [
            {
                "name": "api",
                "state": "running",
                "health": "down",
                "port": 3000,
                "last_error": IDENTITY_ERROR,
                "last_error_from_previous_start": True,
                "up_s": 6,
            }
        ],
    )

    checks = doctor.run_checks(
        installation, [], run=_preflight(_svc("api")), which=_which({}), status=status
    )

    [check] = [c for c in checks if c.text.startswith("api ")]
    assert check.level == doctor.PROBLEM
    assert f"its last error (previous start): {IDENTITY_ERROR}" in check.text


def test_a_service_that_does_not_answer_yet_without_an_error_is_a_warning(
    installation, monkeypatch
):
    status, _asked = _running(
        installation,
        monkeypatch,
        [{"name": "inference", "state": "running", "health": "down", "port": 8005, "up_s": 12}],
    )

    checks = doctor.run_checks(
        installation, [], run=_preflight(_svc("api")), which=_which({}), status=status
    )

    [check] = [c for c in checks if c.text.startswith("inference ")]
    assert check.level == doctor.WARN
    assert "still be starting" in check.text


def test_a_stopped_service_without_an_error_is_not_running(installation, monkeypatch):
    status, _asked = _running(
        installation,
        monkeypatch,
        [{"name": "rerank", "state": "stopped", "health": "down", "port": 8004, "up_s": 90}],
    )

    checks = doctor.run_checks(
        installation, [], run=_preflight(_svc("api")), which=_which({}), status=status
    )

    [check] = [c for c in checks if c.text.startswith("rerank ")]
    assert check.level == doctor.WARN
    assert check.text == "rerank is not running (stopped)."
    assert "still be starting" not in check.text
    assert "uv run polder logs" in check.fix


def test_an_older_run_all_without_last_error_still_names_a_service_that_stays_down(
    installation, monkeypatch
):
    status, _asked = _running(
        installation,
        monkeypatch,
        [{"name": "api", "state": "stays down", "health": "down", "port": 3000}],
    )

    checks = doctor.run_checks(
        installation, [], run=_preflight(_svc("api")), which=_which({}), status=status
    )

    [check] = [c for c in checks if c.text.startswith("api ")]
    assert check.level == doctor.PROBLEM
    assert "last error" not in check.text


def test_the_service_health_is_not_asked_when_polder_does_not_run(installation):
    def status(info: RunInfo) -> dict[str, Any]:
        raise AssertionError("no supervisor to ask")

    checks = doctor.run_checks(installation, [], run=_preflight(), which=_which({}), status=status)

    assert "Polder is not running." in [c.text for c in checks]


def test_when_run_all_cannot_check_the_error_is_shown(installation):
    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(rc=1, stderr="[run-all] ERROR: unknown profile 'x'\n"),
        which=_which({}),
    )

    assert any("[run-all] ERROR: unknown profile 'x'" in c.text for c in checks)


def test_the_doctor_command_prints_the_report_and_exits_1_on_a_problem(installation):
    lines: list[str] = []
    ctx = Context(
        load=lambda: installation,
        run=_preflight(_svc("api", busy=True)),
        out=lines.append,
        detect=lambda: None,
    )

    code = cli.main(["doctor", "--no-hardware"], ctx)

    assert lines[0].startswith("Polder doctor (")
    assert any(
        "[problem] port 3000 (api) is already taken by another program." in line for line in lines
    )
    assert code == 1


def test_a_checkout_gets_no_quarantine_advice_for_a_refused_library(installation, monkeypatch):
    # Only a bundle comes from a download that carries the mark; in a checkout the advice and the
    # "prints the command" sentence would both be wrong.
    error = "ImportError: code signature in <x.so> not valid for use in process: library load "
    error += "disallowed by system policy"
    status, _asked = _running(
        installation,
        monkeypatch,
        [{"name": "fusion", "state": "stays down", "health": "down", "last_error": error}],
    )

    checks = doctor.run_checks(
        installation,
        [],
        run=_preflight(_svc("api")),
        which=_which({}),
        status=status,
        platform="darwin",
    )

    [check] = [c for c in checks if c.text.startswith("fusion ")]
    assert check.fix.startswith("Correct what the error names, then run `uv run polder stop`")
    assert "quarantine" not in check.fix
    rendered = "\n".join(doctor.render([check])[0])
    assert "Fix: Fix" not in rendered
    assert "Fix: Correct what the error names" in rendered
