"""Tests for ``eval/classifier_eval.py`` with stub backends: no model, no server, no network.

The documents are synthetic and written by the tests; the shipped labeled set is checked
against the sample corpus and the example taxonomy.
"""

from __future__ import annotations

import importlib.util
import json
import sys
import time
from pathlib import Path, PurePosixPath, PureWindowsPath
from types import ModuleType
from typing import Any

import pytest

from polder_agent_filesystem.config import EXAMPLE_CONFIG_NAME, load_config

_AGENT = Path(__file__).resolve().parents[1]
_SCRIPT = _AGENT / "eval" / "classifier_eval.py"
_EXAMPLE_CONFIG = _AGENT / EXAMPLE_CONFIG_NAME
_CORPUS = _AGENT.parents[1] / "examples" / "corpus"

SECRET = "the vault code is 7319"


@pytest.fixture(scope="module")
def ev() -> ModuleType:
    """Load the script as a module (it is a script, not part of the package)."""
    spec = importlib.util.spec_from_file_location("classifier_eval", _SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # dataclasses resolve their module through sys.modules
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def settings(monkeypatch, tmp_path):
    monkeypatch.delenv("POLDER_FILESYSTEM_ROOT", raising=False)
    monkeypatch.chdir(tmp_path)
    return load_config(_EXAMPLE_CONFIG)


def _labels(tmp_path: Path, files: dict[str, str], entries: list[dict[str, Any]]) -> Path:
    corpus = tmp_path / "docs"
    corpus.mkdir(exist_ok=True)
    for name, text in files.items():
        (corpus / name).write_text(text, encoding="utf-8")
    path = tmp_path / "labels.yaml"
    path.write_text(json.dumps({"root": "docs", "files": entries}), encoding="utf-8")
    return path


class StubBackend:
    """Answers from a {marker in user message: answer} script; an exception is raised."""

    def __init__(self, script: dict[str, Any], *, available: bool = True):
        self.script = script
        self.available = available
        self.calls: list[str] = []
        self.closed = False

    def is_available(self) -> bool:
        return self.available

    def close(self) -> None:
        self.closed = True

    def classify(self, system_prompt: str, user_message: str) -> Any:
        for marker, answer in self.script.items():
            if marker in user_message:
                self.calls.append(marker)
                if isinstance(answer, BaseException):
                    raise answer
                return answer
        raise AssertionError("no scripted answer")


def _factory(stubs: dict[str, Any]):
    def build(settings, catalog):
        stub = stubs[settings.classifier.backend]
        if isinstance(stub, BaseException):
            raise stub
        return stub

    return build


# --- The shipped labeled set ----------------------------------------------------------


def test_the_example_set_labels_every_corpus_document_with_example_domains(ev, settings):
    files = ev.load_labels(ev.DEFAULT_LABELS)

    assert sorted(f.path for f in files) == sorted(p.name for p in _CORPUS.iterdir())
    assert all(f.abspath.is_file() for f in files)
    ev.check_labels_against_taxonomy(files, settings.domains.keys())


# --- Labeled set parsing -----------------------------------------------------------------


def test_root_resolves_against_the_labels_file_and_acceptable_drops_the_expected(ev, tmp_path):
    path = _labels(
        tmp_path,
        {"a.md": "x"},
        [{"path": "a.md", "expected": "hr", "acceptable": ["HR", "facilities"]}],
    )
    [f] = ev.load_labels(path)
    assert f.abspath == (tmp_path / "docs" / "a.md").resolve()
    assert f.expected == "HR"
    assert f.acceptable == ["FACILITIES"]


def test_root_can_be_overridden(ev, tmp_path):
    path = _labels(tmp_path, {"a.md": "x"}, [{"path": "a.md", "expected": "HR"}])
    other = tmp_path / "elsewhere"
    other.mkdir()
    (other / "a.md").write_text("y", encoding="utf-8")
    [f] = ev.load_labels(path, root=other)
    assert f.abspath == (other / "a.md").resolve()


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([{"path": "missing.md", "expected": "HR"}], "not found"),
        ([{"path": "a.md", "expected": "HR"}, {"path": "a.md", "expected": "HR"}], "twice"),
        ([{"path": "a.md", "expected": ["HR", "LEGAL"]}], "exactly one"),
        ([{"path": "a.md"}], "exactly one"),
        ([{"expected": "HR"}], "no 'path'"),
        ([], "non-empty 'files:'"),
    ],
)
def test_an_unusable_set_is_refused(ev, tmp_path, entries, message):
    path = _labels(tmp_path, {"a.md": "x"}, entries)
    with pytest.raises(ev.SetupError, match=message):
        ev.load_labels(path)


def test_labels_outside_the_taxonomy_are_refused(ev, tmp_path, settings):
    path = _labels(tmp_path, {"a.md": "x"}, [{"path": "a.md", "expected": "SECURITY"}])
    files = ev.load_labels(path)
    with pytest.raises(ev.SetupError, match="SECURITY"):
        ev.check_labels_against_taxonomy(files, settings.domains.keys())


# --- Backend specs -----------------------------------------------------------------------


