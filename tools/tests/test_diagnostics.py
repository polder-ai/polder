"""Tests for tools/diagnostics.py: redaction, report shape, health checks, log tail.

Offline: every probe is injected, the services are a fake server on 127.0.0.1, and every
directory is a temporary one.

    uv run pytest tools/tests/test_diagnostics.py -q
"""

from __future__ import annotations

import hashlib
import json
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, ClassVar

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import diagnostics  # noqa: E402
from diagnostics import (  # noqa: E402
    CommandResult,
    Context,
    HttpResult,
    Probes,
    Redactor,
    collect_report,
    load_config,
    render_markdown,
)

HOME = "/Users/alice.example"
USER = "alice.example"


def redactor(**kwargs: Any) -> Redactor:
    defaults: dict[str, Any] = {"home": HOME, "user_names": [USER]}
    return Redactor(**{**defaults, **kwargs})


# ---------------------------------------------------------------------------
# Redaction
# ---------------------------------------------------------------------------


def test_home_directory_becomes_tilde() -> None:
    text = f"loading {HOME}/Documents/settings.yaml and {HOME}"
    assert redactor().redact(text) == "loading ~/Documents/settings.yaml and ~"


def test_home_directory_prefix_of_another_name_is_not_cut() -> None:
    # Whole path components only: /Users/alice.example2 is another account.
    result = redactor().redact(f"{HOME}2/file")
    assert "~" not in result
    assert "alice.example2" not in result  # still masked by the generic user-folder rule
    assert "<user>" in result


def test_user_name_as_a_word_becomes_placeholder() -> None:
    result = redactor().redact("owner alice.example logged in; alice.examples is another word")
    assert result == "owner <user> logged in; alice.examples is another word"


def test_short_user_names_are_not_replaced_as_words() -> None:
    redact = Redactor(home="/home/jo", user_names=["jo"])
    assert redact.redact("jo said so at /home/jo/x") == "jo said so at ~/x"


@pytest.mark.parametrize(
    "text",
    [
        r"C:\Users\Jan Jansen\AppData\Local\Polder\logs",  # hygiene: allow
        "C:/Users/Jan Jansen/AppData/Local/Polder/logs",
        r'{"path": "C:\\Users\\Jan Jansen\\AppData\\Local\\Polder\\logs"}',  # hygiene: allow
        r"c:\users\jan jansen\appdata",  # hygiene: allow
    ],
)
def test_windows_home_in_every_spelling(text: str) -> None:
    redact = Redactor(home=r"C:\Users\Jan Jansen", user_names=["Jan Jansen"])  # hygiene: allow
    result = redact.redact(text)
    assert "Jan" not in result
    assert "~" in result


def test_other_accounts_home_folders_are_masked() -> None:
    redact = Redactor()
    assert (
        redact.redact(r"D:\Users\bob\x and C:\Users\carol")  # hygiene: allow
        == r"D:\Users\<user>\x and C:\Users\<user>"  # hygiene: allow
    )
    assert redact.redact("/home/dave/.cache /Users/erin/Library") == (
        "/home/<user>/.cache /Users/<user>/Library"
    )


def test_checkout_and_data_directory_get_short_names() -> None:
    redact = redactor(repo_root=f"{HOME}/src/polder", data_dir=f"{HOME}/Library/Polder")
    result = redact.redact(f"{HOME}/src/polder/tools/x.py {HOME}/Library/Polder/logs {HOME}/other")
    assert result == "<repo>/tools/x.py <data>/logs ~/other"


@pytest.mark.parametrize(
    "text",
    [
        "token=abcd1234",
        "TOKEN: abcd1234",
        '"api_key": "hunter2"',
        "POLDER_FILESYSTEM_API_KEY=hunter2",
        "password = 'p@ss w0rd'",
        "client_secret=s3cr3t&x=1",
        "Authorization: Bearer abc.def-ghi",
        "curl -H 'Authorization: Basic dXNlcjpwYXNzd29yZA=='",
        "jwt eyJhbGciOi.eyJzdWIiOiIx.c2ln here",
        "key ghp_abcdefghijklmnopqrstuvwxyz0123456789 end",  # gitleaks:allow
    ],
)
def test_secrets_are_masked(text: str) -> None:
    result = Redactor().redact(text)
    for secret in ("abcd1234", "hunter2", "p@ss", "s3cr3t", "abc.def-ghi", "dXNlcjpw", "eyJzdWIi"):
        assert secret not in result
    assert "ghp_abcdefghij" not in result
    assert "<redacted>" in result


