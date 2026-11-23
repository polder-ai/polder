"""Tests for the supervisor's run file (run.json): location, owner-only writes, staleness.

uv run pytest packages/sdk/tests/test_runfile.py -q
"""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import sys
from pathlib import Path

import pytest

from polder_sdk import runfile
from polder_sdk.runfile import RunFileError, RunInfo

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


def _info(**overrides: object) -> RunInfo:
    values: dict[str, object] = {"pid": os.getpid(), "port": 40123, "token": "t" * 43}
    values.update(overrides)
    return RunInfo(**values)  # type: ignore[arg-type]


def test_the_run_file_sits_next_to_state_json_in_the_data_dir(tmp_path):
    data = tmp_path / "Polder"
    env = {"POLDER_DATA_DIR": str(data)}

    assert runfile.run_file(env, root=tmp_path / "repo") == data / "run.json"


def test_without_a_data_dir_the_run_file_sits_in_the_checkouts_data_folder(tmp_path):
    assert runfile.run_file({}, root=tmp_path) == tmp_path / "data" / "run.json"


def test_a_relative_data_dir_is_refused():
    with pytest.raises(ValueError, match="absolute"):
        runfile.run_file({"POLDER_DATA_DIR": "relative/dir"}, root=Path("/"))


def test_write_then_read_gives_the_same_info(tmp_path):
    path = tmp_path / "data" / "run.json"
    info = _info(profile="cpu-16gb", gateway_url="http://127.0.0.1:3000/", detached=True)

    runfile.write_run_file(path, info)

    assert runfile.read_run_file(path) == info
    assert json.loads(path.read_text(encoding="utf-8"))["version"] == runfile.RUN_FILE_VERSION
    assert [p.name for p in path.parent.iterdir()] == ["run.json"], "no temporary file left"


@posix_only
def test_the_run_file_and_a_new_folder_are_owner_only(tmp_path):
    previous = os.umask(0o002)  # a permissive umask must not leak the token
    try:
        path = tmp_path / "new" / "run.json"
        runfile.write_run_file(path, _info())
    finally:
        os.umask(previous)

    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert runfile.private_file_problems(path) == []


@posix_only
def test_a_run_file_others_can_read_is_reported(tmp_path):
    path = tmp_path / "run.json"
    runfile.write_run_file(path, _info())
    os.chmod(path, 0o644)

    assert "644" in runfile.private_file_problems(path)[0]


def test_launch_id_round_trips(tmp_path):
    path = tmp_path / "run.json"
    info = _info(launch_id="ab" * 16)

    runfile.write_run_file(path, info)

    assert json.loads(path.read_text(encoding="utf-8"))["launch_id"] == "ab" * 16
    assert runfile.read_run_file(path) == info


def _write_raw(path: Path, raw: dict[str, object]) -> None:
    path.write_text(json.dumps(raw), encoding="utf-8")
    os.chmod(path, 0o600)


def test_a_run_file_without_launch_id_still_reads(tmp_path):
    # Written by a run-all from before the field: same version, no launch_id.
    path = tmp_path / "run.json"
    raw = _info().to_dict()
    del raw["launch_id"]
    _write_raw(path, raw)

    read = runfile.read_run_file(path)

    assert read is not None
    assert read.launch_id == ""
    assert read.pid == os.getpid()


@pytest.mark.parametrize(
    "launch_id",
    ["AB" * 16, "ab" * 15, "a" * 129, "g" * 32, 12345678901234567890123456789012, None, ["ab"]],
    ids=["upper-case", "too-short", "too-long", "not-hex", "number", "null", "list"],
)
def test_an_invalid_launch_id_is_ignored(tmp_path, launch_id):
    path = tmp_path / "run.json"
    _write_raw(path, _info().to_dict() | {"launch_id": launch_id})

    read = runfile.read_run_file(path)

    assert read is not None
    assert read.launch_id == ""


def test_session_and_groups_round_trip(tmp_path):
    path = tmp_path / "run.json"
    groups = (runfile.RunGroup("inference", 4301), runfile.RunGroup("api", 4377))
    info = _info(session=True, groups=groups)

    runfile.write_run_file(path, info)

    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["session"] is True
    assert written["groups"] == [
        {"name": "inference", "pgid": 4301},
        {"name": "api", "pgid": 4377},
    ]
    assert runfile.read_run_file(path) == info