def test_a_backend_spec_takes_a_label_and_typed_overrides(ev):
    spec = ev.parse_backend_spec(
        "openai, label=small, model=qwen3:4b, openai_base_url=http://127.0.0.1:8005,"
        "structured_output=true, max_tokens=200, temperature=0"
    )
    assert spec.backend == "openai"
    assert spec.label == "small"
    assert spec.overrides == {
        "model": "qwen3:4b",
        "openai_base_url": "http://127.0.0.1:8005",
        "structured_output": True,
        "max_tokens": 200,
        "temperature": 0.0,
    }


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("model=x", "backend type"),
        ("openai,nonsense=1", "unknown classifier setting"),
        ("openai,backend=ollama", "first item"),
        ("openai,structured_output=maybe", "true or false"),
        ("openai,max_tokens=many", "number"),
        ("openai,model", "key=value"),
    ],
)
def test_a_bad_backend_spec_is_refused(ev, text, message):
    with pytest.raises(ev.SetupError, match=message):
        ev.parse_backend_spec(text)


def test_backend_settings_leave_the_loaded_settings_alone(ev, settings):
    spec = ev.parse_backend_spec("ollama,model=m")
    s = ev.backend_settings(settings, spec, keyword_pre_pass=False)
    assert (s.classifier.backend, s.classifier.model, s.classifier.keyword_pre_pass) == (
        "ollama",
        "m",
        False,
    )
    assert s.potential_domains.enabled is False
    assert settings.classifier.backend == "openai"
    assert settings.classifier.keyword_pre_pass is True
    assert settings.potential_domains.enabled is True


# --- A run -------------------------------------------------------------------------------


def _three_files(tmp_path):
    return _labels(
        tmp_path,
        {
            "claims.md": f"marker-claims {SECRET}",
            "leave.txt": "marker-leave",
            "rooms.md": "marker-rooms",
        },
        [
            {"path": "claims.md", "expected": "FINANCE"},
            {"path": "leave.txt", "expected": "HR"},
            {"path": "rooms.md", "expected": "FACILITIES", "acceptable": ["HR"]},
        ],
    )


def _answer(domain: str, confidence: float = 0.9) -> dict[str, Any]:
    return {"domain": domain, "confidence": confidence, "rationale": f"because {SECRET}"}


def test_two_backends_are_compared_file_by_file(ev, tmp_path, settings):
    files = ev.load_labels(_three_files(tmp_path))
    good = StubBackend(
        {
            "marker-claims": _answer("FINANCE"),
            "marker-leave": _answer("HR"),
            "marker-rooms": _answer("FACILITIES"),
        }
    )
    weak = StubBackend(
        {
            "marker-claims": _answer("FINANCE", 0.3),  # below the gate: GENERAL
            "marker-leave": ConnectionError("refused"),
            "marker-rooms": _answer("HR"),
        }
    )
    report = ev.evaluate(
        settings,
        files,
        [ev.parse_backend_spec("ollama"), ev.parse_backend_spec("openai")],
        backend_factory=_factory({"ollama": good, "openai": weak}),
    )

    a, b = report["backends"]
    assert (a["status"], b["status"]) == ("ok", "ok")
    assert a["summary"]["accuracy"] == 1.0
    assert a["summary"]["failures"] == 0
    assert a["summary"]["latency_ms_p50"] is not None
    assert [r.domain for r in b["results"]] == ["GENERAL", None, "HR"]
    assert b["summary"]["failures"] == 1
    assert b["summary"]["accuracy"] == 0.0
    assert b["summary"]["accuracy_acceptable"] == pytest.approx(1 / 3)
    assert b["summary"]["changed_after_model"] == 1
    assert b["summary"]["confusion"] == {
        "FINANCE": {"GENERAL": 1},
        "HR": {ev.FAILED: 1},
        "FACILITIES": {"HR": 1},
    }
    assert b["results"][1].error_type == "ConnectionError"
    assert report["agreement"] == [
        {"a": "ollama", "b": "openai", "compared": 2, "agree": 0, "rate": 0.0}
    ]
    # One warm-up call on the first file, then every file once, with the pre-pass off.
    assert good.calls == ["marker-claims", "marker-claims", "marker-leave", "marker-rooms"]
    assert good.closed


def test_the_model_column_names_the_model_the_server_serves(ev, tmp_path, settings):
    """llama-server ignores classifier.model; OpenAIBackend.model_name is what it serves."""
    files = ev.load_labels(_three_files(tmp_path))
    answers = {"marker-": _answer("HR")}
    served = StubBackend(answers)
    served.model_name = "Qwen3.5-4B-Q4_K_M.gguf"
    report = ev.evaluate(
        settings,
        files,
        [ev.parse_backend_spec("ollama,model=qwen3:14b"), ev.parse_backend_spec("openai")],
        warmup=0,
        backend_factory=_factory({"ollama": StubBackend(answers), "openai": served}),
    )

    ollama, openai = report["backends"]
    assert (ollama["model"], openai["model"]) == ("qwen3:14b", "Qwen3.5-4B-Q4_K_M.gguf")
    markdown = ev.render_markdown(report, files)
    assert "| openai | openai | Qwen3.5-4B-Q4_K_M.gguf |" in markdown