def test_long_key_like_runs_are_masked_and_short_ones_are_not() -> None:
    hex40 = "0123456789abcdef" * 2 + "01234567"
    b64 = "Zm9vYmFyYmF6cXV4" * 3
    result = Redactor().redact(f"commit {hex40} secret {b64} short {'a' * 31} sha {'b' * 12}")
    assert hex40 not in result
    assert b64 not in result
    assert "a" * 31 in result
    assert "b" * 12 in result


def test_url_query_fragment_and_credentials_are_dropped() -> None:
    redact = Redactor()
    result = redact.redact(
        "GET https://api.example.com/v1/search?q=my+secret+question&page=2 failed; "
        "see http://user:pw@host.example.test:8080/a/b#section and http://127.0.0.1:8005/health"
    )
    assert "secret" not in result
    assert "pw@" not in result
    assert "page=2" not in result
    assert "section" not in result
    assert "https://api.example.com/v1/search" in result
    assert "http://127.0.0.1:8005/health" in result


def test_access_log_request_line_loses_its_query() -> None:
    line = 'INFO: 127.0.0.1:5000 - "GET /search?q=salary+of+bob HTTP/1.1" 200 OK'
    result = Redactor().redact(line)
    assert "salary" not in result
    assert '"GET /search HTTP/1.1"' in result


def test_email_addresses_are_masked() -> None:
    assert Redactor().redact("mail bob@example.com now") == "mail <email> now"


@pytest.mark.parametrize(
    "text",
    [
        "/opt/homebrew/Cellar/python@3.14/3.14.3_1/Frameworks/Python.framework",
        "/opt/homebrew/opt/openssl@3/lib",
        "node_modules/.pnpm/pino-http@10.5.0/node_modules/pino-http",
        "@angular/core@19.0.0-next.5",
        "pkg@1.0.0-alpha",
    ],
)
def test_package_versions_in_paths_are_not_mistaken_for_emails(text: str) -> None:
    assert Redactor().redact(text) == text


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("bob@example.com", "<email>"),
        ("first.last+tag@mail.example.com", "<email>"),  # hygiene: allow
        ("Alice@Example.COM", "<email>"),
        ('{"email": "carol@example.com"}', '{"email": "<email>"}'),
        ("<dave@example.com>", "<<email>>"),
        ("mailto:erin@example.com", "mailto:<email>"),
        ("frank@example.com.", "<email>."),
        ("python@3.14 run by bob@example.com", "python@3.14 run by <email>"),
    ],
)
def test_real_email_addresses_are_masked_next_to_version_strings(text: str, expected: str) -> None:
    assert Redactor().redact(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("owner S-1-5-21-1000-1000-1000-1001 here", "owner <sid> here"),
        ("machine S-1-5-21-1000-1000-1000.", "machine <sid>."),
        (
            '/grant:r "*S-1-5-21-1111111111-2222222222-3333333333-1001:(OI)(CI)F"',
            '/grant:r "*<sid>:(OI)(CI)F"',
        ),
        ("(A;OICI;FA;;;S-1-5-21-1000-1000-1000-1001)", "(A;OICI;FA;;;<sid>)"),
        ("Entra s-1-12-1-1111111111-2222222222-3333333333-444444444", "Entra <sid>"),
    ],
)
def test_user_and_machine_sids_are_masked(text: str, expected: str) -> None:
    assert Redactor().redact(text) == expected


def test_well_known_sids_are_kept() -> None:
    text = "/remove:g *S-1-5-18 *S-1-5-32-544 *S-1-3-4; also S-1-5-11, S-1-1-0 and S-1-5-21"

    assert Redactor().redact(text) == text


def test_redact_value_walks_nested_structures_and_keeps_other_types() -> None:
    value = {"a": [f"{HOME}/x", {"b": "token=zzz", "n": 3, "ok": True, "none": None}]}
    result = redactor().redact_value(value)
    assert result == {"a": ["~/x", {"b": "token=<redacted>", "n": 3, "ok": True, "none": None}]}


