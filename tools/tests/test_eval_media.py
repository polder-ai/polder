"""Unit tests for the media evaluation runner (tools/eval-media.py).

Everything here works on synthetic, hand-written agent responses: no live agent, no network, no
real data files. The down-agent path is covered with a fetch stub that raises, so the runner is
never pointed at a real endpoint from the tests.
"""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

import pytest

# eval-media.py has a dash in its name (operator-tool convention), so it is loaded via importlib
# instead of a plain import.
TOOLS_DIR = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location("eval_media", TOOLS_DIR / "eval-media.py")
assert _spec is not None
assert _spec.loader is not None
eval_media = importlib.util.module_from_spec(_spec)
sys.modules["eval_media"] = eval_media
_spec.loader.exec_module(eval_media)

EXAMPLE_DATASET = TOOLS_DIR.parent / "eval" / "media-questions.example.yaml"


def _question(**overrides: Any) -> Any:
    defaults: dict[str, Any] = {
        "id": "q",
        "question": "test question",
        "source": "confluence",
        "doc": "1002",
        "images": [],
        "note": "",
        "template": False,
    }
    defaults.update(overrides)
    return eval_media.Question(**defaults)


# ---------------------------------------------------------------------------
# Canned agent responses (synthetic JSON, same shape as the live servers)
# ---------------------------------------------------------------------------

# POST /v1/search responses ({"hits": [...]}): the keys of a contract v1 hit that the tool reads.
CONFLUENCE_SEARCH_JSON = json.dumps(
    {
        "hits": [
            {
                "n": 1,
                "score": 0.91,
                "document": {"title": "Another page"},
                "images": [],
                "extra": {"space_key": "DOCS", "page_id": "1001"},
            },
            {
                "n": 2,
                "score": 0.88,
                "document": {"title": "Create a signature"},
                "images": [
                    {"media_id": "a" * 64, "file_name": "image-2025-01-01_10-00-00.png"},
                    {"media_id": "b" * 64, "file_name": "company-logo.png"},
                ],
                "extra": {"space_key": "DOCS", "page_id": "1002"},
            },
        ],
    }
)

JIRA_SEARCH_JSON = json.dumps(
    {
        "hits": [
            {"n": 1, "score": 0.8, "images": [], "extra": {"issue_key": "PROJ-7"}},
            {
                "n": 2,
                "score": 0.7,
                "images": [{"media_id": "c" * 64, "file_name": "screenshot-01.png"}],
                "extra": {"issue_key": "PROJ-123"},
            },
        ],
    }
)

FILESYSTEM_SEARCH_JSON = json.dumps(
    {
        "hits": [
            {
                "n": 1,
                "score": 0.9,
                "document": {
                    "path": "/srv/docs/Production/line-3/emergency-stop-manual.pdf",
                    "source_url": None,
                },
                "images": [{"media_id": "d" * 64, "file_name": "page-4-photo.png"}],
                "extra": {"relpath": "Production/line-3/emergency-stop-manual.pdf"},
            },
        ],
    }
)


def confluence_hits(top_k: int = 5) -> list[dict[str, Any]]:
    return eval_media.hits_from_payload(json.loads(CONFLUENCE_SEARCH_JSON), top_k)


# ---------------------------------------------------------------------------
# Payload parsing
# ---------------------------------------------------------------------------


class _Response:
    def __init__(self, body: str) -> None:
        self._body = body

    def __enter__(self) -> _Response:
        return self

    def __exit__(self, *_exc: object) -> None:
        return None

    def read(self) -> bytes:
        return self._body.encode("utf-8")