def test_the_report_holds_no_absolute_path(ev, tmp_path, settings, httpx_mock):
    """llama-server names its model by the path it was started with; the report must not.

    Through the real OpenAIBackend, with the server's answers mocked.
    """
    gguf = "Qwen3.5-4B-Q4_K_M.gguf"
    served = "C:" + "\\Users\\example\\polder\\models\\" + gguf  # built: hygiene flags literals
    base = settings.classifier.openai_base_url.rstrip("/")
    httpx_mock.add_response(url=f"{base}/v1/models", json={"data": [{"id": served}]})
    httpx_mock.add_response(url=f"{base}/health", status_code=200)
    httpx_mock.add_response(
        url=f"{base}/v1/chat/completions",
        json={"choices": [{"message": {"content": '{"domain": "HR", "confidence": 0.9}'}}]},
        is_reusable=True,
    )
    labels = _three_files(tmp_path)
    files = ev.load_labels(labels)

    report = ev.evaluate(
        settings, files, [ev.parse_backend_spec("openai")], labels=str(labels), warmup=0
    )
    output = tmp_path / "out" / "run.json"
    markdown = ev.write_report(report, files, output)

    [openai] = report["backends"]
    assert openai["status"] == "ok"
    assert openai["model"] == gguf
    assert f"| openai | openai | {gguf} |" in markdown
    # Inside the checkout: relative to the repository root; outside it: the file name only.
    assert report["config"] == f"agents/filesystem/{_EXAMPLE_CONFIG.name}"
    assert report["labels"] == labels.name
    assert f"- Configuration: `agents/filesystem/{_EXAMPLE_CONFIG.name}`" in markdown
    assert f"- Labeled set: `{labels.name}` (3 files)" in markdown
    for text in (output.read_text(encoding="utf-8"), markdown):
        for absolute in (served, str(tmp_path), str(_AGENT.parents[1]), "example\\"):
            assert absolute not in text
        assert "example\\\\" not in text  # the JSON spelling of a backslash


def test_the_keyword_pre_pass_is_off_unless_asked(ev, tmp_path, settings):
    path = _labels(
        tmp_path,
        {"invoice.md": "marker-inv invoice general ledger balance sheet"},
        [{"path": "invoice.md", "expected": "FINANCE"}],
    )
    files = ev.load_labels(path)
    stub = StubBackend({"marker-inv": _answer("LEGAL")})
    spec = [ev.parse_backend_spec("ollama")]

    off = ev.evaluate(settings, files, spec, warmup=0, backend_factory=_factory({"ollama": stub}))
    on = ev.evaluate(
        settings,
        files,
        spec,
        warmup=0,
        keyword_pre_pass=True,
        backend_factory=_factory({"ollama": stub}),
    )

    assert off["backends"][0]["results"][0].domain == "LEGAL"
    assert on["backends"][0]["results"][0].domain == "FINANCE"
    assert on["backends"][0]["results"][0].method == "keyword"
    assert stub.calls == ["marker-inv"]


def test_an_unusable_answer_counts_as_a_failure(ev, tmp_path, settings):
    files = ev.load_labels(_three_files(tmp_path))
    stub = StubBackend(
        {
            "marker-claims": ["not", "an", "object"],
            "marker-leave": _answer("HR"),
            "marker-rooms": _answer("FACILITIES"),
        }
    )
    report = ev.evaluate(
        settings,
        files,
        [ev.parse_backend_spec("ollama")],
        warmup=0,
        backend_factory=_factory({"ollama": stub}),
    )
    first = report["backends"][0]["results"][0]
    assert first.error_type == "UnusableAnswer"
    assert first.domain is None


def test_a_backend_that_cannot_start_or_is_unreachable_is_reported_not_run(ev, tmp_path, settings):
    files = ev.load_labels(_three_files(tmp_path))
    down = StubBackend({}, available=False)
    report = ev.evaluate(
        settings,
        files,
        [ev.parse_backend_spec("ollama"), ev.parse_backend_spec("openai")],
        backend_factory=_factory(
            {"ollama": ModuleNotFoundError("No module named 'ollama'"), "openai": down}
        ),
    )
    ollama, openai = report["backends"]
    assert ollama["status"].startswith("could not start: ModuleNotFoundError")
    assert openai["status"].startswith("not reachable at http://127.0.0.1:8005")
    assert down.calls == []
    assert report["agreement"] == []


def test_a_file_that_does_not_parse_is_a_failure_for_every_backend(ev, tmp_path, settings):
    path = _labels(
        tmp_path,
        {"a.md": "marker-a", "b.bin": "marker-b"},
        [{"path": "a.md", "expected": "HR"}, {"path": "b.bin", "expected": "HR"}],
    )
    files = ev.load_labels(path)
    stub = StubBackend({"marker-a": _answer("HR")})
    report = ev.evaluate(
        settings,
        files,
        [ev.parse_backend_spec("ollama")],
        backend_factory=_factory({"ollama": stub}),
    )
    results = report["backends"][0]["results"]
    assert results[1].method == "parse_error"
    assert results[1].error_type == "ParseError"
    assert report["backends"][0]["summary"]["failures"] == 1