@pytest.mark.parametrize(
    "line",
    [
        '{"event": "ask", "question": "what is the salary of bob"}',
        "answer: the salary is 5",
        "INFO prompt=Summarize this document",
        "retrieved text: lorem ipsum",
        '{"content": "hello"}',
    ],
)
def test_log_lines_that_may_hold_content_are_withheld(line: str) -> None:
    assert diagnostics.withhold_or_redact(line, Redactor(), 300) == diagnostics.PLACEHOLDER_WITHHELD


def test_ordinary_log_lines_are_kept_and_long_ones_cut() -> None:
    redact = redactor()
    assert diagnostics.withhold_or_redact("INFO prompt eval time = 12 ms", redact, 300) == (
        "INFO prompt eval time = 12 ms"
    )
    long_line = "x " * 400
    shown = diagnostics.withhold_or_redact(long_line, redact, 50)
    assert shown.startswith("x x x")
    assert "more characters" in shown
    assert len(shown) < 100


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


def test_the_committed_config_is_valid() -> None:
    config = load_config()
    assert config["health"]["timeout_s"] == 2
    assert config["logs"]["tail_lines"] == 50


@pytest.mark.parametrize(
    "mutation",
    [
        lambda c: c.update(command_timeout_s=0),
        lambda c: c["health"].update(timeout_s="2"),
        lambda c: c["health"]["paths_by_type"].update(uv="healthz"),
        lambda c: c["health"].update(default_ports_by_type={"ollama": 70000}),
        lambda c: c["logs"].update(default_prefix=""),
    ],
)
def test_invalid_config_is_refused(tmp_path: Path, mutation: Any) -> None:
    import yaml

    config = yaml.safe_load(diagnostics.CONFIG_FILE.read_text(encoding="utf-8"))
    mutation(config)
    path = tmp_path / "diagnostics.yaml"
    path.write_text(yaml.safe_dump(config), encoding="utf-8")
    with pytest.raises(diagnostics.DiagnosticsError):
        load_config(path)


# ---------------------------------------------------------------------------
# Report shape with injected probes
# ---------------------------------------------------------------------------

RUN_ALL = """
logging:
  file_prefix: "run-all"
services:
  inference:
    type: llama-server
    port: 8005
  fusion:
    type: uv
    port: 8001
  filesystem-agent:
    type: uv
    port: 7777
    requires_config: agents/filesystem/config.yaml
  ollama:
    type: ollama
    optional: "only needed for `classifier.backend: ollama` or vision OCR"
  web:
    enabled: false
    type: pnpm
    port: 4200
  proxy:
    enabled: false
    type: caddy
"""

MODELS = """
models:
  - name: small-gguf
    kind: gguf
    repo_id: example/small
    target_path: models/small.gguf
    size: 11
    sha256: "{sha}"
    profiles: [cpu-test]
  - name: other-profile-gguf
    kind: gguf
    repo_id: example/other
    target_path: models/other.gguf
    profiles: [big-test]
  - name: missing-gguf
    kind: gguf
    repo_id: example/missing
    target_path: models/missing.gguf
  - name: tagger
    kind: ollama
    repo_id: tagger:1b
"""

MODEL_BYTES = b"not a model!"  # 12 bytes, on purpose not the size in models.yaml


class Machine:
    """A temporary checkout, data directory, and environment."""

    def __init__(self, tmp_path: Path) -> None:
        self.home = tmp_path / "home" / "tester"
        self.root = self.home / "src" / "polder"
        self.data = self.home / "PolderData"
        (self.root / "tools").mkdir(parents=True)
        (self.root / "packages" / "sdk").mkdir(parents=True)
        (self.root / "profiles").mkdir()
        (self.root / "packages" / "sdk" / "pyproject.toml").write_text(
            '[project]\nname = "polder-sdk"\nversion = "9.8.7"\n', encoding="utf-8"
        )
        (self.root / "tools" / "run-all.yaml").write_text(RUN_ALL, encoding="utf-8")
        sha = hashlib.sha256(MODEL_BYTES).hexdigest()
        (self.root / "tools" / "models.yaml").write_text(MODELS.format(sha=sha), encoding="utf-8")
        (self.root / "profiles" / "cpu-test.yaml").write_text(
            "profile:\n  id: cpu-test\n  role: serving\n  secret_note: do not copy\n",
            encoding="utf-8",
        )
        (self.data / "models").mkdir(parents=True)
        (self.data / "models" / "small.gguf").write_bytes(MODEL_BYTES)
        self.env = {"POLDER_DATA_DIR": str(self.data), "USER": "tester", "HOME": str(self.home)}

    def record_profile(self, profile_id: str = "cpu-test") -> None:
        (self.data / "state.json").write_text(
            json.dumps(
                {
                    "profile": {
                        "id": profile_id,
                        "chosen": "auto",
                        "recorded_at": "2026-11-01T10:00:00+00:00",
                        "hardware_fingerprint": "sha256:0123456789abcdef",
                        "hardware": {"cpu": "must not be copied from here"},
                    },
                    "ports": {"api": 3000},
                }
            ),
            encoding="utf-8",
        )

    def write_log(self, name: str, lines: list[str]) -> None:
        directory = self.data / "logs" / "run-all"
        directory.mkdir(parents=True, exist_ok=True)
        (directory / name).write_text("\n".join(lines) + "\n", encoding="utf-8")


