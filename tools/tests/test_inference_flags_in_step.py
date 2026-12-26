"""The three ways to start the inference server pass the same llama-server flags.

``tools/run-all.yaml`` (quickstart), ``deploy/systemd`` (Linux) and
``deploy/windows/install-as-task.ps1`` (Windows) each spell the command out themselves. A flag
changed in one and not the others would silently turn thinking back on (Qwen3.x templates think
unless told otherwise), let the prompt cache grow past its cap, or drop a hardening flag on one
platform only. The quickstart's hardening flags live in ``tools/run-all.py``. The installed
tiers also start through ``tools/llama-key.py``, which gives llama-server its API key.

Offline: reads the files in the repository, starts nothing.

    uv run pytest tools/tests/test_inference_flags_in_step.py -q
"""

from __future__ import annotations

import ast
import re
import shlex
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
RUN_ALL_YAML = REPO_ROOT / "tools" / "run-all.yaml"
RUN_ALL_PY = REPO_ROOT / "tools" / "run-all.py"
SYSTEMD_DIR = REPO_ROOT / "deploy" / "systemd"
WINDOWS_TASK = REPO_ROOT / "deploy" / "windows" / "install-as-task.ps1"

# Flags every path must pass with the same value. Host, port, model, context, and threads differ
# on purpose (ports per tier, the quickstart takes model and context from the profile).
SHARED_FLAGS = (
    "--n-predict",
    "--cache-ram",
    "--log-disable",
    "--jinja",
    "--reasoning",
    "--no-chat-input-special",
    "--no-slots",
    "--no-ui",
    "--no-cors-credentials",
)

# The old way to turn thinking off; llama.cpp b11803 deprecates it.
DEPRECATED_FLAGS = ("--chat-template-kwargs",)


def _flags(argv: list[str]) -> dict[str, str]:
    """Map each ``--flag`` in ``argv`` to its value ("" for a switch)."""
    flags: dict[str, str] = {}
    for i, token in enumerate(argv):
        if not token.startswith("--"):
            continue
        nxt = argv[i + 1] if i + 1 < len(argv) else ""
        flags[token] = "" if nxt.startswith("--") else nxt
    return flags


def _run_all_flags() -> dict[str, str]:
    services = yaml.safe_load(RUN_ALL_YAML.read_text(encoding="utf-8"))["services"]
    source = RUN_ALL_PY.read_text(encoding="utf-8")
    hardening = re.search(r"^LLAMA_SERVER_HARDENING_ARGS = (\(.*?\))", source, re.M | re.S)
    assert hardening, "no LLAMA_SERVER_HARDENING_ARGS in run-all.py"
    # Same order as run-all's argv: the hardening flags, then extra_args.
    argv = [*ast.literal_eval(hardening.group(1)), *services["inference"]["extra_args"]]
    return _flags([str(a) for a in argv])