def test_error_texts_name_no_absolute_path(ev, tmp_path, settings, monkeypatch):
    """#67: a parse error, a transport error, and a failed start keep no absolute path."""
    files = ev.load_labels(_three_files(tmp_path))
    home = tmp_path / "home" / "Jan de Vries"
    monkeypatch.setattr(ev.Path, "home", classmethod(lambda cls: home))
    missing = home / "corpus" / "claims.md"
    elsewhere = r"D:\private stuff\llama\llama-server.exe"  # hygiene: allow
    texts: dict[str, Any] = {f.path: "marker" for f in files}
    texts[files[0].path] = OSError(2, "No such file or directory", str(missing))
    monkeypatch.setattr(ev, "parse_files", lambda _files, _settings: texts)
    failing = StubBackend({"marker": RuntimeError(f"cannot run {elsewhere!r} from {home}/bin")})
    report = ev.evaluate(
        settings,
        files,
        [ev.parse_backend_spec("ollama"), ev.parse_backend_spec("openai")],
        backend_factory=_factory(
            {"ollama": failing, "openai": FileNotFoundError(f"{ev.REPO_ROOT / 'x.yaml'} missing")}
        ),
    )
    ollama, openai = report["backends"]
    errors = [r.error for r in ollama["results"]] + [openai["status"]]
    text = " | ".join(e or "" for e in errors)
    for leak in (str(tmp_path), "Jan de Vries", "private stuff", str(ev.REPO_ROOT)):
        assert leak not in text, text
    assert "claims.md" in ollama["results"][0].error
    assert "llama-server.exe" in ollama["results"][1].error
    assert "x.yaml missing" in openai["status"]


#: A repository root that none of the redaction tests' paths are under.
_REPO = PurePosixPath("/srv/repo/polder")


def _set_roots(
    ev,
    monkeypatch,
    home: PurePosixPath | PureWindowsPath,
    *,
    repo: PurePosixPath | PureWindowsPath = _REPO,
    real: PurePosixPath | PureWindowsPath | None = None,
) -> None:
    """Point the home, its real path, and the repository root at pure paths, for every OS."""
    monkeypatch.setattr(ev.Path, "home", classmethod(lambda cls: home))
    monkeypatch.setattr(ev, "_real_home", lambda path: path if real is None else str(real))
    monkeypatch.setattr(ev, "REPO_ROOT", repo)


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see and/or http://127.0.0.1:8005/v1 now", "see and/or http://127.0.0.1:8005/v1 now"),
        (r"open 'C:\Users\x\a b\doc.pdf' failed", "open 'doc.pdf' failed"),  # hygiene: allow
        (r"at \server\share\dir\f.txt", "at f.txt"),
        ("at /srv/data/f.txt: gone", "at f.txt: gone"),
        ("""open "/srv/O'Brien/x.pdf" failed""", 'open "x.pdf" failed'),
        ("{home}/Jan de Vries/a b/x.pdf", "~/\u2026/x.pdf"),
        ("write to {home}/Jan de Vries failed", "write to ~ failed"),
    ],
)
def test_redact_paths(ev, monkeypatch, tmp_path, text, expected):
    _set_roots(ev, monkeypatch, tmp_path / "Jan de Vries")
    # The home folder written with forward slashes, as YAML and llama.cpp print it.
    text = text.replace("{home}", tmp_path.as_posix())
    assert ev.redact_paths(text) == expected


@pytest.mark.parametrize(
    ("home", "text", "expected"),
    [
        (
            PurePosixPath("/srv/home/Jan de Vries"),
            "/srv/home/Jan de Vries/a b/x.pdf",
            "~/\u2026/x.pdf",
        ),
        (
            PurePosixPath("/srv/home/Jan de Vries"),
            "write to /srv/home/Jan de Vries/bin failed",
            "write to ~/bin failed",
        ),
        (
            PureWindowsPath(r"\\server.example.test\share\Jan de Vries"),
            r"open \\server.example.test\share\Jan de Vries\a b\x.pdf failed",
            "open ~/\u2026/x.pdf failed",
        ),
    ],
)
def test_redact_paths_home_with_spaces_on_every_os(ev, monkeypatch, home, text, expected):
    """#101: a home with a space in its name is redacted whole, whatever the OS runs the test."""
    _set_roots(ev, monkeypatch, home)
    assert ev.redact_paths(text) == expected


@pytest.mark.parametrize(
    ("home", "repo", "text", "expected"),
    [
        # A repository inside the home folder: the repository root wins, so no `~/src/polder`.
        (
            PurePosixPath("/srv/home/Jan de Vries"),
            PurePosixPath("/srv/home/Jan de Vries/src/polder"),
            "/srv/home/Jan de Vries/src/polder/conf/x.yaml missing",
            "conf/x.yaml missing",
        ),
        # A drive-letter home with a space, in the backslash form Windows prints.
        (
            PureWindowsPath(r"C:\Users\Jan de Vries"),  # hygiene: allow
            PurePosixPath("/srv/repo/polder"),
            r"open C:\Users\Jan de Vries\a b\x.pdf failed",  # hygiene: allow
            "open ~/\u2026/x.pdf failed",
        ),
        # A home that is only the start of a sibling folder's name is not a match.
        (
            PurePosixPath("/srv/home/Jan"),
            PurePosixPath("/srv/repo/polder"),
            "/srv/home/Janneke/x.pdf",
            "x.pdf",
        ),
    ],
)
def test_redact_paths_roots_on_every_os(ev, monkeypatch, home, repo, text, expected):
    """#101: the repository root, a drive-letter home, and a name prefix redact as intended."""
    _set_roots(ev, monkeypatch, home, repo=repo)
    redacted = ev.redact_paths(text)
    assert redacted == expected
    assert "Jan de Vries" not in redacted


