"""``tools/llama-key.py``: the API key of the installed inference tiers (ADR 0026).

``create`` keeps a key, replaces it only on request, and never prints it. ``run`` starts a
program with the key in its environment and none of the variables that could change how a
llama-server runs, and starts nothing without a usable key or, with ``--verify``, without a model
that passes its check. A Python one-liner stands in for llama-server; the tool itself runs as a
process, as systemd and the scheduled tasks run it.

    uv run pytest tools/tests/test_llama_key_tool.py -q
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from polder_sdk import runfile
from polder_sdk.llama_key import ENV_KEY_FILE, read_key, write_key

TOOL = Path(__file__).resolve().parent.parent / "llama-key.py"
KEY = "test-key-not-a-secret"
# Prints its environment, its arguments and its pid, then exits with a code of its own.
SERVER = (
    "import json, os, sys; "
    "print(json.dumps({'env': dict(os.environ), 'argv': sys.argv[1:], 'pid': os.getpid()})); "
    "sys.exit(7)"
)
# Loads the tool from its path, points it at another model check and calls main(). A process of
# its own, because main() replaces the process on Linux and macOS.
DRIVER = """
import importlib.util, pathlib, sys
tool, check = pathlib.Path(sys.argv[1]), pathlib.Path(sys.argv[2])
sys.path.insert(0, str(tool.parent))
spec = importlib.util.spec_from_file_location("llama_key_tool", tool)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
module.DOWNLOAD_MODELS = check
sys.exit(module.main(sys.argv[3:]))
"""
# Stands in for download-models.py: records how it was called, next to itself.
CHECK = """
import json, os, pathlib, sys
record = {"argv": sys.argv[1:], "env": dict(os.environ)}
pathlib.Path(__file__).with_suffix(".json").write_text(json.dumps(record), encoding="utf-8")
"""
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX modes, groups and exec")


def _readers() -> list[str]:
    return [runfile.current_user_sid()] if sys.platform == "win32" else []


def _overwrite(path: Path, content: bytes) -> None:
    """Replace what is in the key file and keep who may read it. On Windows its readers may not
    write to it, so the account that owns it takes that right first."""
    if sys.platform == "win32":
        grant = f"*{runfile.current_user_sid()}:F"
        command = [runfile.system_icacls(), str(path), "/grant", grant]
        subprocess.run(command, capture_output=True, timeout=60, check=True)
    with path.open("wb") as out:
        out.write(content)


def _tool(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOL), *args],
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )


def _create(*args: str) -> subprocess.CompletedProcess[str]:
    readers = [part for sid in _readers() for part in ("--reader", sid)]
    return _tool("create", *readers, *args)


@pytest.fixture
def path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Where the tool looks for the key; nothing is there yet."""
    file = tmp_path / "keys with a space" / "llama-api-key"
    monkeypatch.setenv(ENV_KEY_FILE, str(file))
    return file


# --- create -----------------------------------------------------------------------------------


def test_create_keeps_the_key_and_only_rotate_replaces_it(path: Path) -> None:
    keys: list[str] = []
    output = ""
    for option, said in (((), "new key"), ((), "kept the key"), (("--rotate",), "new key")):
        done = _create(*option)
        assert done.returncode == 0, done.stderr
        assert said in done.stdout
        assert "restart the inference tiers, then Polder" in done.stdout
        output += done.stdout + done.stderr
        keys.append(read_key(path))

    first, kept, rotated = keys
    assert first
    assert kept == first
    assert rotated != first
    assert first not in output
    assert rotated not in output


@posix_only
def test_create_sets_the_permissions_again(path: Path) -> None:
    import grp

    write_key(path, KEY)
    done = _create("--group", grp.getgrgid(os.getegid()).gr_name)

    assert done.returncode == 0, done.stderr
    assert stat.S_IMODE(path.stat().st_mode) == 0o640
    assert read_key(path) == KEY


def test_create_replaces_an_unusable_file_only_with_rotate(path: Path) -> None:
    write_key(path, KEY, readers=_readers())
    _overwrite(path, b"CONTENT-that-is no key\n")

    refused = _create()

    assert refused.returncode == 1
    assert "--rotate" in refused.stderr
    assert "CONTENT" not in refused.stdout + refused.stderr
    assert path.read_text(encoding="utf-8").startswith("CONTENT")
    assert _create("--rotate").returncode == 0
    assert read_key(path)


def test_create_refuses_the_option_of_the_other_system(path: Path) -> None:
    option = ("--group", "polder") if sys.platform == "win32" else ("--reader", "S-1-5-21-1")

    assert _tool("create", *option).returncode == 2
    assert not path.exists()


# --- run --------------------------------------------------------------------------------------


def test_run_starts_the_program_with_the_key_and_a_clean_environment(path: Path) -> None:
    write_key(path, KEY, readers=_readers())

    done = _tool(
        *("run", "--", sys.executable, "-c", SERVER, "--model", "a file.gguf", "--", "-h"),
        LLAMA_ARG_TOOLS="all",
        llama_arg_x="1",
        LLAMA_API_KEY="stale-key-of-the-shell",
        POLDER_LLAMA_API_KEY="stale-key-of-run-all",
        POLDER_TEST_KEPT="1",
    )

    assert done.returncode == 7, done.stderr
    child = json.loads(done.stdout)
    assert child["argv"] == ["--model", "a file.gguf", "--", "-h"]
    assert child["env"]["LLAMA_API_KEY"] == KEY
    assert child["env"]["POLDER_TEST_KEPT"] == "1"
    assert "POLDER_LLAMA_API_KEY" not in child["env"]
    assert not [name for name in child["env"] if name.upper().startswith("LLAMA_ARG_")]
    assert KEY not in done.stderr