def _env_file(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            key, _, value = line.partition("=")
            env[key] = shlex.split(value)[0] if value else ""
    return env


def _systemd_command(unit: str) -> str:
    block = re.search(r"^ExecStart=(.*?)(?:\n(?!\s)|\Z)", unit, re.M | re.S)
    assert block, "no ExecStart= in the systemd unit"
    return block.group(1).replace("\\\n", " ")


def _systemd_flags(tier: str) -> dict[str, str]:
    unit = (SYSTEMD_DIR / "polder-inference@.service").read_text(encoding="utf-8")
    command = _systemd_command(unit)
    # Environment= lines are defaults; values from the EnvironmentFile win (systemd's rule).
    env = dict(re.findall(r"^Environment=(\w+)=(\S*)$", unit, re.M))
    env.update(_env_file(SYSTEMD_DIR / f"inference-{tier}.env"))
    expanded = re.sub(r"\$\{(\w+)\}", lambda m: env[m.group(1)], command)
    return _flags(shlex.split(expanded))


def _windows_flags() -> dict[str, str]:
    script = WINDOWS_TASK.read_text(encoding="utf-8")
    defaults = dict(re.findall(r"\[(?:int|string)\]\$(\w+) = '?([^',\r\n]*)'?", script))
    block = re.search(r"\$server = @\((.*?)\n\s*\) -join", script, re.S)
    assert block, "no $server = @(...) list in install-as-task.ps1"
    argv: list[str] = []
    for line in block.group(1).splitlines():
        line = line.strip().rstrip(",")
        if not line:
            continue
        # Drop the PowerShell quoting, then substitute the parameters' default values.
        if line[0] in "'\"" and line[-1] == line[0]:
            line = line[1:-1]
        line = re.sub(r"\$(\w+)", lambda m: defaults.get(m.group(1), m.group(0)), line)
        argv.extend(line.split(" "))
    return _flags(argv)


def _all_paths() -> dict[str, dict[str, str]]:
    return {
        "run-all": _run_all_flags(),
        "systemd strict": _systemd_flags("strict"),
        "systemd general": _systemd_flags("general"),
        "windows": _windows_flags(),
    }


def test_every_path_passes_the_same_shared_flags():
    paths = _all_paths()
    reference = {flag: paths["run-all"].get(flag) for flag in SHARED_FLAGS}

    for name, flags in paths.items():
        assert {flag: flags.get(flag) for flag in SHARED_FLAGS} == reference, name


def test_reasoning_is_off_and_the_prompt_cache_is_capped_everywhere():
    for name, flags in _all_paths().items():
        assert flags.get("--reasoning") == "off", name
        assert flags.get("--cache-ram") == "1024", name


def test_the_installed_servers_bind_to_loopback_only():
    # run-all sets the host outside extra_args, so only the install paths are checked here.
    for name in ("systemd strict", "systemd general", "windows"):
        assert _all_paths()[name].get("--host") == "127.0.0.1", name


def test_the_systemd_tiers_start_through_the_key_tool():
    unit = (SYSTEMD_DIR / "polder-inference@.service").read_text(encoding="utf-8")

    assert _systemd_command(unit).split()[:5] == [
        "/opt/polder/.venv/bin/python",
        "/opt/polder/tools/llama-key.py",
        "run",
        "--",
        "/opt/polder/runtime/llama.cpp/current/llama-server",
    ]


def test_the_windows_tasks_start_through_the_key_tool_and_the_key_is_made_first():
    script = WINDOWS_TASK.read_text(encoding="utf-8")

    assert r"$KeyTool = Join-Path $RepoRoot 'tools\llama-key.py'" in script
    assert '$arguments = "`"$KeyTool`" run --verify `"$ModelName`" -- $server"' in script
    assert "New-ScheduledTaskAction -Execute $Python -Argument $arguments" in script
    # Stopping a task ends its action only, so no shell stands between the task and the tool.
    assert "cmd.exe" not in script
    assert script.index("@($KeyTool, 'create')") < script.index("& $Python @keyArgs")
    assert script.index("& $Python @keyArgs") < script.index("Register-InferenceTier -Name")


def test_no_path_passes_a_key_on_the_command_line():
    for name, flags in _all_paths().items():
        assert not [flag for flag in flags if flag.startswith("--api-key")], name


def test_no_path_uses_the_deprecated_chat_template_kwargs_flag():
    for name, flags in _all_paths().items():
        for flag in DEPRECATED_FLAGS:
            assert flag not in flags, f"{name} still passes {flag}"


def test_the_two_systemd_tiers_agree_except_for_the_port():
    strict, general = (
        _env_file(SYSTEMD_DIR / "inference-strict.env"),
        _env_file(SYSTEMD_DIR / "inference-general.env"),
    )

    assert strict.keys() == general.keys()
    assert {k for k in strict if strict[k] != general[k]} == {"POLDER_INFERENCE_PORT"}