def test_a_run_file_without_session_and_groups_reads_with_the_defaults(tmp_path):
    # Written by a run-all from before the fields (or on Windows): no cleanup after a crash.
    path = tmp_path / "run.json"
    raw = _info().to_dict()
    del raw["session"], raw["groups"], raw["boot"]
    _write_raw(path, raw)

    read = runfile.read_run_file(path)

    assert read is not None
    assert (read.session, read.groups, read.boot) == (False, (), "")


def test_the_boot_round_trips(tmp_path):
    path = tmp_path / "run.json"
    info = _info(session=True, boot="darwin:0F8A1B2C-3D4E-5F60-7182-93A4B5C6D7E8")

    runfile.write_run_file(path, info)

    assert runfile.read_run_file(path) == info


@pytest.mark.parametrize(
    "boot",
    [
        "",
        "7d2f3c1e-0b1a-4c5d",
        "linux:",
        "linux:abc def",
        "linux:abc\x1b[2J",
        "LINUX:abc",
        "linux:" + "a" * 200,
        12345,
        None,
        ["linux:abc"],
    ],
    ids=repr,
)
def test_an_invalid_boot_reads_as_unknown(tmp_path, boot):
    path = tmp_path / "run.json"
    _write_raw(path, _info().to_dict() | {"session": True, "boot": boot})

    read = runfile.read_run_file(path)

    assert read is not None
    assert read.boot == ""


@pytest.mark.parametrize(
    "session", [1, "true", None, [True], {"on": True}], ids=["int", "str", "null", "list", "dict"]
)
def test_a_session_that_is_not_a_bool_reads_as_false(tmp_path, session):
    path = tmp_path / "run.json"
    _write_raw(path, _info().to_dict() | {"session": session})

    read = runfile.read_run_file(path)

    assert read is not None
    assert read.session is False


def test_invalid_group_entries_are_dropped(tmp_path):
    path = tmp_path / "run.json"
    groups: list[object] = [
        {"name": "inference", "pgid": 4301},
        {"name": "init", "pgid": 1},
        {"name": "zero", "pgid": 0},
        {"name": "negative", "pgid": -4302},
        {"name": "flag", "pgid": True},
        {"name": "text", "pgid": "4303"},
        {"name": "float", "pgid": 4304.0},
        {"name": "huge", "pgid": 2**31},
        {"name": "esc\x1b[2J", "pgid": 4305},
        {"name": "x" * 65, "pgid": 4306},
        {"name": "", "pgid": 4307},
        {"name": 4308, "pgid": 4308},
        {"pgid": 4309},
        ["api", 4310],
        "api",
        {"name": "api", "pgid": 4377},
    ]
    _write_raw(path, _info().to_dict() | {"session": True, "groups": groups})

    read = runfile.read_run_file(path)

    assert read is not None
    assert read.groups == (runfile.RunGroup("inference", 4301), runfile.RunGroup("api", 4377))


@pytest.mark.parametrize("groups", [{"api": 4377}, "api", 4377, None], ids=repr)
def test_groups_that_are_not_a_list_read_as_none(tmp_path, groups):
    path = tmp_path / "run.json"
    _write_raw(path, _info().to_dict() | {"session": True, "groups": groups})

    read = runfile.read_run_file(path)

    assert read is not None
    assert read.groups == ()


def test_more_than_64_groups_are_refused_as_a_whole(tmp_path):
    path = tmp_path / "run.json"
    many = [{"name": f"s{n}", "pgid": 5000 + n} for n in range(65)]
    _write_raw(path, _info().to_dict() | {"session": True, "groups": many})

    read = runfile.read_run_file(path)

    assert read is not None
    assert read.groups == ()
    _write_raw(path, _info().to_dict() | {"session": True, "groups": many[:64]})
    assert len(runfile.read_run_file(path).groups) == 64  # type: ignore[union-attr]


def test_the_token_is_not_in_the_repr():
    assert "t" * 43 not in repr(_info())


def test_a_missing_run_file_reads_as_none(tmp_path):
    assert runfile.read_run_file(tmp_path / "run.json") is None


@pytest.mark.parametrize(
    "content",
    [
        "not json",
        "[]",
        '{"version": 99, "pid": 1, "port": 2, "token": "x"}',
        '{"version": 1, "pid": 0, "port": 2, "token": "x"}',
        '{"version": 1, "pid": 1, "port": 70000, "token": "x"}',
        '{"version": 1, "pid": 1, "port": 2, "token": ""}',
        '{"version": 1, "pid": true, "port": 2, "token": "x"}',
    ],
)
def test_an_invalid_run_file_is_an_error(tmp_path, content):
    path = tmp_path / "run.json"
    path.write_text(content, encoding="utf-8")
    os.chmod(path, 0o600)  # owner-only, so the content is what is refused

    with pytest.raises(RunFileError) as refused:
        runfile.read_run_file(path)
    assert not isinstance(refused.value, runfile.RunFileUnsafe)