def test_run_checks_the_model_without_the_key_and_then_starts_the_program(
    path: Path, tmp_path: Path
) -> None:
    write_key(path, KEY, readers=_readers())
    check = tmp_path / "check.py"
    check.write_text(CHECK, encoding="utf-8")
    record = check.with_suffix(".json")
    server = (
        "import json, os, sys; "
        f"print(json.dumps({{'checked': os.path.exists({str(record)!r}), "
        "'key': os.environ['LLAMA_API_KEY']})); "
        "sys.exit(7)"
    )

    done = subprocess.run(
        [
            *(sys.executable, "-c", DRIVER, str(TOOL), str(check)),
            *("run", "--verify", "a-model", "--", sys.executable, "-c", server),
        ],
        env={
            **os.environ,
            "LLAMA_API_KEY": "stale-key-of-the-shell",
            "POLDER_LLAMA_API_KEY": "stale-key-of-run-all",
            "LLAMA_ARG_TOOLS": "all",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        check=False,
    )

    assert done.returncode == 7, done.stderr
    assert json.loads(done.stdout) == {"checked": True, "key": KEY}
    called = json.loads(record.read_text(encoding="utf-8"))
    assert called["argv"] == ["verify", "--only", "a-model"]
    names = {name.upper() for name in called["env"]}
    assert not names & {"LLAMA_API_KEY", "POLDER_LLAMA_API_KEY", "LLAMA_ARG_TOOLS"}
    assert KEY not in called["env"].values()


@pytest.mark.parametrize("model", ["no-such-model", ""])
def test_run_starts_nothing_when_the_model_check_fails(
    path: Path, tmp_path: Path, model: str
) -> None:
    write_key(path, KEY, readers=_readers())
    marker = tmp_path / "started"
    program = f"open({str(marker)!r}, 'w').close()"

    done = _tool("run", "--verify", model, "--", sys.executable, "-c", program)

    assert done.returncode == 1, done.stderr
    assert "did not pass its check" in done.stderr
    assert KEY not in done.stdout + done.stderr
    assert not marker.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="Windows job objects")
@pytest.mark.parametrize("child", ["model check", "program"])
def test_ending_the_tool_ends_its_child(path: Path, tmp_path: Path, child: str) -> None:
    write_key(path, KEY, readers=_readers())
    sleeper = "import time; print('started', flush=True); time.sleep(90)"
    if child == "program":
        arguments = [str(TOOL), "run", "--", sys.executable, "-c", sleeper]
    else:
        check = tmp_path / "check.py"
        check.write_text(sleeper, encoding="utf-8")
        arguments = [
            *("-c", DRIVER, str(TOOL), str(check)),
            *("run", "--verify", "a-model", "--", sys.executable, "-c", "pass"),
        ]

    with subprocess.Popen(
        [sys.executable, *arguments], stdout=subprocess.PIPE, text=True
    ) as process:
        assert process.stdout
        assert process.stdout.readline().strip() == "started"
        process.kill()
        # The pipe closes only when the child, which holds it too, is gone.
        process.communicate(timeout=30)


@posix_only
def test_run_becomes_the_program(path: Path) -> None:
    write_key(path, KEY)
    with subprocess.Popen(
        [sys.executable, str(TOOL), "run", "--", sys.executable, "-c", SERVER],
        stdout=subprocess.PIPE,
        text=True,
    ) as process:
        output, _ = process.communicate(timeout=60)

    assert json.loads(output)["pid"] == process.pid, "systemd supervises llama-server itself"


@pytest.mark.parametrize("content", [None, "", "# only a comment\n"])
def test_run_starts_nothing_without_a_usable_key(
    path: Path, tmp_path: Path, content: str | None
) -> None:
    if content is not None:
        write_key(path, KEY, readers=_readers())
        _overwrite(path, content.encode())

    _starts_nothing(tmp_path)


@posix_only
def test_run_starts_nothing_with_a_key_others_can_read(path: Path, tmp_path: Path) -> None:
    write_key(path, KEY)
    path.chmod(0o644)

    _starts_nothing(tmp_path)


def _starts_nothing(tmp_path: Path) -> None:
    marker = tmp_path / "started"
    program = f"open({str(marker)!r}, 'w').close()"

    done = _tool("run", "--", sys.executable, "-c", program)

    assert done.returncode == 1
    assert "[llama-key] ERROR" in done.stderr
    assert "install-as-task.ps1" in done.stderr or "llama-key.py create" in done.stderr
    assert KEY not in done.stderr
    assert not marker.exists()


def test_run_reports_a_program_that_cannot_start(path: Path, tmp_path: Path) -> None:
    write_key(path, KEY, readers=_readers())

    done = _tool("run", "--", str(tmp_path / "no-such-server"))

    assert done.returncode == 1
    assert "could not be started" in done.stderr
    assert "Traceback" not in done.stderr


def test_run_needs_a_program(path: Path) -> None:
    assert _tool("run", "--").returncode == 2
