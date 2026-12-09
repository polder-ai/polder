"""Tests for ``eval/run_eval.py`` against a mocked fusion service (no model, no network)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest
from pytest_httpx import HTTPXMock

from polder_fusion.prompt import abstain_phrase

_RUNNER_PATH = Path(__file__).resolve().parent.parent / "eval" / "run_eval.py"
_BASE = "http://127.0.0.1:8001"


@pytest.fixture(scope="module")
def runner() -> ModuleType:
    """Load the runner script as a module (it is a script, not part of the package)."""
    spec = importlib.util.spec_from_file_location("fusion_run_eval", _RUNNER_PATH)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    # Dataclasses resolve their module through sys.modules while the class is created.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _item(item_id: str, category: str, *, abstain: bool, must_cite: list[str]) -> dict[str, Any]:
    return {
        "id": item_id,
        "question": "Q?",
        "category": category,
        "answerable": not abstain,
        "snippets": [
            {
                "id": "wiki-1",
                "source": "wiki",
                "title": "t",
                "url": "https://example.invalid/1",
                "score": 0.9,
                "text": "a",
            },
            {
                "id": "issues-1",
                "source": "issues",
                "title": "t",
                "url": "https://example.invalid/2",
                "score": 0.8,
                "text": "b",
            },
        ],
        "expected": {"abstain": abstain, "must_cite": must_cite, "forbidden_substrings": ["[x-9]"]},
    }


def test_multi_source_coherence_uses_the_snippet_sources(runner: ModuleType) -> None:
    item = _item("q-1", "multi-source", abstain=False, must_cite=["wiki-1", "issues-1"])
    one = {"answer": "A [wiki-1].", "citations": [{"snippetId": "wiki-1", "positions": [2]}]}
    both = {
        "answer": "A [wiki-1] [issues-1].",
        "citations": [
            {"snippetId": "wiki-1", "positions": [2]},
            {"snippetId": "issues-1", "positions": [11]},
        ],
    }
    partial = runner._evaluate_item(item, one, 1.0, "No information found in the sources.")
    assert partial.multi_source_required_sources == ["issues", "wiki"]
    assert partial.multi_source_ok is False
    assert runner._evaluate_item(item, both, 1.0, "x").multi_source_ok is True


def test_abstention_is_detected_by_the_given_phrase(runner: ModuleType) -> None:
    """The dataset language picks the phrase: an English phrase never matches a Dutch answer."""
    item = _item("q-2", "abstain-edge", abstain=True, must_cite=[])
    response = {"answer": abstain_phrase("nl"), "citations": []}
    nl_result = runner._evaluate_item(item, response, 1.0, abstain_phrase("nl"))
    en_result = runner._evaluate_item(item, response, 1.0, abstain_phrase("en"))
    assert nl_result.abstain_observed
    assert nl_result.citation_ok
    assert not en_result.abstain_observed


def _decline(runner: ModuleType, item: dict[str, Any], response: dict[str, Any], lang: str) -> Any:
    return runner._evaluate_item(
        item, response, 1.0, abstain_phrase(lang), runner.load_decline_patterns(lang)
    )


def test_dutch_decline_without_the_phrase_counts_as_abstention(runner: ModuleType) -> None:
    """The #280 case: models decline in substance, not with the catalog phrase."""
    item = _item("q-3", "abstain-edge", abstain=True, must_cite=[])
    answer = "De bronnen bevatten geen informatie over de vergoeding voor thuiswerken."
    result = _decline(runner, item, {"answer": answer, "citations": []}, "nl")
    assert result.abstain_observed
    assert result.abstain_match == "pattern"
    assert result.citation_ok


def test_english_decline_without_the_phrase_counts_as_abstention(runner: ModuleType) -> None:
    item = _item("q-4", "abstain-edge", abstain=True, must_cite=[])
    answer = "The sources do not contain any information about the remote work allowance."
    result = _decline(runner, item, {"answer": answer, "citations": []}, "en")
    assert result.abstain_observed
    assert result.abstain_match == "pattern"


def test_exact_phrase_is_reported_as_phrase_even_when_folded(runner: ModuleType) -> None:
    item = _item("q-5", "abstain-edge", abstain=True, must_cite=[])
    answer = "**Geen informatie gevonden in de bronnen.**"
    result = _decline(runner, item, {"answer": answer, "citations": []}, "nl")
    assert result.abstain_match == "phrase"


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        ("nl", "Medewerkers hebben recht op 25 verlofdagen per jaar [wiki-1]."),
        ("en", "Employees are entitled to 25 days of leave per year [wiki-1]."),
    ],
)
def test_cited_real_answer_is_not_a_decline(runner: ModuleType, language: str, answer: str) -> None:
    """A real answer that states facts with a citation must not count, even on an item that
    expects an abstention (the model answered anyway)."""
    item = _item("q-6", "abstain-edge", abstain=True, must_cite=[])
    response = {"answer": answer, "citations": [{"snippetId": "wiki-1", "positions": [2]}]}
    result = _decline(runner, item, response, language)
    assert not result.abstain_observed
    assert result.abstain_match is None
    assert not result.citation_ok