@pytest.mark.parametrize(
    ("home", "text", "expected"),
    [
        (PurePosixPath("/Users/jan"), "/Users/jan", "~"),
        (PurePosixPath("/Users/jan"), "/Users/jan/x.pdf", "~/x.pdf"),
        (
            PurePosixPath("/Users/jan"),
            "/Users/jan/Library/CloudStorage/GoogleDrive-j@example.com/My Drive/x.pdf",
            "~/\u2026/x.pdf",
        ),
        (
            PurePosixPath("/Users/jan"),
            "open '/Users/jan/Library/CloudStorage/GoogleDrive-j@example.com/My Drive/x.pdf'",
            "open '~/\u2026/x.pdf'",
        ),
        (
            PureWindowsPath(r"C:\Users\jan"),  # hygiene: allow
            r"C:\Users\jan\OneDrive - Example Corp\a b\x.pdf",  # hygiene: allow
            "~/\u2026/x.pdf",
        ),
        (
            PurePosixPath("/srv/home/jan"),
            """open "/srv/home/jan/O'Brien/x y.pdf" failed""",
            'open "~/\u2026/x y.pdf" failed',
        ),
        # What the redaction writes is left as it is.
        (PurePosixPath("/srv/home/jan"), "see ~/bin and ~", "see ~/bin and ~"),
        (PurePosixPath("/srv/home/jan"), "~/x.pdf", "~/x.pdf"),
        (PurePosixPath("/srv/home/jan"), "~/\u2026/x.pdf", "~/\u2026/x.pdf"),
    ],
)
def test_redact_paths_keeps_only_the_file_name_below_the_home(
    ev, monkeypatch, home, text, expected
):
    """#104 item 1: folder names below the home, such as a cloud-storage account, are dropped."""
    _set_roots(ev, monkeypatch, home)
    redacted = ev.redact_paths(text)
    assert redacted == expected
    assert "example.com" not in redacted
    assert "Example Corp" not in redacted


@pytest.mark.parametrize(
    ("home", "real", "repo", "text", "expected"),
    [
        (
            PurePosixPath("/home/jan"),
            PurePosixPath("/data/users/jan"),
            PurePosixPath("/srv/repo/polder"),
            "/data/users/jan/a/x.pdf",
            "~/\u2026/x.pdf",
        ),
        # A Windows 8.3 short name, which the real path expands.
        (
            PureWindowsPath(r"C:\Users\JANDEV~1"),  # hygiene: allow
            PureWindowsPath(r"C:\Users\Jan de Vries"),  # hygiene: allow
            PurePosixPath("/srv/repo/polder"),
            r"open C:\Users\Jan de Vries\a\x.pdf failed",  # hygiene: allow
            "open ~/\u2026/x.pdf failed",
        ),
        # A repository inside the real home still wins over it.
        (
            PurePosixPath("/home/jan"),
            PurePosixPath("/data/users/jan"),
            PurePosixPath("/data/users/jan/src/polder"),
            "/data/users/jan/src/polder/conf/x.yaml and /home/jan/a/x.pdf",
            "conf/x.yaml and ~/\u2026/x.pdf",
        ),
    ],
)
def test_redact_paths_finds_the_home_through_its_real_path(
    ev, monkeypatch, home, real, repo, text, expected
):
    """#104 item 2: a home reached through a symlink (or a short name) is redacted too."""
    _set_roots(ev, monkeypatch, home, repo=repo, real=real)
    assert ev.redact_paths(text) == expected


@pytest.mark.skipif(sys.platform == "win32", reason="symlinks need extra rights on Windows")
def test_redact_paths_follows_a_symlinked_home(ev, monkeypatch, tmp_path):
    """#104 item 2: the real path of a symlinked home, as resolved corpus paths show it."""
    (tmp_path / "data" / "jan").mkdir(parents=True)
    (tmp_path / "home").symlink_to(tmp_path / "data", target_is_directory=True)
    monkeypatch.setattr(ev.Path, "home", classmethod(lambda cls: tmp_path / "home" / "jan"))
    monkeypatch.setattr(ev, "REPO_ROOT", _REPO)  # the real _real_home resolves the symlink
    real = (tmp_path / "data" / "jan").resolve()
    assert ev.redact_paths(f"open {real.as_posix()}/a/x.pdf failed") == "open ~/\u2026/x.pdf failed"