def test_every_agent_is_asked_over_v1_search(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[tuple[str, dict[str, Any]]] = []

    def urlopen(request: Any, timeout: float) -> _Response:
        asked.append((request.full_url, json.loads(request.data)))
        return _Response(CONFLUENCE_SEARCH_JSON)

    monkeypatch.setattr(eval_media.urllib.request, "urlopen", urlopen)

    hits = eval_media.fetch_hits("q", endpoint="http://127.0.0.1:8888/", top_k=1, timeout=1)

    assert [h["extra"]["page_id"] for h in hits] == ["1001"]
    assert asked == [("http://127.0.0.1:8888/v1/search", {"query": "q", "top_k": 1})]


def test_top_k_stays_within_the_contract(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(sys, "argv", ["eval-media.py", "--top-k", "51"])
    with pytest.raises(SystemExit):
        eval_media.main()
    assert "between 1 and 50" in capsys.readouterr().err


def test_search_payload_yields_hits_truncated_to_top_k() -> None:
    payload = json.loads(JIRA_SEARCH_JSON)
    assert len(eval_media.hits_from_payload(payload, 1)) == 1
    assert len(eval_media.hits_from_payload(payload, 5)) == 2


@pytest.mark.parametrize("payload", [{}, {"sources": []}, {"hits": "broken"}])
def test_a_response_without_a_hits_list_is_an_agent_error(payload: dict[str, Any]) -> None:
    with pytest.raises(eval_media.AgentError):
        eval_media.hits_from_payload(payload, 5)


# ---------------------------------------------------------------------------
# R1 - findability
# ---------------------------------------------------------------------------


def test_r1_finds_confluence_page_by_id_and_reports_rank() -> None:
    score = eval_media.score_question(_question(), confluence_hits())
    assert score.r1_ok
    assert score.r1_rank == 2


def test_r1_finds_confluence_page_by_title_fragment() -> None:
    q = _question(doc="create a signature")
    score = eval_media.score_question(q, confluence_hits())
    assert score.r1_ok
    assert score.r1_rank == 2


def test_r1_misses_when_document_absent() -> None:
    q = _question(doc="99999999")
    score = eval_media.score_question(q, confluence_hits())
    assert not score.r1_ok
    assert score.r1_rank is None
    assert "not in the top 2" in score.r1_detail


def test_r1_jira_issue_key_is_exact_but_case_insensitive() -> None:
    hits = eval_media.hits_from_payload(json.loads(JIRA_SEARCH_JSON), 5)
    q = _question(source="jira", doc="proj-123")
    assert eval_media.score_question(q, hits).r1_rank == 2
    # "PROJ-12" is a different issue, not a fragment of PROJ-123.
    q_partial = _question(source="jira", doc="PROJ-12")
    assert not eval_media.score_question(q_partial, hits).r1_ok


def test_r1_filesystem_fragment_matches_across_slash_styles() -> None:
    hits = eval_media.hits_from_payload(json.loads(FILESYSTEM_SEARCH_JSON), 5)
    for fragment in ("line-3/emergency", "Line-3\\Emergency-Stop-Manual.pdf"):
        q = _question(source="filesystem", doc=fragment)
        assert eval_media.score_question(q, hits).r1_rank == 1, fragment


# ---------------------------------------------------------------------------
# R2 - the right image travels with the hit
# ---------------------------------------------------------------------------


def test_r2_matches_expected_file_name_fragment() -> None:
    q = _question(images=["image-2025-01-01"])
    score = eval_media.score_question(q, confluence_hits())
    assert score.r2_ok
    assert "image-2025-01-01" in score.r2_detail


def test_r2_without_expected_fragment_passes_on_any_image() -> None:
    score = eval_media.score_question(_question(), confluence_hits())
    assert score.r2_ok
    assert "2 image(s)" in score.r2_detail


def test_r2_fails_when_expected_fragment_is_absent() -> None:
    q = _question(images=["does-not-exist"])
    score = eval_media.score_question(q, confluence_hits())
    assert not score.r2_ok
    assert "does-not-exist" in score.r2_detail


def test_r2_fails_on_hit_without_images() -> None:
    q = _question(doc="1001")  # the rank-1 source carries an empty images[]
    score = eval_media.score_question(q, confluence_hits())
    assert score.r1_ok
    assert not score.r2_ok
    assert "no images[]" in score.r2_detail


def test_r2_fails_when_r1_missed() -> None:
    q = _question(doc="99999999", images=["image-2025-01-01"])
    score = eval_media.score_question(q, confluence_hits())
    assert not score.r2_ok
    assert "R1" in score.r2_detail


def test_r2_requires_every_listed_fragment() -> None:
    q = _question(images=["image-2025-01-01", "missing-diagram"])
    score = eval_media.score_question(q, confluence_hits())
    assert not score.r2_ok
    assert "missing-diagram" in score.r2_detail


# ---------------------------------------------------------------------------
# R3 - boilerplate leak counter
# ---------------------------------------------------------------------------


def test_r3_counts_images_across_all_hits() -> None:
    score = eval_media.score_question(_question(), confluence_hits())
    assert score.r3_image_count == 2
    assert not score.r3_flagged


def test_r3_flags_suspiciously_many_images() -> None:
    hits = confluence_hits()
    hits[0]["images"] = [{"media_id": f"{i:064x}", "file_name": f"logo-{i}.png"} for i in range(15)]
    score = eval_media.score_question(_question(), hits, r3_threshold=10)
    assert score.r3_image_count == 17
    assert score.r3_flagged


# ---------------------------------------------------------------------------
# Evaluation loop: template skipping and down-agent handling
# ---------------------------------------------------------------------------


def test_templates_are_skipped_without_calling_the_agent() -> None:
    calls: list[str] = []

    def fetch(source: str, text: str) -> list[dict[str, Any]]:
        calls.append(source)
        return confluence_hits()

    questions = [
        _question(id="real"),
        _question(id="placeholder", template=True, doc="PLACEHOLDER"),
    ]
    results, down = eval_media.run_evaluation(questions, fetch, top_k=5)
    assert calls == ["confluence"]
    assert results[1].status == eval_media.STATUS_SKIPPED
    assert down == {}
    assert eval_media.all_passed(results)


def test_unreachable_agent_is_marked_and_not_called_again() -> None:
    calls: list[str] = []

    def fetch(source: str, text: str) -> list[dict[str, Any]]:
        calls.append(text)
        raise eval_media.AgentDown("connection refused")

    questions = [_question(id="a", question="first"), _question(id="b", question="second")]
    results, down = eval_media.run_evaluation(questions, fetch, top_k=5)
    assert calls == ["first"]
    assert [r.status for r in results] == [eval_media.STATUS_UNREACHABLE] * 2
    assert "confluence" in down
    assert not eval_media.all_passed(results)


def test_agent_error_does_not_mark_the_agent_down() -> None:
    calls: list[str] = []

    def fetch(source: str, text: str) -> list[dict[str, Any]]:
        calls.append(text)
        if text == "broken":
            raise eval_media.AgentError("HTTP 500 on /v1/search")
        return confluence_hits()

    questions = [
        _question(id="a", question="broken"),
        _question(id="b", question="fine"),
    ]
    results, down = eval_media.run_evaluation(questions, fetch, top_k=5)
    # An HTTP error is not "down": the next question is still attempted.
    assert calls == ["broken", "fine"]
    assert results[0].status == eval_media.STATUS_ERROR
    assert results[1].status == eval_media.STATUS_SCORED
    assert down == {}
    assert not eval_media.all_passed(results)


# ---------------------------------------------------------------------------
# Dataset loading
# ---------------------------------------------------------------------------


def _write_dataset(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "media-questions.yaml"
    path.write_text(body, encoding="utf-8")
    return path


def test_load_dataset_parses_entries_and_normalizes_image(tmp_path: Path) -> None:
    path = _write_dataset(
        tmp_path,
        """
questions:
  - id: one
    question: "How do I add a signature?"
    source: confluence
    expected:
      doc: "1002"
      image: "image-2025-01-01"
  - id: two
    template: true
    question: "PLACEHOLDER"
    source: jira
    expected:
      doc: "PROJ-123"
      image: ["a", "b"]
""",
    )
    questions = eval_media.load_dataset(path)
    assert [q.id for q in questions] == ["one", "two"]
    assert questions[0].images == ["image-2025-01-01"]  # string -> list
    assert not questions[0].template
    assert questions[1].template
    assert questions[1].images == ["a", "b"]


def test_load_dataset_rejects_unknown_source(tmp_path: Path) -> None:
    path = _write_dataset(
        tmp_path,
        """
questions:
  - id: bad
    question: "x"
    source: sharepoint
    expected: {doc: "y"}
""",
    )
    with pytest.raises(eval_media.DatasetError, match="sharepoint"):
        eval_media.load_dataset(path)


def test_load_dataset_requires_doc_unless_template(tmp_path: Path) -> None:
    path = _write_dataset(
        tmp_path,
        """
questions:
  - id: empty
    question: "x"
    source: jira
""",
    )
    with pytest.raises(eval_media.DatasetError, match=r"expected\.doc"):
        eval_media.load_dataset(path)


def test_load_dataset_rejects_duplicate_ids(tmp_path: Path) -> None:
    path = _write_dataset(
        tmp_path,
        """
questions:
  - {id: dup, question: "x", source: jira, expected: {doc: "PROJ-1"}}
  - {id: dup, question: "y", source: jira, expected: {doc: "PROJ-2"}}
""",
    )
    with pytest.raises(eval_media.DatasetError, match="dup"):
        eval_media.load_dataset(path)


def test_load_dataset_missing_file(tmp_path: Path) -> None:
    with pytest.raises(eval_media.DatasetError, match="not found"):
        eval_media.load_dataset(tmp_path / "does-not-exist.yaml")


def test_shipped_example_dataset_is_valid() -> None:
    """The checked-in example must always parse; templates stay templates."""
    questions = eval_media.load_dataset(EXAMPLE_DATASET)
    real = [q for q in questions if not q.template]
    templates = [q for q in questions if q.template]

    assert len(real) >= 3
    assert templates, "the example should show what a template entry looks like"
    assert {q.source for q in real} == set(eval_media.SOURCES)
    assert all(q.doc for q in real)
    # The example may only use neutral identifiers (example.test), never real hosts.
    text = EXAMPLE_DATASET.read_text(encoding="utf-8")
    assert "example.test" in text


# ---------------------------------------------------------------------------
# Summary and JSON payload
# ---------------------------------------------------------------------------


def test_summarize_reports_percentages_per_source() -> None:
    def fetch(source: str, text: str) -> list[dict[str, Any]]:
        if source == "jira":
            raise eval_media.AgentDown("refused")
        return confluence_hits()

    questions = [
        _question(id="c-ok"),
        _question(id="c-miss", doc="99999999"),
        _question(id="j-down", source="jira", doc="PROJ-1"),
        _question(id="placeholder", template=True),
    ]
    results, _ = eval_media.run_evaluation(questions, fetch, top_k=5)
    summary = eval_media.summarize(results)
    assert summary["questions"] == 3
    assert summary["r1_ok"] == 1
    assert summary["skipped"] == 1
    assert summary["per_source"]["confluence"]["questions"] == 2
    assert summary["per_source"]["confluence"]["r1_pct"] == 50.0
    assert summary["per_source"]["jira"]["r1_ok"] == 0
    assert summary["per_source"]["filesystem"]["r1_pct"] is None


def test_json_payload_round_trips_and_carries_the_verdict(tmp_path: Path) -> None:
    def fetch(source: str, text: str) -> list[dict[str, Any]]:
        return confluence_hits()

    results, down = eval_media.run_evaluation([_question()], fetch, top_k=5)
    payload = eval_media.to_json_payload(
        results, down, dataset=tmp_path / "d.yaml", top_k=5, timeout=120.0
    )
    parsed = json.loads(json.dumps(payload, ensure_ascii=False))
    assert parsed["passed"] is True
    assert parsed["results"][0]["r1"]["rank"] == 2
    assert parsed["summary"]["r1_pct"] == 100.0