def test_uncited_real_answer_is_not_a_decline(runner: ModuleType) -> None:
    """A missing citation alone does not make an answer a decline."""
    item = _item("q-7", "abstain-edge", abstain=True, must_cite=[])
    result = _decline(runner, item, {"answer": "Het is 25 dagen.", "citations": []}, "nl")
    assert not result.abstain_observed


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        ("nl", "Het reglement bevat geen maximum; de vergoeding is 2 euro per dag [wiki-1]."),
        ("nl", "Artikel 5.3 biedt geen uitzondering, dus de termijn is 6 weken [policy-2]."),
        ("en", "The policy does not provide a cap; the allowance is 2 euro a day [wiki-1]."),
        ("en", "No information is shared with third parties; the data stays on site [wiki-1]."),
    ],
)
def test_fact_stating_answer_with_a_decline_verb_is_not_a_decline(
    runner: ModuleType, language: str, answer: str
) -> None:
    """A verb alone ("bevat geen", "does not provide") does not make a decline: only a verb
    tied to the sources does, or a hallucination on an unanswerable item would pass."""
    item = _item("q-9", "abstain-edge", abstain=True, must_cite=[])
    response = {"answer": answer, "citations": [{"snippetId": "wiki-1", "positions": [2]}]}
    result = _decline(runner, item, response, language)
    assert not result.abstain_observed
    assert result.abstain_match is None


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        ("nl", "Op basis van deze fragmenten kan ik de vraag niet beantwoorden."),
        ("nl", "Helaas kan ik deze vraag niet beantwoorden met de beschikbare informatie."),
        ("nl", "Hierover kan ik geen antwoord geven."),
        ("nl", "In de bronnen staat niets over thuiswerkvergoeding."),
        ("nl", "Het document bevat geen regels over thuiswerken."),
        ("nl", "Dit wordt in de bronnen niet beschreven."),
        ("nl", "De bronnen geven geen informatie over de afsluitdatum van iteratie 9."),
        ("nl", "De beschikbare bronnen geven geen specifieke informatie over de conventie."),
        ("nl", "De bewaartermijn is niet vermeld in de beschikbare bronnen."),
        ("en", "The sources don't contain an answer to this question."),
        ("en", "The context doesn\u2019t mention a remote work allowance."),
        ("en", "There is no information in the sources about this."),
    ],
)
def test_common_decline_wordings_are_recognized(
    runner: ModuleType, language: str, answer: str
) -> None:
    item = _item("q-10", "abstain-edge", abstain=True, must_cite=[])
    result = _decline(runner, item, {"answer": answer, "citations": []}, language)
    assert result.abstain_match == "pattern", answer


def test_curly_apostrophe_is_normalized_in_patterns_and_answers(
    runner: ModuleType, tmp_path: Path
) -> None:
    path = tmp_path / "patterns.yaml"
    path.write_text("languages:\n  en:\n    - sources don\u2019t contain\n", encoding="utf-8")
    patterns = runner.load_decline_patterns("en", path)
    assert patterns == ["sources don't contain"]
    assert runner.detect_decline("The sources don\u2019t contain it.", "x", patterns) == "pattern"
    assert runner.detect_decline("The sources don't contain it.", "x", patterns) == "pattern"


def test_unknown_language_falls_back_to_english_patterns(runner: ModuleType) -> None:
    patterns = runner.load_decline_patterns("xx")
    assert patterns == runner.load_decline_patterns("en")
    answer = "There is no information in the sources on this."
    assert runner.detect_decline(answer, "x", patterns) == "pattern"


def test_summary_reports_how_often_the_exact_phrase_is_used(runner: ModuleType) -> None:
    item = _item("q-8", "abstain-edge", abstain=True, must_cite=[])
    phrase = _decline(runner, item, {"answer": abstain_phrase("nl"), "citations": []}, "nl")
    pattern = _decline(
        runner, item, {"answer": "Deze bronnen bevatten geen informatie.", "citations": []}, "nl"
    )
    summary = runner._summarize([phrase, pattern], 0.8, 0.8, 0.7, 0.1)
    assert summary.abstain_rate == 1.0
    assert summary.abstain_phrase_rate == 0.5


def test_run_passes_and_writes_a_report(
    runner: ModuleType, httpx_mock: HTTPXMock, tmp_path: Path
) -> None:
    dataset = tmp_path / "dataset.yaml"
    dataset.write_text(
        json.dumps(
            {
                "language": "en",
                "items": [
                    _item("q-1", "wiki", abstain=False, must_cite=["wiki-1"]),
                    _item("q-2", "abstain-edge", abstain=True, must_cite=[]),
                ],
            }
        ),
        encoding="utf-8",
    )
    httpx_mock.add_response(url=f"{_BASE}/healthz", json={"status": "ok"})
    httpx_mock.add_response(
        url=f"{_BASE}/synthesize",
        json={"answer": "A [wiki-1].", "citations": [{"snippetId": "wiki-1", "positions": [2]}]},
    )
    httpx_mock.add_response(
        url=f"{_BASE}/synthesize",
        json={"answer": "No information found in the sources.", "citations": []},
    )
    output = tmp_path / "last-run.json"

    code = runner.run(dataset, f"{_BASE}/synthesize", output, 5.0, 0.8, 0.8)

    assert code == 0
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["language"] == "en"
    assert report["summary"]["abstain_rate"] == 1.0
    assert report["summary"]["citation_correctness"] == 1.0


def test_run_fails_fast_when_the_service_is_down(
    runner: ModuleType, httpx_mock: HTTPXMock, tmp_path: Path
) -> None:
    dataset = tmp_path / "dataset.yaml"
    dataset.write_text(json.dumps({"items": [_item("q-1", "wiki", abstain=False, must_cite=[])]}))
    httpx_mock.add_response(url=f"{_BASE}/healthz", status_code=503)
    assert runner.run(dataset, f"{_BASE}/synthesize", tmp_path / "out.json", 5.0, 0.8, 0.8) == 1


def test_default_endpoint_follows_the_settings(
    runner: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("POLDER_FUSION_PORT", "9301")
    assert runner._default_endpoint() == "http://127.0.0.1:9301/synthesize"