@pytest.mark.parametrize(
    ("home", "repo", "text", "expected"),
    [
        (
            PurePosixPath("/Users/jan"),
            PurePosixPath("/srv/repo/polder"),
            "/users/JAN/a/x.pdf",
            "~/\u2026/x.pdf",
        ),
        (
            PureWindowsPath(r"C:\Users\Jan"),  # hygiene: allow
            PurePosixPath("/srv/repo/polder"),
            r"c:\users\JAN\x.pdf",  # hygiene: allow
            "~/x.pdf",
        ),
        (
            PurePosixPath("/srv/home/jan"),
            PurePosixPath("/srv/Repo/Polder"),
            "/SRV/repo/polder/conf/x.yaml missing",
            "conf/x.yaml missing",
        ),
    ],
)
def test_redact_paths_ignores_case_on_every_os(ev, monkeypatch, home, repo, text, expected):
    """#104 item 3: a case-insensitive file system can print a root in another case."""
    _set_roots(ev, monkeypatch, home, repo=repo)
    assert ev.redact_paths(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # A longer folder name is not the home; the fallback keeps the file name only.
        ("/srv/home/jan@example.test/x.pdf", "x.pdf"),
        ("/srv/home/jan+1/x.pdf", "x.pdf"),
        ("/srv/home/jan(2)/x.pdf", "x.pdf"),
        # Punctuation after the home ends it.
        ("write to /srv/home/jan.", "write to ~."),
        ("/srv/home/jan: denied", "~: denied"),
        ("(/srv/home/jan)", "(~)"),
    ],
)
def test_redact_paths_ends_the_home_at_a_boundary(ev, monkeypatch, text, expected):
    """#104 item 4: the home ends at a separator, whitespace, a quote, or punctuation."""
    _set_roots(ev, monkeypatch, PurePosixPath("/srv/home/jan"))
    redacted = ev.redact_paths(text)
    assert redacted == expected
    assert "example.test" not in redacted


@pytest.mark.parametrize(
    ("home", "text", "expected"),
    [
        (PurePosixPath("/srv/home/Ren\u00e9"), "/srv/home/Rene\u0301/x.pdf", "~/x.pdf"),
        (PurePosixPath("/srv/home/Rene\u0301"), "/srv/home/Ren\u00e9/x.pdf", "~/x.pdf"),
        (PurePosixPath("/srv/home/jan"), "/srv/x/Rene\u0301.pdf", "Ren\u00e9.pdf"),
    ],
)
def test_redact_paths_matches_either_unicode_normalization(ev, monkeypatch, home, text, expected):
    """#104 item 5: macOS can print a name decomposed (NFD) while the home is composed (NFC)."""
    _set_roots(ev, monkeypatch, home)
    assert ev.redact_paths(text) == expected


@pytest.mark.parametrize(
    ("home", "text", "expected"),
    [
        (
            PurePosixPath("/Users/Jan de Vries"),
            "open file:///Users/Jan%20de%20Vries/a/x.pdf failed",
            "open ~/\u2026/x.pdf failed",
        ),
        (
            PureWindowsPath(r"C:\Users\Jan de Vries"),  # hygiene: allow
            "file:///c:/users/jan%20de%20vries/x.pdf",
            "~/x.pdf",
        ),
        (PurePosixPath("/srv/home/Ren\u00e9"), "file:///srv/home/Rene%CC%81/x.pdf", "~/x.pdf"),
        (PurePosixPath("/srv/home/jan"), "open file:///srv/data/x.pdf failed", "open x.pdf failed"),
        (PurePosixPath("/srv/home/jan"), "file://localhost/srv/data/x.pdf", "x.pdf"),
        (PurePosixPath("/srv/home/jan"), "FILE:/srv/data/x.pdf", "x.pdf"),
        # A URL with a host, and a URL that is not a file URL, stay as they are.
        (
            PurePosixPath("/srv/home/jan"),
            "file://nas.example.test/share/x.pdf",
            "file://nas.example.test/share/x.pdf",
        ),
        (
            PurePosixPath("/srv/home/jan"),
            "GET http://127.0.0.1:8005/v1 failed",
            "GET http://127.0.0.1:8005/v1 failed",
        ),
        # A path right after a colon.
        (PurePosixPath("/srv/home/jan"), "config:/srv/data/x.yaml", "config:x.yaml"),
        # Percent-encoded separators, and a host name in another case.
        (PurePosixPath("/home/jan"), "file:///home%2Fjan%2FClients%2Fx.pdf", "~/\u2026/x.pdf"),
        (PurePosixPath("/home/jan"), "file:///home%2fjan%5cx.pdf", "~/x.pdf"),
        (PurePosixPath("/home/jan"), "file://LOCALHOST/srv/data/x.pdf", "x.pdf"),
        (PurePosixPath("/home/jan"), "file://LocalHost/home/jan/x.pdf", "~/x.pdf"),
    ],
)
def test_redact_paths_reads_file_urls_and_paths_after_a_colon(
    ev, monkeypatch, home, text, expected
):
    """#104 item 6: a file URL, percent-encoded, and a path right after a colon are redacted."""
    _set_roots(ev, monkeypatch, home)
    assert ev.redact_paths(text) == expected


