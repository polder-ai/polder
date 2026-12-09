"""Detection, validation and the stored choice of an installed LibreOffice (issue #239).

Offline: ``soffice`` is a small script the test writes into a temporary folder (POSIX only for
the tests that run it), and the machine is described by an injected environment, home folder
and directory listing. Nothing here needs LibreOffice.

    uv run pytest packages/sdk/tests/test_libreoffice.py -q
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import time
from pathlib import Path
from xml.etree import ElementTree

import pytest

from polder_sdk import libreoffice
from polder_sdk.libreoffice import Choice, LibreOfficeError

posix_only = pytest.mark.skipif(os.name == "nt", reason="the fake soffice is a shell script")

ANSWER = "LibreOffice 24.8.2.1 480(Build:1)"


def _script(folder: Path, body: str, name: str = "soffice", mode: int = 0o755) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    program = folder / name
    program.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    program.chmod(mode)
    return program


def _good(folder: Path, name: str = "soffice") -> Path:
    return _script(folder, f'echo "{ANSWER}"\n', name)


# ---------------------------------------------------------------------------
# Detection per operating system
# ---------------------------------------------------------------------------


def test_macos_looks_in_applications_and_the_users_applications():
    found = libreoffice.candidate_paths("Darwin", {}, "/Users/jan.example")
    assert found == [
        "/Applications/LibreOffice.app/Contents/MacOS/soffice",
        "/Users/jan.example/Applications/LibreOffice.app/Contents/MacOS/soffice",
    ]


def test_windows_looks_in_every_program_files_and_on_the_path():
    env = {
        "ProgramFiles": "C:\\Program Files",  # hygiene: allow
        "ProgramFiles(x86)": "C:\\Program Files (x86)",  # hygiene: allow
        "ProgramW6432": "C:\\Program Files",  # hygiene: allow
        "PATH": "C:\\Tools;relative\\bin;;D:\\LO\\program",  # hygiene: allow
    }
    found = libreoffice.candidate_paths("Windows", env, None)
    assert found[:2] == [
        "C:\\Program Files\\LibreOffice\\program\\soffice.exe",  # hygiene: allow
        "C:\\Program Files (x86)\\LibreOffice\\program\\soffice.exe",  # hygiene: allow
    ]
    assert "C:\\Tools\\soffice.exe" in found  # hygiene: allow
    assert "D:\\LO\\program\\soffice.exe" in found  # hygiene: allow
    assert not any(item.startswith("relative") for item in found)


def test_windows_without_program_files_variables_uses_the_default_folder():
    found = libreoffice.candidate_paths("Windows", {}, None)
    assert found == ["C:\\Program Files\\LibreOffice\\program\\soffice.exe"]  # hygiene: allow


def test_linux_looks_on_the_path_then_in_the_usual_folders_then_opt():
    env = {"PATH": "/usr/local/bin:relative:/usr/bin:"}
    found = libreoffice.candidate_paths(
        "Linux", env, None, glob=lambda pattern: ["/opt/libreoffice24.8"]
    )
    assert found == [
        "/usr/local/bin/soffice",
        "/usr/bin/soffice",
        "/usr/lib/libreoffice/program/soffice",
        "/usr/lib64/libreoffice/program/soffice",
        "/opt/libreoffice24.8/program/soffice",
    ]


def test_linux_asks_for_opt_libreoffice_only():
    asked: list[str] = []
    libreoffice.candidate_paths("Linux", {"PATH": ""}, None, glob=lambda p: asked.append(p) or [])
    assert asked == ["/opt/libreoffice*"]


def _only_under(folder: Path):
    """The real checks, but only for files under ``folder``: the test machine may have its own."""

    def check(path: str) -> Path:
        if not path.startswith(str(folder)):
            raise LibreOfficeError("outside the test")
        return libreoffice.check_binary(path)

    return check


@posix_only
def test_detect_keeps_what_passes_the_checks_and_resolves_links(tmp_path):
    bin_dir = tmp_path / "bin"
    real = _good(tmp_path / "opt" / "libreoffice24.8" / "program")
    bin_dir.mkdir()
    (bin_dir / "soffice").symlink_to(real)
    _good(tmp_path / "other", "not-soffice")  # wrong name: never a candidate
    found = libreoffice.detect(
        "Linux",
        {"PATH": f"{bin_dir}:{tmp_path / 'empty'}"},
        tmp_path,
        glob=lambda pattern: [str(real.parent.parent)],
        check=_only_under(tmp_path),
    )
    assert found == [os.path.realpath(real)]  # the link and the opt entry are one installation


def test_detect_finds_nothing_on_a_machine_without_libreoffice(tmp_path):
    found = libreoffice.detect(
        "Linux", {"PATH": str(tmp_path)}, tmp_path, glob=lambda p: [], check=_only_under(tmp_path)
    )
    assert found == []


def test_detect_uses_the_injected_check_for_another_operating_system():
    seen: list[str] = []

    def check(path: str) -> Path:
        seen.append(path)
        raise LibreOfficeError("no")

    assert libreoffice.detect("Darwin", {}, "/Users/jan.example", check=check) == []
    assert len(seen) == 2


# ---------------------------------------------------------------------------
# Static validation
# ---------------------------------------------------------------------------


@posix_only
def test_a_good_program_is_accepted_as_its_real_path(tmp_path):
    program = _good(tmp_path / "program")
    assert libreoffice.check_binary(str(program)) == Path(os.path.realpath(program))


@posix_only
@pytest.mark.parametrize("name", ["soffice", "soffice.bin"])
def test_the_accepted_names(tmp_path, name):
    assert libreoffice.check_binary(str(_good(tmp_path, name))).name == name


def test_an_empty_path_is_refused():
    for raw in ("", "   "):
        with pytest.raises(LibreOfficeError, match="no path"):
            libreoffice.check_binary(raw)


@pytest.mark.parametrize("raw", ["soffice", "./soffice", "program/soffice"])
def test_a_path_that_is_not_absolute_is_refused(raw):
    with pytest.raises(LibreOfficeError, match="absolute"):
        libreoffice.check_binary(raw)


@posix_only
@pytest.mark.parametrize(
    "name", ["bash", "libreoffice", "soffice.sh", "SOFFICE", "soffice.exe.txt"]
)
def test_another_name_is_refused(tmp_path, name):
    with pytest.raises(LibreOfficeError, match="must be named"):
        libreoffice.check_binary(str(_good(tmp_path, name)))


def test_a_missing_file_is_refused(tmp_path):
    with pytest.raises(LibreOfficeError, match="no LibreOffice program"):
        libreoffice.check_binary(str(tmp_path / "soffice"))


def test_a_folder_named_soffice_is_refused(tmp_path):
    (tmp_path / "soffice").mkdir()
    with pytest.raises(LibreOfficeError, match="not a file"):
        libreoffice.check_binary(str(tmp_path / "soffice"))


@posix_only
def test_a_file_that_cannot_be_executed_is_refused(tmp_path):
    program = _script(tmp_path, "exit 0\n", mode=0o644)
    if os.access(program, os.X_OK):
        pytest.skip("root can execute anything")
    with pytest.raises(LibreOfficeError, match="not executable"):
        libreoffice.check_binary(str(program))


@posix_only
@pytest.mark.parametrize("mode", [0o775, 0o757, 0o777])
def test_a_program_that_others_can_write_is_refused(tmp_path, mode):
    program = _good(tmp_path)
    program.chmod(mode)
    with pytest.raises(LibreOfficeError, match="changed by other users"):
        libreoffice.check_binary(str(program))


@posix_only
def test_a_folder_that_others_can_write_is_refused(tmp_path):
    folder = tmp_path / "shared"
    program = _good(folder)
    folder.chmod(0o777)
    try:
        with pytest.raises(LibreOfficeError, match="changed by other users"):
            libreoffice.check_binary(str(program))
    finally:
        folder.chmod(0o755)


@posix_only
def test_a_program_that_belongs_to_another_user_is_refused(tmp_path, monkeypatch):
    program = _good(tmp_path)
    if os.getuid() == 0:
        pytest.skip("root owns everything it is allowed to use")
    monkeypatch.setattr(os, "getuid", lambda: os.stat(program).st_uid + 1)
    with pytest.raises(LibreOfficeError, match="another user"):
        libreoffice.check_binary(str(program))


@posix_only
def test_a_link_to_a_file_with_another_name_is_refused(tmp_path):
    other = _good(tmp_path / "real", "bash")
    link = tmp_path / "soffice"
    link.symlink_to(other)
    with pytest.raises(LibreOfficeError, match="after its links are followed"):
        libreoffice.check_binary(str(link))


@posix_only
def test_a_link_to_soffice_bin_is_accepted_as_the_real_file(tmp_path):
    real = _good(tmp_path / "real", "soffice.bin")
    link = tmp_path / "soffice"
    link.symlink_to(real)
    assert libreoffice.check_binary(str(link)) == Path(os.path.realpath(real))


@posix_only
def test_a_bare_name_is_looked_up_on_the_path_only_when_allowed(tmp_path, monkeypatch):
    program = _good(tmp_path / "bin")
    monkeypatch.setenv("PATH", str(program.parent))
    assert libreoffice.check_binary("soffice", allow_bare=True) == Path(os.path.realpath(program))
    with pytest.raises(LibreOfficeError, match="absolute"):
        libreoffice.check_binary("soffice")
    monkeypatch.setenv("PATH", str(tmp_path / "nowhere"))
    with pytest.raises(LibreOfficeError, match="not found on the PATH"):
        libreoffice.check_binary("soffice", allow_bare=True)


@pytest.mark.skipif(os.name != "nt", reason="UNC paths")
@pytest.mark.parametrize("raw", ["\\\\files.example.test\\share\\soffice.exe"])
def test_a_network_share_is_refused(raw):
    with pytest.raises(LibreOfficeError, match="network share"):
        libreoffice.check_binary(raw)


def test_a_control_character_in_the_path_is_refused():
    with pytest.raises(LibreOfficeError, match="usable"):
        libreoffice.check_binary("/usr/bin/soffice\n--evil")


# ---------------------------------------------------------------------------
# The version
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("output", "version"),
    [
        ("LibreOffice 24.8.2.1 480(Build:1)\n", "24.8.2.1"),
        ("LibreOffice 7.6.4.1 60(Build:1)", "7.6.4.1"),
        ("warning: x\nLibreOffice 25.2.0 \n", "25.2.0"),
    ],
)
def test_the_version_is_read_from_the_answer(output, version):
    assert libreoffice.parse_version(output) == version


@pytest.mark.parametrize(
    "output", ["", "OpenOffice 4.1.15", "LibreOffice", "hello LibreOffice 7.6"]
)
def test_an_answer_that_is_not_libreoffice_is_refused(output):
    with pytest.raises(LibreOfficeError, match="did not answer like LibreOffice"):
        libreoffice.parse_version(output)


def test_versions_compare_as_numbers():
    assert libreoffice.version_tuple("24.8.2.1") > libreoffice.version_tuple("7.6.10")


@posix_only
def test_read_version_runs_the_program_with_a_private_profile_and_a_clean_environment(
    tmp_path, monkeypatch
):
    record = tmp_path / "record"
    program = _script(
        tmp_path / "program",
        f'echo "$@" > {record}\n'
        f'echo "py=${{PYTHONHOME}}${{PYTHONPATH}}" >> {record}\n'
        f"pwd >> {record}\n"
        f'echo "{ANSWER}"\n',
    )
    monkeypatch.setenv("PYTHONHOME", "/venv")
    monkeypatch.setenv("PYTHONPATH", "/venv/lib")
    assert libreoffice.read_version(program) == "24.8.2.1"
    args, python, cwd = record.read_text(encoding="utf-8").splitlines()
    assert "--version" in args.split()
    assert "--headless" in args.split()
    profile = [a for a in args.split() if a.startswith("-env:UserInstallation=file://")]
    assert len(profile) == 1
    assert str(tmp_path) not in profile[0]  # a throwaway folder
    assert python == "py="
    assert "polder-lo-check-" in cwd
    assert not Path(cwd).exists()  # removed again


@posix_only
def test_read_version_writes_the_hardening_settings_and_passes_only_allowed_variables(
    tmp_path, monkeypatch
):
    record = tmp_path / "record"
    program = _script(
        tmp_path / "program",
        'profile="${1#-env:UserInstallation=file://}"\n'
        f'cp "$profile/user/registrymodifications.xcu" {tmp_path / "xcu"}\n'
        f"env > {record}\n"
        f'echo "{ANSWER}"\n',
    )
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy.example.test:3128")
    monkeypatch.setenv("NO_PROXY", "localhost")
    monkeypatch.setenv("POLDER_ADMIN_TOKEN", "not-a-real-token")  # hygiene: allow
    assert libreoffice.read_version(program) == "24.8.2.1"
    names = {line.split("=", 1)[0] for line in record.read_text(encoding="utf-8").splitlines()}
    assert not [n for n in names if "PROXY" in n.upper() or "TOKEN" in n.upper()]
    assert "MacroSecurityLevel" in (tmp_path / "xcu").read_text(encoding="utf-8")


def test_the_profile_settings_turn_macros_links_and_recalculation_off(tmp_path):
    target = libreoffice.write_profile_settings(tmp_path / "profile")
    assert target == tmp_path / "profile" / "user" / "registrymodifications.xcu"
    xml = target.read_text(encoding="utf-8")
    ElementTree.fromstring(xml)  # well-formed
    settings = set(
        re.findall(
            r'oor:path="/org\.openoffice\.([^"]+)"><prop oor:name="(\w+)"[^>]*>'
            r"<value>(\w+)</value>",
            xml,
        )
    )
    assert settings == {
        ("Office.Common/Security/Scripting", "MacroSecurityLevel", "3"),
        ("Office.Common/Security/Scripting", "DisableMacrosExecution", "true"),
        ("Office.Common/Security/Scripting", "BlockUntrustedRefererLinks", "true"),
        ("Office.Writer/Content/Update", "Link", "2"),
        ("Office.Calc/Content/Update", "Link", "2"),
        ("Office.Calc/Formula/Load", "OOXMLRecalcMode", "1"),
        ("Office.Calc/Formula/Load", "ODFRecalcMode", "1"),
    }


def test_the_conversion_environment_is_an_allowlist():
    base = {
        "PATH": "/usr/bin",
        "HOME": "/home/jan.example",
        "TMPDIR": "/tmp",  # hygiene: allow
        "LANG": "C.UTF-8",
        "LC_ALL": "C",
        "SystemRoot": "C:\\Windows",  # hygiene: allow
        "HTTP_PROXY": "http://proxy.example.test",
        "https_proxy": "http://proxy.example.test",
        "ALL_PROXY": "x",
        "NO_PROXY": "x",
        "PYTHONHOME": "/venv",
        "PYTHONPATH": "/venv/lib",
        "GITHUB_TOKEN": "not-a-real-token",  # hygiene: allow
    }
    assert libreoffice.conversion_env(base) == {
        k: base[k] for k in ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "SystemRoot")
    }


@posix_only
def test_run_tree_captures_output_and_ends_the_whole_tree_on_a_timeout(tmp_path):
    result = libreoffice.run_tree(
        ["/bin/sh", "-c", "echo out; echo err >&2; exit 3"], cwd=tmp_path, env={}, timeout_s=10
    )
    assert (result.returncode, result.stdout, result.stderr) == (3, b"out\n", b"err\n")
    pid_file = tmp_path / "child.pid"
    with pytest.raises(subprocess.TimeoutExpired):
        libreoffice.run_tree(
            ["/bin/sh", "-c", f"sleep 60 & echo $! > {pid_file}; wait"],
            cwd=tmp_path,
            env={},
            timeout_s=0.5,
        )
    child = int(pid_file.read_text(encoding="utf-8").strip())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("the process the conversion started was left running")


@posix_only
def test_a_program_that_fails_or_answers_otherwise_is_refused(tmp_path):
    failing = _script(tmp_path / "a", f'echo "{ANSWER}"\nexit 3\n')
    with pytest.raises(LibreOfficeError, match="status 3"):
        libreoffice.read_version(failing)
    other = _script(tmp_path / "b", 'echo "something else"\n')
    with pytest.raises(LibreOfficeError, match="did not answer like LibreOffice"):
        libreoffice.read_version(other)


@posix_only
def test_a_program_that_does_not_answer_is_stopped_with_everything_it_started(tmp_path):
    pid_file = tmp_path / "child.pid"
    program = _script(tmp_path / "program", f"sleep 60 &\necho $! > {pid_file}\nwait\n")
    started = time.monotonic()
    with pytest.raises(LibreOfficeError, match=r"did not answer within 0\.5 s"):
        libreoffice.read_version(program, timeout_s=0.5)
    assert time.monotonic() - started < 10
    child = int(pid_file.read_text(encoding="utf-8").strip())
    for _ in range(50):
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        os.kill(child, 9)
        pytest.fail("the process the program started was left running")


@posix_only
def test_validate_checks_before_it_runs(tmp_path):
    marker = tmp_path / "ran"
    program = _script(tmp_path / "program", f'touch {marker}\necho "{ANSWER}"\n', "not-soffice")
    with pytest.raises(LibreOfficeError):
        libreoffice.validate(str(program))
    assert not marker.exists()
    good = _good(tmp_path / "ok")
    assert libreoffice.validate(str(good)) == libreoffice.Validated(
        os.path.realpath(good), "24.8.2.1"
    )


# ---------------------------------------------------------------------------
# The stored choice
# ---------------------------------------------------------------------------


def test_the_choice_file_sits_next_to_the_agent_config(tmp_path):
    assert libreoffice.choice_file(tmp_path / "x" / "config.yaml") == (
        tmp_path / "x" / "libreoffice.json"
    )


def test_where_the_agent_config_is(tmp_path):
    root = tmp_path / "checkout"
    assert libreoffice.agent_config_path({}, root) == root / "agents/filesystem/config.yaml"
    data = tmp_path / "data"
    assert libreoffice.agent_config_path({"POLDER_DATA_DIR": str(data)}, root) == (
        data / "config/agents/filesystem/config.yaml"
    )
    named = tmp_path / "mine" / "c.yaml"
    env = {"POLDER_DATA_DIR": str(data), "POLDER_FILESYSTEM_CONFIG": str(named)}
    assert libreoffice.agent_config_path(env, root) == named


def test_a_failed_write_keeps_the_old_choice_and_leaves_no_temporary_file(tmp_path, monkeypatch):
    file = tmp_path / "libreoffice.json"
    libreoffice.write_choice(file, Choice(enabled=False))

    def broken(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr(libreoffice.os, "fsync", broken)
    with pytest.raises(OSError, match="disk full"):
        libreoffice.write_choice(file, Choice(enabled=True, path="/x/soffice", version="1.2"))
    monkeypatch.undo()
    assert libreoffice.read_choice(file) == Choice(enabled=False)
    assert [p.name for p in tmp_path.iterdir()] == ["libreoffice.json"]


def test_a_choice_survives_a_round_trip_and_is_private(tmp_path):
    file = tmp_path / "new-folder" / "libreoffice.json"
    choice = Choice(enabled=True, path="/opt/lo/program/soffice", version="24.8.2.1")
    libreoffice.write_choice(file, choice)
    assert libreoffice.read_choice(file) == choice
    assert not list(file.parent.glob(".*tmp"))
    if os.name != "nt":
        assert file.stat().st_mode & 0o077 == 0
    libreoffice.write_choice(file, Choice(enabled=False))
    assert libreoffice.read_choice(file) == Choice(enabled=False)


def test_no_file_means_no_choice(tmp_path):
    assert libreoffice.read_choice(tmp_path / "libreoffice.json") is None


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        json.dumps({"schema_version": 2, "enabled": False}),
        json.dumps({"schema_version": 1, "enabled": "yes", "path": "/x"}),
        json.dumps({"schema_version": 1, "enabled": True, "path": ""}),
        json.dumps({"schema_version": 1, "enabled": True, "path": 3}),
        json.dumps({"schema_version": 1, "enabled": False, "path": "x" * 10_000}),
    ],
)
def test_a_damaged_choice_raises(tmp_path, content):
    file = tmp_path / "libreoffice.json"
    file.write_text(content, encoding="utf-8")
    with pytest.raises(LibreOfficeError, match="not a valid LibreOffice choice"):
        libreoffice.read_choice(file)


@posix_only
def test_enable_stores_the_validated_real_path_and_version(tmp_path):
    program = _good(tmp_path / "program")
    file = tmp_path / "cfg" / "libreoffice.json"
    choice = libreoffice.enable(file, str(program))
    assert choice == Choice(True, os.path.realpath(program), "24.8.2.1")
    assert libreoffice.read_choice(file) == choice


@posix_only
def test_enable_stores_nothing_for_a_path_that_is_refused(tmp_path):
    file = tmp_path / "libreoffice.json"
    libreoffice.write_choice(file, Choice(enabled=False))
    with pytest.raises(LibreOfficeError):
        libreoffice.enable(file, str(_good(tmp_path / "p", "not-soffice")))
    assert libreoffice.read_choice(file) == Choice(enabled=False)


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


@posix_only
def test_the_command_line_enables_shows_and_disables(tmp_path, capsys):
    config = tmp_path / "cfg" / "config.yaml"
    program = _good(tmp_path / "program")
    args = ["--config", str(config), "--json"]
    assert libreoffice.main([*args, "enable", str(program)]) == 0
    assert json.loads(capsys.readouterr().out)["version"] == "24.8.2.1"
    assert libreoffice.main([*args, "status"]) == 0
    assert json.loads(capsys.readouterr().out)["enabled"] is True
    assert libreoffice.main([*args, "disable"]) == 0
    capsys.readouterr()
    assert libreoffice.read_choice(libreoffice.choice_file(config)) == Choice(enabled=False)


def test_the_command_line_reports_a_refused_path(tmp_path, capsys):
    config = tmp_path / "config.yaml"
    assert libreoffice.main(["--config", str(config), "enable", "soffice"]) == 1
    assert "absolute" in capsys.readouterr().err
    assert not libreoffice.choice_file(config).exists()