def fake_run(cmd: Any, timeout: float) -> CommandResult:
    program = Path(str(cmd[0])).name
    if program == "git":
        if "rev-parse" in cmd:
            return CommandResult(0, "abc123def456\n", "")
        return CommandResult(0, "", "")
    return CommandResult(0, f"{program} 1.2.3\nextra line\n", "")


class FakeHttp:
    def __init__(self, answers: dict[int, HttpResult]) -> None:
        self.answers = answers
        self.calls: list[tuple[int, str, float]] = []

    def __call__(self, port: int, path: str, timeout: float) -> HttpResult:
        self.calls.append((port, path, timeout))
        return self.answers.get(port, HttpResult(error="unreachable"))


def make_context(
    machine: Machine, http: FakeHttp, *, hardware: dict[str, Any] | None = None, **kwargs: Any
) -> Context:
    hardware_report = hardware or {
        "os": "linux",
        "os_version": "6.1",
        "arch": "x86_64",
        "python_arch": "x86_64",
        "cpu": {"name": "Example CPU"},
        "errors": [f"probe failed at {machine.home}/x"],
    }
    probes = Probes(
        hardware=lambda: hardware_report,
        run=fake_run,
        http_get=http,
        tool_commands=lambda: {"uv": ["uv"], "node": None, "pnpm": ["pnpm"]},
        now=lambda: __import__("datetime").datetime(2026, 11, 14, 12, 0, 0),
    )
    paths = diagnostics.load_module_by_path(
        "polder_paths_for_diagnostics", diagnostics.SDK_SRC / "paths.py"
    )
    return Context(
        root=machine.root,
        env=machine.env,
        config=load_config(),
        probes=probes,
        paths=paths,
        home=machine.home,
        **kwargs,
    )