@pytest.mark.parametrize(
    ("home", "text", "expected"),
    [
        (
            PurePosixPath("/home/jan"),
            "open '/home/jan smith/Library/CloudStorage/GoogleDrive-x@example.com/x.pdf' failed",
            "open 'x.pdf' failed",
        ),
        (
            PurePosixPath("/home/jan"),
            "open /home/jan smith/Library/CloudStorage/GoogleDrive-x@example.com/x.pdf failed",
            "open x.pdf failed",
        ),
        (
            PureWindowsPath(r"C:\Users\Jan de Vries"),  # hygiene: allow
            r"open 'C:\Users\Jan de Vries smith\Clients\x.pdf' failed",  # hygiene: allow
            "open 'x.pdf' failed",
        ),
        (PurePosixPath("/home/jan"), "/home/jan's files/x.pdf", "x.pdf"),
        # The home itself, followed by words or punctuation, is still the home.
        (PurePosixPath("/home/jan"), "write to /home/jan failed", "write to ~ failed"),
        (PurePosixPath("/home/jan"), "write to /home/jan.", "write to ~."),
    ],
)
def test_redact_paths_keeps_the_file_name_in_a_folder_named_like_the_home(
    ev, monkeypatch, home, text, expected
):
    """#104 review: a folder whose name starts with the home's keeps no folder name."""
    _set_roots(ev, monkeypatch, home)
    redacted = ev.redact_paths(text)
    assert redacted == expected
    for leak in ("smith", "example.com", "Clients", "files"):
        assert leak not in redacted


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("/home/jan/Jan's Files/Clients/x.pdf failed", "~/\u2026/x.pdf failed"),
        ("open '/home/jan/Jan's Files/Clients/x.pdf' failed", "open '~/\u2026/x.pdf' failed"),
        (r"D:\OneDrive - Example Corp\Clients\x.pdf failed", "x.pdf failed"),  # hygiene: allow
        ("/Volumes/Backup Disk/Clients/Acme Corp/x.pdf failed", "x.pdf failed"),
        ("/srv/Jan's Files/Clients/x.pdf", "x.pdf"),
        ("open '/srv/Jan's Files/Clients/x.pdf' failed", "open 'x.pdf' failed"),
        # A quote that is never closed.
        ("open '/srv/Jan's Files/Clients/x.pdf failed", "open 'x.pdf failed"),
        # What is not a path stays; over-redaction across "and/or" is accepted.
        ("a / b", "a / b"),
        ("see and/or http://127.0.0.1:8005/v1 now", "see and/or http://127.0.0.1:8005/v1 now"),
        ("/srv/x.pdf and/or y", "or y"),
    ],
)
def test_redact_paths_reads_folder_names_with_apostrophes_and_spaces(
    ev, monkeypatch, text, expected
):
    """#104 review: an apostrophe or a space in a folder name does not keep the folders after it."""
    _set_roots(ev, monkeypatch, PurePosixPath("/home/jan"))
    redacted = ev.redact_paths(text)
    assert redacted == expected
    for leak in ("Clients", "Example Corp", "Backup Disk", "Files"):
        assert leak not in redacted


@pytest.mark.parametrize(
    "text",
    [
        "'/Users/jan/Library/CloudStorage/GoogleDrive-jan@example.com/'",
        "listing /Users/jan/Library/CloudStorage/GoogleDrive-jan@example.com/ failed",
        "file:///Users/jan/Library/CloudStorage/GoogleDrive-jan%40example.com/",
    ],
)
def test_redact_paths_hides_a_folder_below_the_home_that_ends_the_path(ev, monkeypatch, text):
    """#104 review: a path that ends in a separator names a folder, maybe an account's."""
    _set_roots(ev, monkeypatch, PurePosixPath("/Users/jan"))
    redacted = ev.redact_paths(text)
    assert "~/\u2026" in redacted
    assert "GoogleDrive" not in redacted


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            "open '/home/jan smith/Library/CloudStorage/GoogleDrive-x@example.com/' failed",
            "open '\u2026' failed",
        ),
        (
            "listing /home/jan smith/Library/CloudStorage/GoogleDrive-x@example.com/ failed",
            "listing \u2026 failed",
        ),
        ("open /home/jan smith/Clients/x.pdf failed", "open x.pdf failed"),
    ],
)
def test_redact_paths_hides_a_folder_that_ends_a_path_in_a_folder_named_like_the_home(
    ev, monkeypatch, text, expected
):
    """#104 review: as below the home, a folder path's last folder (an account's) stays out."""
    _set_roots(ev, monkeypatch, PurePosixPath("/home/jan"))
    redacted = ev.redact_paths(text)
    assert redacted == expected
    assert "GoogleDrive" not in redacted


def test_redact_paths_redacts_a_repository_root_that_is_the_home_as_the_home(ev, monkeypatch):
    """#104 review: a repository root equal to the home does not keep the folders below it."""
    home = PurePosixPath("/Users/jan")
    _set_roots(ev, monkeypatch, home, repo=home)
    text = "/Users/jan/Library/CloudStorage/GoogleDrive-j@example.com/My Drive/x.pdf"
    assert ev.redact_paths(text) == "~/\u2026/x.pdf"


def test_redact_paths_can_run_text_together(ev, monkeypatch):
    """#104 item 7, accepted: redacting a repository root can join the text around it."""
    _set_roots(ev, monkeypatch, PurePosixPath("/home/jan"), repo=PurePosixPath("/app"))
    redacted = ev.redact_paths("GET http://127.0.0.1:8005/app/v1 failed")
    assert redacted == "GET http://127.0.0.1:8005v1 failed"


@pytest.mark.parametrize(
    ("home", "text"),
    [
        (PurePosixPath("/home/jan"), "/" * 200_000 + "x"),
        (PurePosixPath("/home/jan"), "\\" * 200_000 + "x"),
        (PurePosixPath("/home/jan"), "%2F" * 50_000 + "x"),
        (PurePosixPath("/home/jan"), "/home/jan" + " a" * 50_000),
        (PurePosixPath("/home/jan"), "'/home/jan/a b" * 10_000),
        (PurePosixPath("/home/jan"), "'" + "/a b" * 50_000),
        (PurePosixPath("/home/jan"), "file:/" * 50_000),
        (PurePosixPath("/home/jan"), "a /" * 50_000),
        (PureWindowsPath(r"C:\Users\jan"), "x'C:\\Users\\jan\\a " * 10_000),  # hygiene: allow
    ],
)
def test_redact_paths_takes_linear_time(ev, monkeypatch, home, text):
    """#104 review: callers redact a whole error text before they cut it, so it can be long."""
    _set_roots(ev, monkeypatch, home)
    start = time.perf_counter()
    ev.redact_paths(text)
    # About 0.2 s here; the old quadratic patterns took minutes. 5 s leaves room on a busy CI
    # runner and still fails on a quadratic regression.
    assert time.perf_counter() - start < 5.0


