"""Tests for tools/sync-labels.py: the label file's schema and the plan against a fake gh.

Offline: no ``gh`` is run; a fake runner records its argument lists.

    uv run pytest tools/tests/test_sync_labels.py -q
"""

from __future__ import annotations

import importlib.util
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import pytest
import yaml

TOOLS_DIR = Path(__file__).resolve().parent.parent
REPO_ROOT = TOOLS_DIR.parent


def _load() -> Any:
    if "sync_labels" in sys.modules:
        return sys.modules["sync_labels"]
    spec = importlib.util.spec_from_file_location("sync_labels", TOOLS_DIR / "sync-labels.py")
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


sync_labels = _load()
Label = sync_labels.Label

REQUIRED = {
    "bug", "documentation", "duplicate", "enhancement", "good first issue", "help wanted",
    "invalid", "question", "wontfix", "beta-test", "needs-info", "ready", "in-progress",
    "pr-open", "kind/bug", "kind/feature", "area/agents", "area/profiles", "needs-triage",
    "sev/blocker", "sev/major", "sev/minor", "os/windows", "os/macos", "os/linux",
    "hw/amd-unified", "hw/apple", "hw/cpu", "hw/gpu",
    "sp/1", "sp/2", "sp/3", "sp/5", "sp/8", "sp/13", "next-up",
}  # fmt: skip


class FakeGh:
    """Answers ``gh label list`` from a fixed list and records every other call."""

    def __init__(self, remote: list[dict[str, str]]) -> None:
        self.remote = remote
        self.calls: list[list[str]] = []

    def __call__(self, args: Sequence[str]) -> str:
        self.calls.append(list(args))
        if list(args[:2]) == ["label", "list"]:
            return json.dumps(self.remote)
        return ""


def test_the_committed_label_file_is_valid_and_complete() -> None:
    labels = sync_labels.load_labels()
    assert {label.name for label in labels} == REQUIRED
    assert all(len(label.color) == 6 for label in labels)
    assert all(label.description for label in labels)


def test_the_issue_forms_only_use_labels_in_the_file() -> None:
    known = {label.name for label in sync_labels.load_labels()}
    for form in (REPO_ROOT / ".github" / "ISSUE_TEMPLATE").glob("*.yml"):
        document = yaml.safe_load(form.read_text(encoding="utf-8"))
        if "labels" in document:
            assert set(document["labels"]) <= known, form.name


def test_beta_report_form_has_the_required_fields() -> None:
    form = yaml.safe_load(
        (REPO_ROOT / ".github" / "ISSUE_TEMPLATE" / "beta_report.yml").read_text(encoding="utf-8")
    )
    assert form["labels"] == ["beta-test", "needs-triage"]
    by_id = {item["id"]: item for item in form["body"] if "id" in item}
    assert by_id["diagnostics"]["attributes"]["render"] == "json"
    assert by_id["privacy"]["type"] == "checkboxes"
    assert by_id["privacy"]["attributes"]["options"][0]["required"] is True
    for field in ("what-happened", "expected", "reproduce", "os", "hardware", "version"):
        assert by_id[field]["validations"]["required"] is True
    assert "bios-video-memory" in by_id


def _doc(*items: dict[str, Any]) -> dict[str, Any]:
    return {"labels": list(items)}


@pytest.mark.parametrize(
    "raw",
    [
        None,
        {},
        {"labels": []},
        _doc("just a string"),
        _doc({"color": "aaaaaa"}),
        _doc({"name": "x", "color": "#aaaaaa"}),
        _doc({"name": "x", "color": 999999}),  # YAML read an unquoted number
        _doc({"name": "x", "color": "aaa"}),
        _doc({"name": "x" * 51, "color": "aaaaaa"}),
        _doc({"name": "x", "color": "aaaaaa", "description": "d" * 101}),
        _doc({"name": "x", "color": "aaaaaa", "extra": 1}),
        _doc({"name": "X", "color": "aaaaaa"}, {"name": "x", "color": "bbbbbb"}),
    ],
)
def test_invalid_label_files_are_refused(raw: Any) -> None:
    with pytest.raises(sync_labels.LabelError):
        sync_labels.parse_labels(raw)