def test_report_shape_and_content(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    machine = Machine(tmp_path)
    machine.record_profile()
    (machine.root / ".git").mkdir()
    monkeypatch.setattr(
        diagnostics.shutil, "which", lambda name: "/usr/bin/git" if name == "git" else None
    )
    http = FakeHttp(
        {8005: HttpResult(status=200, body=b'{"status":"ok","secret":"x"}', elapsed_ms=3)}
    )
    report = collect_report(make_context(machine, http))

    assert next(iter(report)) == "read_before_sharing"  # the first line a user sees (#283)
    assert report["read_before_sharing"] == diagnostics.REPORT_HEADER
    assert report["diagnostics_version"] == 1
    assert report["polder"] == {
        "version": "9.8.7",
        "release": None,  # a checkout: no bundle.json
        "git_commit": "abc123def456",
        "git_dirty": False,
    }
    assert report["system"]["os"] == "linux"
    assert report["hardware"]["cpu"]["name"] == "Example CPU"
    assert report["hardware"]["errors"] == ["probe failed at ~/x"]

    assert report["profile"] == {
        "active": "cpu-test",
        "source": "state.json",
        "environment_id": None,
        "recorded": {
            "id": "cpu-test",
            "chosen": "auto",
            "recorded_at": "2026-11-01T10:00:00+00:00",
            "hardware_fingerprint": "sha256:0123456789abcdef",
        },
        "role": "serving",
        "mismatch": False,
    }
    assert report["data_directory_mode"] is True

    models = {m["name"]: m for m in report["models"]["entries"]}
    assert set(models) == {"small-gguf", "missing-gguf", "tagger"}  # other profile's is left out
    assert models["small-gguf"] == {
        "name": "small-gguf",
        "kind": "gguf",
        "present": True,
        "size_bytes": 12,
        "size_matches": False,
    }
    assert models["missing-gguf"]["present"] is False
    assert models["tagger"]["present"] is None

    assert report["tools"]["uv"] == {"found": True, "version": "uv 1.2.3"}
    assert report["tools"]["node"] == {"found": False, "version": None}
    assert report["tools"]["llama_cpp"]["found"] is False

    services = {s["name"]: s for s in report["services"]}
    assert services["inference"]["state"] == "ok"
    assert services["inference"]["reported"] == {"status": "ok"}  # `secret` is not copied
    assert services["inference"]["url"] == "http://127.0.0.1:8005/health"
    assert services["fusion"]["state"] == "unreachable"
    assert services["filesystem-agent"]["state"] == "not_configured"
    assert services["ollama"]["port"] == 11434
    assert services["ollama"]["url"] == "http://127.0.0.1:11434/api/version"
    # An optional service that does not answer is not reported as broken (finding 33).
    assert services["ollama"]["state"] == "not_running"
    assert services["ollama"]["optional"].startswith("only needed for")
    assert services["web"]["state"] == "disabled"
    assert services["proxy"]["state"] == "disabled"
    # Probes ran with the configured timeout, on loopback ports only; disabled and
    # unconfigured services were not asked.
    assert {call[0] for call in http.calls} == {8005, 8001, 11434}
    assert {call[2] for call in http.calls} == {2.0}

    text = json.dumps(report)
    for forbidden in ("do not copy", "must not be copied", str(machine.home), "tester"):
        assert forbidden not in text
    assert report["errors"] == []


def test_profile_from_environment_wins_and_mismatch_is_reported(tmp_path: Path) -> None:
    machine = Machine(tmp_path)
    machine.record_profile("cpu-test")
    machine.env["POLDER_PROFILE"] = "other-test"
    report = collect_report(make_context(machine, FakeHttp({})))
    assert report["profile"]["active"] == "other-test"
    assert report["profile"]["source"] == "environment"
    assert report["profile"]["mismatch"] is True
    assert report["profile"]["role"] is None  # no such profile file


def test_without_a_profile_all_models_are_listed(tmp_path: Path) -> None:
    machine = Machine(tmp_path)
    report = collect_report(make_context(machine, FakeHttp({})))
    assert report["profile"]["source"] == "none"
    assert report["models"]["all_profiles"] is True
    assert {m["name"] for m in report["models"]["entries"]} == {
        "small-gguf",
        "other-profile-gguf",
        "missing-gguf",
        "tagger",
    }


def test_verify_hashes_the_model_file(tmp_path: Path) -> None:
    machine = Machine(tmp_path)
    machine.record_profile()
    report = collect_report(make_context(machine, FakeHttp({}), verify=True))
    small = next(m for m in report["models"]["entries"] if m["name"] == "small-gguf")
    assert small["sha256_ok"] is True
    (machine.data / "models" / "small.gguf").write_bytes(b"tampered")
    report = collect_report(make_context(machine, FakeHttp({}), verify=True))
    small = next(m for m in report["models"]["entries"] if m["name"] == "small-gguf")
    assert small["sha256_ok"] is False
    assert "sha256" not in json.dumps(report).replace("sha256_ok", "").replace("sha256:", "")


def test_a_failing_probe_is_an_error_line_not_a_crash(tmp_path: Path) -> None:
    machine = Machine(tmp_path)

    def broken() -> dict[str, Any]:
        raise RuntimeError("probe exploded")

    context = make_context(machine, FakeHttp({}))
    context.probes.hardware = broken
    report = collect_report(context)
    assert report["hardware"] == {}
    assert any("hardware: RuntimeError" in line for line in report["errors"])
    assert report["services"]  # the rest still ran


def test_llama_cpp_runtime_is_found_through_active_json(tmp_path: Path) -> None:
    machine = Machine(tmp_path)
    install = machine.root / "runtime" / "llama.cpp"
    name = "llama-server.exe" if sys.platform == "win32" else "llama-server"
    server = install / "b1-linux" / "bin" / name
    server.parent.mkdir(parents=True)
    server.write_text("", encoding="utf-8")
    (install / "active.json").write_text(
        json.dumps(
            {
                "version": "b1",
                "backend": "cpu",
                "asset": "x.zip",
                "sha256": "f" * 64,
                "dir": "b1-linux",
                "server": f"bin/{name}",
            }
        ),
        encoding="utf-8",
    )
    context = make_context(machine, FakeHttp({}))
    context.probes.run = lambda cmd, timeout: CommandResult(
        0, "", "version: 1 (abc)\nbuilt with cc\n"
    )
    report = collect_report(context)
    llama = report["tools"]["llama_cpp"]
    assert llama["found"] is True
    assert llama["source"] == "active.json"
    assert llama["version"] == "version: 1 (abc)"
    assert llama["recorded"] == {"version": "b1", "backend": "cpu", "asset": "x.zip"}


def test_run_all_log_tail_is_redacted_and_limited(tmp_path: Path) -> None:
    machine = Machine(tmp_path)
    secret = "A" * 40
    machine.write_log("run-all-2026-11-13.log", ["2026-11-13T09:00:00+00:00 old day"])
    machine.write_log(
        "run-all-2026-11-14.log",
        [f"2026-11-14T08:00:00+00:00 line {i}" for i in range(5)]
        + [
            f"2026-11-14T08:01:00+00:00 opened {machine.home}/docs/secret.pdf",
            f"2026-11-14T08:02:00+00:00 auth token={secret}",
            '2026-11-14T08:03:00+00:00 {"question": "what is bob paid"}',
            '2026-11-14T08:04:00+00:00 "GET /search?q=bob HTTP/1.1" 200',
        ],
    )
    machine.write_log("unrelated.log", ["do not read"])
    context = make_context(machine, FakeHttp({}), lines=4)
    logs = collect_report(context)["logs"]
    assert logs["files"] == ["run-all-2026-11-14.log"]
    assert len(logs["lines"]) == 4
    joined = "\n".join(logs["lines"])
    assert "secret.pdf" not in joined  # a line that names a document is withheld (#283)
    assert secret not in joined
    assert "token=<redacted>" in joined
    assert "what is bob paid" not in joined
    assert diagnostics.PLACEHOLDER_WITHHELD in joined
    assert "q=bob" not in joined
    assert logs["withheld"] == 2


def test_log_tail_continues_into_the_previous_day(tmp_path: Path) -> None:
    machine = Machine(tmp_path)
    machine.write_log("run-all-2026-11-13.log", ["day one a", "day one b"])
    machine.write_log("run-all-2026-11-14.log", ["day two a"])
    logs = collect_report(make_context(machine, FakeHttp({}), lines=3))["logs"]
    assert logs["lines"] == ["day one a", "day one b", "day two a"]
    assert logs["files"] == ["run-all-2026-11-13.log", "run-all-2026-11-14.log"]


def test_log_dir_option_and_no_logs(tmp_path: Path) -> None:
    machine = Machine(tmp_path)
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "run-all-2026-11-14.log").write_text("from elsewhere\n", encoding="utf-8")
    report = collect_report(make_context(machine, FakeHttp({}), log_dir=str(other)))
    assert report["logs"]["lines"] == ["from elsewhere"]
    report = collect_report(make_context(machine, FakeHttp({}), include_logs=False))
    assert "logs" not in report