def test_a_supervisor_removes_only_its_own_run_file(tmp_path):
    path = tmp_path / "run.json"
    runfile.write_run_file(path, _info(pid=4242))

    assert runfile.remove_run_file(path, pid=1234) is False
    assert path.exists(), "a newer supervisor's file stays"
    assert runfile.remove_run_file(path, pid=4242, token="another run") is False
    assert path.exists(), "same pid, other token: a newer run that reused the pid"
    assert runfile.remove_run_file(path, pid=4242, token="t" * 43) is True
    assert not path.exists()
    assert runfile.remove_run_file(path) is False


def test_this_process_is_alive_and_a_finished_one_is_not():
    child = subprocess.run(
        [sys.executable, "-c", "import os; print(os.getpid())"],
        capture_output=True,
        text=True,
        check=True,
    )

    assert runfile.pid_alive(os.getpid()) is True
    assert runfile.pid_alive(int(child.stdout)) is False
    assert runfile.pid_alive(0) is False


def test_a_supervisor_is_reachable_only_while_its_port_listens():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        assert runfile.supervisor_reachable(_info(port=port)) is True
    assert runfile.supervisor_reachable(_info(port=port)) is False


def test_a_run_file_of_a_process_that_is_gone_is_stale(monkeypatch):
    monkeypatch.setattr(runfile, "pid_alive", lambda pid: False)

    assert runfile.supervisor_reachable(_info()) is False


# ---------------------------------------------------------------------------
# A planted or foreign run file is refused
# ---------------------------------------------------------------------------


@posix_only
def test_a_run_file_others_can_read_is_refused_as_unsafe(tmp_path):
    path = tmp_path / "run.json"
    runfile.write_run_file(path, _info())
    os.chmod(path, 0o640)

    with pytest.raises(runfile.RunFileUnsafe, match="mode 640"):
        runfile.read_run_file(path)
    assert runfile.remove_run_file(path, pid=os.getpid()) is False
    assert path.exists(), "an unsafe file is left for the user to inspect"


@posix_only
def test_a_run_file_of_another_user_is_refused(tmp_path, monkeypatch):
    path = tmp_path / "run.json"
    runfile.write_run_file(path, _info())
    other_user = os.getuid() + 1
    monkeypatch.setattr(runfile.os, "getuid", lambda: other_user)

    with pytest.raises(runfile.RunFileUnsafe, match="not owned by you"):
        runfile.read_run_file(path)


@posix_only
def test_a_symlinked_run_file_is_refused(tmp_path):
    target = tmp_path / "elsewhere.json"
    runfile.write_run_file(target, _info())
    link = tmp_path / "run.json"
    link.symlink_to(target)

    with pytest.raises(runfile.RunFileUnsafe):
        runfile.read_run_file(link)


@pytest.mark.parametrize(
    "gateway",
    [
        "file:///C:/Windows/System32/calc.exe",
        "http://example.com:3000/",
        "http://127.0.0.1/",
        "http://127.0.0.1:3000/elsewhere",
        "http://user@127.0.0.1:3000/",
        "http://127.0.0.1:3000/?next=x",
        "javascript:alert(1)",
        "http://127.0.0.1:3000/\x1b[2J",
    ],
)
def test_a_gateway_address_off_loopback_makes_the_file_unsafe(tmp_path, gateway):
    path = tmp_path / "run.json"
    raw = _info().to_dict() | {"gateway_url": gateway}
    path.write_text(json.dumps(raw), encoding="utf-8")
    os.chmod(path, 0o600)

    with pytest.raises(runfile.RunFileUnsafe, match="gateway_url"):
        runfile.read_run_file(path)


@pytest.mark.parametrize(
    ("url", "canonical"),
    [
        ("http://127.0.0.1:3000/", "http://127.0.0.1:3000/"),
        ("http://127.0.0.1:3000", "http://127.0.0.1:3000/"),
        ("HTTPS://LOCALHOST:3443/", "https://localhost:3443/"),
        ("http://[::1]:3000/", "http://[::1]:3000/"),
        ("http://127.0.0.1:99999/", ""),
        ("ftp://127.0.0.1:21/", ""),
    ],
)
def test_loopback_url_accepts_only_loopback_http_with_a_port(url, canonical):
    assert runfile.loopback_url(url) == canonical