def test_colors_are_normalized_to_lower_case() -> None:
    (label,) = sync_labels.parse_labels(_doc({"name": "x", "color": "ABCDEF"}))
    assert label == Label("x", "abcdef", "")


WANTED = [
    Label("bug", "d73a4a", "Broken"),
    Label("new-one", "112233", "Fresh"),
    Label("Recolor", "ffffff", "Same words"),
    Label("redescribe", "000000", "New words"),
]
REMOTE = [
    {"name": "bug", "color": "D73A4A", "description": "Broken"},  # same, case aside
    {"name": "recolor", "color": "abcdef", "description": "Same words"},
    {"name": "redescribe", "color": "000000", "description": "Old words"},
    {"name": "legacy", "color": "000000", "description": ""},
]


def test_dry_run_plans_and_changes_nothing() -> None:
    gh = FakeGh(REMOTE)
    lines: list[str] = []
    changes = sync_labels.sync(WANTED, apply=False, gh=gh, out=lines.append)
    assert changes == 3
    assert [call[:2] for call in gh.calls] == [["label", "list"]]  # nothing was written
    assert "would create: new-one" in lines
    assert "would update: Recolor (color abcdef -> ffffff)" in lines
    assert "would update: redescribe (description)" in lines
    assert not any("bug" in line and "would" in line for line in lines)
    assert "not in the file, left alone: legacy" in lines
    assert lines[-2:] == [
        "3 to change, 1 already correct (dry run)",
        "run again with --apply to make these changes",
    ]


def test_apply_creates_and_edits_with_argument_lists_and_never_deletes() -> None:
    gh = FakeGh(REMOTE)
    sync_labels.sync(WANTED, apply=True, repo="example/repo", gh=gh, out=lambda _: None)
    writes = [call for call in gh.calls if call[:2] != ["label", "list"]]
    assert writes == [
        [
            "label",
            "create",
            "new-one",
            "--color",
            "112233",
            "--description",
            "Fresh",
            "--repo",
            "example/repo",
        ],
        [
            "label",
            "edit",
            "Recolor",
            "--color",
            "ffffff",
            "--description",
            "Same words",
            "--repo",
            "example/repo",
        ],
        [
            "label",
            "edit",
            "redescribe",
            "--color",
            "000000",
            "--description",
            "New words",
            "--repo",
            "example/repo",
        ],
    ]
    assert not any("delete" in call for call in gh.calls)
    assert gh.calls[0][-2:] == ["--repo", "example/repo"]


def test_a_second_run_finds_nothing_to_do() -> None:
    remote = [
        {"name": label.name, "color": label.color, "description": label.description}
        for label in WANTED
    ]
    gh = FakeGh(remote)
    assert sync_labels.sync(WANTED, apply=True, gh=gh, out=lambda _: None) == 0
    assert len(gh.calls) == 1


def test_main_defaults_to_a_dry_run(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    gh = FakeGh([])
    monkeypatch.setattr(sync_labels, "run_gh", gh)
    assert sync_labels.main([]) == 0
    out = capsys.readouterr().out
    assert out.count("would create:") == len(REQUIRED)
    assert [call[:2] for call in gh.calls] == [["label", "list"]]


def test_apply_and_dry_run_exclude_each_other() -> None:
    with pytest.raises(SystemExit):
        sync_labels.main(["--apply", "--dry-run"])


def test_a_gh_failure_is_an_error_exit(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def failing(args: Sequence[str]) -> str:
        raise sync_labels.LabelError("gh label list failed: not logged in")

    monkeypatch.setattr(sync_labels, "run_gh", failing)
    assert sync_labels.main([]) == 1
    assert "not logged in" in capsys.readouterr().err