def test_no_log_directory_is_a_note(tmp_path: Path) -> None:
    machine = Machine(tmp_path)
    del machine.env["POLDER_DATA_DIR"]
    logs = collect_report(make_context(machine, FakeHttp({})))["logs"]
    assert logs["lines"] == []
    assert "no run-all log directory" in logs["note"]


def test_tail_lines_reads_only_the_end_of_a_big_file(tmp_path: Path) -> None:
    path = tmp_path / "big.log"
    path.write_text("".join(f"line {i:06d}\n" for i in range(5000)), encoding="utf-8")
    assert diagnostics.tail_lines(path, 2, 1024) == ["line 004998", "line 004999"]
    assert len(diagnostics.tail_lines(path, 10_000, 1024)) < 100  # bounded by the byte limit


def test_markdown_fence_cannot_be_closed_from_inside() -> None:
    text = render_markdown({"line": "a ``` b and ```` c"})
    assert text.startswith("`````json\n")
    assert text.rstrip().endswith("`````")
    plain = render_markdown({"a": 1})
    assert plain.startswith("```json\n")
    assert plain.endswith("\n```\n")


# ---------------------------------------------------------------------------
# Health checks against a real server on loopback
# ---------------------------------------------------------------------------


class _Handler(BaseHTTPRequestHandler):
    seen: ClassVar[list[tuple[str, str, dict[str, str]]]] = []

    def do_GET(self) -> None:
        type(self).seen.append((self.command, self.path, dict(self.headers)))
        if self.path == "/healthz":
            body = b'{"status": "ok", "version": "1.2.3", "documents": ["private"]}'
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/redirect":
            self.send_response(302)
            self.send_header("Location", "/healthz")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/slow":
            time.sleep(1.0)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_response(503)
            self.send_header("Content-Length", "0")
            self.end_headers()

    def log_message(self, format: str, *args: Any) -> None:
        pass


