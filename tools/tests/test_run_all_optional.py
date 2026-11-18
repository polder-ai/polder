"""Tests for run-all's `optional:` key: a service Polder runs without (#51).

An optional service whose prerequisites are missing (its program is not installed) is skipped
with one notice. It is not a missing prerequisite and not a configuration problem. A service
without the key behaves as before.

    uv run pytest tools/tests/test_run_all_optional.py -q
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

TOOLS_DIR = Path(__file__).resolve().parent.parent

REASON = "only needed for `classifier.backend: ollama` or vision OCR"


def _load_run_all():
    # The file name has a hyphen, so a plain import cannot reach it. Reuse the module another
    # test file loaded: run-all keeps module state (the active profile) on it.
    if "run_all" in sys.modules:
        return sys.modules["run_all"]
    if str(TOOLS_DIR) not in sys.path:
        sys.path.insert(0, str(TOOLS_DIR))
    spec = importlib.util.spec_from_file_location("run_all", TOOLS_DIR / "run-all.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["run_all"] = module
    spec.loader.exec_module(module)
    return module


run_all = _load_run_all()


@pytest.fixture
def no_ollama(monkeypatch):
    """No Ollama binary anywhere, and nothing listening on its address."""
    monkeypatch.delenv("POLDER_OLLAMA_BIN", raising=False)
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: None)
    monkeypatch.setattr(run_all, "is_listening", lambda address: False)


def _ollama(**extra: Any) -> dict[str, Any]:
    return {
        "type": "ollama",
        "args": ["serve"],
        "env": {"OLLAMA_HOST": "127.0.0.1:11434"},
        "skip_if_listening": "127.0.0.1:11434",
        **extra,
    }


def _entry(spec: dict[str, Any]) -> dict[str, Any]:
    report = run_all.preflight_report(
        [("ollama", spec)], "cpu-16gb", listening=lambda address: False, owner=lambda port: None
    )
    [entry] = report["services"]
    return entry


def test_the_shipped_ollama_service_is_optional_and_says_what_needs_it():
    spec = run_all.load_services(run_all.DEFAULT_CONFIG)["ollama"]

    assert spec["optional"] == REASON


@pytest.mark.parametrize(
    ("optional", "expected"),
    [(REASON, f"not installed; {REASON}"), (True, "not installed")],
    ids=["with-reason", "true"],
)
def test_preflight_skips_an_optional_service_without_its_program(no_ollama, optional, expected):
    entry = _entry(_ollama(optional=optional))

    assert (entry["skipped"], entry["skip_kind"]) == (expected, "optional")
    assert entry["prereqs"] == [], "no install hint: Polder runs without it"
    assert (entry["config_path"], entry["busy"]) == ("", False)


def test_preflight_still_checks_an_optional_service_whose_program_is_there(monkeypatch):
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: "/usr/bin/ollama")
    monkeypatch.setattr(run_all, "is_listening", lambda address: False)

    entry = _entry(_ollama(optional=REASON))

    assert (entry["skipped"], entry["skip_kind"], entry["prereqs"]) == ("", "", [])


def test_preflight_reports_a_served_optional_service_as_served(monkeypatch):
    # Another Ollama (the tray app) already answers: that stays a `served` skip.
    monkeypatch.setattr(run_all, "resolve_ollama", lambda: None)
    report = run_all.preflight_report(
        [("ollama", _ollama(optional=REASON))],
        "cpu-16gb",
        listening=lambda address: True,
        owner=lambda port: "ollama (pid 9)",
    )

    [entry] = report["services"]
    assert entry["skip_kind"] == "served"


def test_preflight_keeps_the_hint_for_a_service_that_is_not_optional(no_ollama):
    for spec in (_ollama(), _ollama(optional=False)):
        entry = _entry(spec)

        assert (entry["skipped"], entry["skip_kind"]) == ("", "")
        assert len(entry["prereqs"]) == 1
        assert "ollama not found" in entry["prereqs"][0]


def test_a_missing_optional_program_is_not_a_missing_prerequisite(no_ollama):
    assert run_all._missing_prereqs([("ollama", _ollama(optional=REASON))]) == []

    missing = run_all._missing_prereqs([("ollama", _ollama())])
    assert len(missing) == 1
    assert "ollama not found" in missing[0]


def test_run_skips_an_optional_service_without_its_program_with_a_notice(no_ollama, capsys):
    rc = run_all.run([("ollama", _ollama(optional=REASON))])

    out, err = capsys.readouterr()
    assert rc == 0
    assert f"ollama skipped: not installed; {REASON}" in out
    assert "configuration problem" not in out + err
    assert "no service could be resolved" not in err


def test_run_still_reports_a_service_that_is_not_optional_as_a_configuration_problem(
    no_ollama, capsys
):
    rc = run_all.run([("ollama", _ollama())])

    out, err = capsys.readouterr()
    assert rc == 1
    assert "ollama: configuration problem" in err
    assert "ollama skipped" not in out