def test_the_temporary_file_has_a_random_name_and_is_never_reused(tmp_path, monkeypatch):
    path = tmp_path / "run.json"
    # A planted link at the old, predictable temporary name is ignored.
    predictable = tmp_path / f".run.json.{os.getpid()}.tmp"
    victim = tmp_path / "victim"
    victim.write_text("keep\n", encoding="utf-8")
    if os.name != "nt":
        predictable.symlink_to(victim)

    runfile.write_run_file(path, _info())

    assert victim.read_text(encoding="utf-8") == "keep\n"
    assert runfile.read_run_file(path) == _info()


def test_on_windows_the_run_file_gets_an_owner_only_access_list(monkeypatch):
    monkeypatch.setattr(runfile, "system_icacls", lambda: "icacls")
    calls: list[list[str]] = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, "", "")

    problem = runfile.restrict_to_owner(
        Path("C:/Users/x/AppData/Local/Polder/run.json"), windows=True, sid="S-1-5-21-1", run=run
    )

    assert problem == ""
    assert calls == [
        [
            "icacls",
            str(Path("C:/Users/x/AppData/Local/Polder/run.json")),
            "/inheritance:r",
            "/remove:g",
            "*S-1-5-18",
            "*S-1-5-32-544",
            "*S-1-3-4",
            "/grant:r",
            "*S-1-5-21-1:F",
        ]
    ]
    assert runfile.icacls_owner_only(Path("d"), "S-1-5-21-1", folder=True, program="icacls")[
        -1
    ] == ("*S-1-5-21-1:(OI)(CI)F")


def test_a_failing_icacls_is_reported_not_raised(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runfile, "system_icacls", lambda: "icacls")

    def run(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, 5, "", "denied")

    problem = runfile.restrict_to_owner(Path("run.json"), windows=True, sid="S-1", run=run)

    assert "icacls exit code 5" in problem


def test_outside_windows_no_access_list_is_set():
    assert runfile.restrict_to_owner(Path("run.json"), windows=False, run=None) == ""


def test_a_failure_before_the_token_is_written_surfaces_and_leaves_no_temporary_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> str:
        raise RuntimeError("boom")

    # Securing the temporary file fails: the access list on Windows, the mode on POSIX.
    monkeypatch.setattr(runfile, "restrict_to_owner", boom)
    monkeypatch.setattr(runfile.os, "fchmod", boom, raising=False)
    path = tmp_path / "run.json"

    with pytest.raises(RuntimeError, match="boom"):
        runfile.write_run_file(path, _info())

    assert list(tmp_path.glob(".run.json.*.tmp")) == []
    assert not path.exists()


def test_a_temporary_file_that_cannot_be_removed_is_reported_and_the_error_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(*args: object, **kwargs: object) -> str:
        raise RuntimeError("boom")

    def locked(self: Path, missing_ok: bool = False) -> None:
        raise PermissionError("held by another process")

    monkeypatch.setattr(runfile, "restrict_to_owner", boom)
    monkeypatch.setattr(runfile.os, "fchmod", boom, raising=False)
    monkeypatch.setattr(Path, "unlink", locked)
    problems: list[str] = []

    with pytest.raises(RuntimeError, match="boom"):
        runfile.write_run_file(tmp_path / "run.json", _info(), on_problem=problems.append)

    assert len(problems) == 1
    assert problems[0].startswith("could not remove ")
    assert "held by another process" in problems[0]


def test_an_unexpected_error_while_restricting_is_not_swallowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(runfile, "system_icacls", lambda: "icacls")

    def run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        raise TypeError("unexpected")

    # Only OSError and SubprocessError become a warning; anything else fails closed.
    with pytest.raises(TypeError, match="unexpected"):
        runfile.restrict_to_owner(Path("run.json"), windows=True, sid="S-1", run=run)


def test_the_proof_depends_on_token_and_nonce():
    nonce = "ab" * 16
    proof = runfile.channel_proof("token", nonce)

    assert proof == runfile.channel_proof("token", nonce)
    assert proof != runfile.channel_proof("other", nonce)
    assert runfile.valid_nonce(nonce)
    assert not runfile.valid_nonce("zz" * 16)
    assert not runfile.valid_nonce("ab")