@pytest.fixture
def fake_server() -> Any:
    _Handler.seen = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_health_get_reads_status_and_body(fake_server: int) -> None:
    result = diagnostics.http_get_loopback(fake_server, "/healthz", 2.0)
    assert result.status == 200
    assert result.error is None
    assert result.elapsed_ms is not None
    method, path, headers = _Handler.seen[0]
    assert (method, path) == ("GET", "/healthz")
    assert "Content-Length" not in headers  # no request body
    assert headers["Host"].startswith("127.0.0.1:")


def test_health_get_never_follows_a_redirect(fake_server: int) -> None:
    result = diagnostics.http_get_loopback(fake_server, "/redirect", 2.0)
    assert result.status == 302
    assert [path for _, path, _ in _Handler.seen] == ["/redirect"]  # /healthz was never asked
    fact = diagnostics._health_state(result, ["status"])
    assert fact == {
        "state": "redirect_not_followed",
        "http_status": 302,
        "latency_ms": fact["latency_ms"],
    }


def test_health_get_times_out_and_reports_unreachable() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        started = time.monotonic()
        assert diagnostics.http_get_loopback(port, "/slow", 0.2).error == "timeout"
        assert time.monotonic() - started < 0.9
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
    # Nothing listens on the port any more.
    assert diagnostics.http_get_loopback(port, "/healthz", 0.5).error == "unreachable"


def test_health_get_reports_http_errors(fake_server: int) -> None:
    result = diagnostics.http_get_loopback(fake_server, "/nothing", 2.0)
    assert result.status == 503
    assert diagnostics._health_state(result, [])["state"] == "http_error"


def test_service_probe_end_to_end_with_the_real_client(tmp_path: Path, fake_server: int) -> None:
    machine = Machine(tmp_path)
    (machine.root / "tools" / "run-all.yaml").write_text(
        f"services:\n  one:\n    type: uv\n    port: {fake_server}\n"
        f"  two:\n    type: uv\n    port: {_free_port()}\n",
        encoding="utf-8",
    )
    context = make_context(machine, FakeHttp({}))
    context.probes.http_get = diagnostics.http_get_loopback
    services = {s["name"]: s for s in collect_report(context)["services"]}
    assert services["one"]["state"] == "ok"
    assert services["one"]["reported"] == {"status": "ok", "version": "1.2.3"}
    assert "documents" not in json.dumps(services)
    assert services["two"]["state"] == "unreachable"


def test_the_report_time_is_local_time_with_its_offset(monkeypatch: pytest.MonkeyPatch) -> None:
    # The log lines are in local time; the report's own time matches them (finding 33).
    if not hasattr(time, "tzset"):
        pytest.skip("time.tzset is POSIX only")
    monkeypatch.setenv("TZ", "XYZ-3")  # POSIX: three hours east of UTC
    time.tzset()
    try:
        stamp = diagnostics.Probes().now()
    finally:
        monkeypatch.undo()
        time.tzset()
    offset = stamp.utcoffset()
    assert offset is not None
    assert offset.total_seconds() == 3 * 3600
    assert stamp.isoformat(timespec="seconds").endswith("+03:00")


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_reported_fields_accept_only_short_plain_values() -> None:
    body = json.dumps({"status": "ok", "version": "1.2.3-rc1", "name": "x"}).encode()
    assert diagnostics.reported_fields(body, ["status", "version"]) == {
        "status": "ok",
        "version": "1.2.3-rc1",
    }
    long_value = json.dumps({"status": "a document title that is long " * 3}).encode()
    assert diagnostics.reported_fields(long_value, ["status"]) == {}
    assert diagnostics.reported_fields(b"not json", ["status"]) == {}
    assert diagnostics.reported_fields(b'["status"]', ["status"]) == {}