# --- Report ----------------------------------------------------------------------------------


def _run_and_write(ev, tmp_path, settings, *, show_model_text: bool):
    files = ev.load_labels(_three_files(tmp_path))
    stub = StubBackend(
        {
            "marker-claims": _answer("FINANCE"),
            "marker-leave": ValueError(f"LLM returned invalid JSON: {SECRET}"),
            "marker-rooms": _answer("HR"),
        }
    )
    other = StubBackend(
        {
            "marker-claims": _answer("FINANCE"),
            "marker-leave": _answer("HR"),
            "marker-rooms": _answer("FACILITIES"),
        }
    )
    report = ev.evaluate(
        settings,
        files,
        [ev.parse_backend_spec("ollama"), ev.parse_backend_spec("openai,label=llama")],
        labels="labels.yaml",
        show_model_text=show_model_text,
        backend_factory=_factory({"ollama": stub, "openai": other}),
    )
    output = tmp_path / "out" / "run.json"
    markdown = ev.write_report(report, files, output)
    return markdown, output


def test_the_report_is_written_as_json_and_markdown_without_model_text(ev, tmp_path, settings):
    markdown, output = _run_and_write(ev, tmp_path, settings, show_model_text=False)

    data = json.loads(output.read_text(encoding="utf-8"))
    assert [b["label"] for b in data["backends"]] == ["ollama", "llama"]
    assert data["backends"][0]["results"][0]["domain"] == "FINANCE"
    assert data["agreement"][0]["rate"] == 0.5
    assert output.with_suffix(".md").read_text(encoding="utf-8") == markdown
    assert "| `rooms.md` | FACILITIES | HR 0.90 acceptable | FACILITIES 0.90 ok |" in markdown
    assert "FAILED (ValueError)" in markdown
    assert "## Confusion: llama" in markdown
    assert "| ollama / llama | 2 | 1 | 50.0% |" in markdown
    for text in (output.read_text(encoding="utf-8"), markdown):
        assert SECRET not in text


def test_model_text_is_included_on_request(ev, tmp_path, settings):
    markdown, output = _run_and_write(ev, tmp_path, settings, show_model_text=True)
    data = json.loads(output.read_text(encoding="utf-8"))
    assert SECRET in data["backends"][1]["results"][0]["rationale"]
    assert SECRET in markdown  # the invalid-JSON message in the failures list


def test_percentile_is_nearest_rank(ev):
    assert ev.percentile([], 50) is None
    assert ev.percentile([30.0, 10.0, 20.0], 50) == 20.0
    assert ev.percentile([float(v) for v in range(1, 21)], 95) == 19.0


# --- Command line ----------------------------------------------------------------------------


def test_main_runs_the_example_set_and_exits_0(ev, tmp_path, settings, monkeypatch, capsys):
    stubs = {
        "ollama": StubBackend({"": _answer("HR")}),
        "openai": StubBackend({"": _answer("HR")}),
    }
    monkeypatch.setattr(ev, "create_backend", _factory(stubs))
    output = tmp_path / "r.json"

    code = ev.main(["--config", str(_EXAMPLE_CONFIG), "--output", str(output), "--warmup", "0"])

    assert code == 0
    assert "## Per file" in capsys.readouterr().out
    data = json.loads(output.read_text(encoding="utf-8"))
    # Relative to the repository root, never the absolute path of this checkout.
    assert data["config"] == f"agents/filesystem/{_EXAMPLE_CONFIG.name}"
    assert data["labels"] == "agents/filesystem/eval/labels.example.yaml"
    assert data["agreement"][0] == {
        "a": "ollama",
        "b": "openai",
        "compared": 8,
        "agree": 8,
        "rate": 1.0,
    }


def test_main_exits_1_when_a_backend_is_not_usable(ev, tmp_path, settings, monkeypatch):
    stubs = {"ollama": StubBackend({"": _answer("HR")}), "openai": StubBackend({}, available=False)}
    monkeypatch.setattr(ev, "create_backend", _factory(stubs))
    args = ["--config", str(_EXAMPLE_CONFIG), "--output", str(tmp_path / "r.json")]
    assert ev.main(args) == 1


@pytest.mark.parametrize(
    "extra",
    [
        ["--labels", "missing.yaml"],
        ["--backend", "ollama", "--backend", "ollama"],
        ["--backend", "openai,bogus=1"],
    ],
)
def test_main_exits_2_on_an_unusable_setup(ev, tmp_path, settings, extra, capsys):
    args = ["--config", str(_EXAMPLE_CONFIG), "--output", str(tmp_path / "r.json"), *extra]
    assert ev.main(args) == 2
    assert "ERROR" in capsys.readouterr().err
    assert not (tmp_path / "r.json").exists()