# ---------------------------------------------------------------------------
# Command line
# ---------------------------------------------------------------------------


def _patch_main(monkeypatch: pytest.MonkeyPatch, machine: Machine) -> None:
    http = FakeHttp({})

    def probes() -> Probes:
        return make_context(machine, http).probes

    monkeypatch.setattr(diagnostics, "REPO_ROOT", machine.root)
    monkeypatch.setattr(diagnostics, "Probes", probes)
    monkeypatch.setattr(diagnostics.os, "environ", machine.env)


def test_main_prints_json_on_stdout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    machine = Machine(tmp_path)
    _patch_main(monkeypatch, machine)
    assert diagnostics.main(["--no-logs"]) == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out)["polder"]["version"] == "9.8.7"
    assert captured.err == ""


def test_main_markdown_and_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    machine = Machine(tmp_path)
    _patch_main(monkeypatch, machine)
    assert diagnostics.main(["--markdown", "--no-logs"]) == 0
    assert capsys.readouterr().out.startswith("```json\n")
    target = tmp_path / "report.json"
    assert diagnostics.main(["--out", str(target), "--no-logs"]) == 0
    captured = capsys.readouterr()
    assert captured.out == ""  # nothing on stdout when a file is written
    assert json.loads(target.read_text(encoding="utf-8"))["diagnostics_version"] == 1


def test_main_rejects_negative_lines(capsys: pytest.CaptureFixture[str]) -> None:
    assert diagnostics.main(["--lines", "-1"]) == 2


def test_help_says_nothing_is_sent_anywhere(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit):
        diagnostics.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "never sent anywhere" in out
    assert "127.0.0.1" in out


# ---------------------------------------------------------------------------
# A bundle: no uv, no SDK sources, the launcher's environment (#283)
# ---------------------------------------------------------------------------


def test_the_redaction_rules_are_the_sdks() -> None:
    # run-all and the status icon's reports use the same rules as the report.
    from polder_sdk import redact

    assert diagnostics.Redactor is redact.Redactor
    assert diagnostics.make_redactor is redact.make_redactor
    assert diagnostics.withhold_or_redact is redact.withhold_or_redact
    assert diagnostics.PLACEHOLDER_WITHHELD == redact.PLACEHOLDER_WITHHELD


def test_without_sdk_sources_the_installed_sdk_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A bundle ships the SDK installed into its Python, without packages/.
    import polder_sdk.hardware

    monkeypatch.setattr(diagnostics, "SDK_SRC", tmp_path / "no-sources")
    assert diagnostics.load_sdk_module("hardware") is polder_sdk.hardware


def test_without_the_sdk_pyproject_the_installed_version_is_reported(tmp_path: Path) -> None:
    import importlib.metadata

    expected = importlib.metadata.version("polder-sdk")
    assert diagnostics.sdk_version(tmp_path / "packages" / "sdk" / "pyproject.toml") == expected


def _bundle_machine(tmp_path: Path) -> Machine:
    machine = Machine(tmp_path)
    (machine.root / "packages" / "sdk" / "pyproject.toml").unlink()
    marker = {
        "version": 1,
        "release": "0.1.0-rc.1",
        "os": sys.platform,
        "arch": "x86_64",
        "runtime": {"python": "runtime/python"},
    }
    (machine.root / "bundle.json").write_text(json.dumps(marker), encoding="utf-8")
    return machine


def test_a_bundle_reports_its_release_and_the_installed_version(tmp_path: Path) -> None:
    import importlib.metadata

    machine = _bundle_machine(tmp_path)
    report = collect_report(make_context(machine, FakeHttp({})))
    assert report["polder"]["release"] == "0.1.0-rc.1"
    assert report["polder"]["version"] == importlib.metadata.version("polder-sdk")
    assert report["polder"]["git_commit"] is None  # no .git in a bundle
    assert report["errors"] == []


def test_main_uses_the_environment_it_is_given(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # `polder diagnostics` passes the launcher's environment: a bundle's data directory is set
    # there, not in the shell.
    machine = Machine(tmp_path)
    machine.record_profile()
    _patch_main(monkeypatch, machine)
    monkeypatch.setattr(diagnostics.os, "environ", {})
    assert diagnostics.main(["--no-logs"], env=machine.env) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["data_directory_mode"] is True
    assert report["profile"]["active"] == "cpu-test"
