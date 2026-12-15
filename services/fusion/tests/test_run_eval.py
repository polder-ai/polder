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


@pytest.mark.parametrize(
    "answer",
    [
        "De gangbare bewaartermijn voor productie-backups wordt niet genoemd in de beschikbare "
        "documenten.",
        "De vraag over het poortnummer van het metrics-endpoint kan niet worden beantwoord op "
        "basis van de beschikbare documenten.",
        "De prioriteit van issue PROJY-77 is niet beschikbaar in de verstrekte documenten.",
        "De afsluitdatum van iteratie 9 is niet vermeld in de beschikbare documenten.",
        "De beschikbare documenten bevatten geen informatie over het maximum boetebedrag.",
        "Het project hanteert Conventional Commits, maar de specifieke datum van de laatste "
        "wijziging wordt niet vermeld in de beschikbare documenten [pol-2].",
        "De maximale duur van een iteratie kan niet worden bepaald op basis van de beschikbare "
        "documenten.",
    ],
)
def test_declines_that_name_the_documents_are_recognized(runner: ModuleType, answer: str) -> None:
    """A live run declined in these words ("de beschikbare documenten"); #419."""
    item = _item("q-11", "abstain-edge", abstain=True, must_cite=[])
    result = _decline(runner, item, {"answer": answer, "citations": []}, "nl")
    assert result.abstain_match == "pattern", answer


@pytest.mark.parametrize(
    "answer",
    [
        "De bronnen behandelen code review-criteria en dagelijkse teamupdates, maar bevatten "
        "geen informatie over het poortnummer van het metrics-endpoint.",
        "De bronnen behandelen de foutafhandeling, maar geven geen specifieke retry-count aan "
        "[jira-1].",
        "De bronnen vermelden het project, maar ze specificeren geen aparte conventie voor "
        "refactor-commits [conf-2].",
        "De gangbare bewaartermijn voor productie-backups is niet beschreven in de beschikbare "
        "documenten.",
        "De prioriteit van issue PROJY-77 is niet gevonden in de beschikbare documenten.",
        "De beschikbare documenten vermelden niet welke maximale duur een iteratie kent.",
        "De gangbare bewaartermijn wordt in de beschikbare bronnen niet vermeld.",
        "De specifieke bedragen worden in de beschikbare documenten niet genoemd.",
        "De maximale duur is in de verstrekte documenten niet vermeld.",
        "De bronnen die zijn verstrekt bevatten geen informatie over het maximum boetebedrag.",
    ],
)
def test_declines_seen_in_the_rc1_runs_are_recognized(runner: ModuleType, answer: str) -> None:
    """#446: wordings of the Mac runs that named the sources or documents but were not counted."""
    item = _item("q-13", "abstain-edge", abstain=True, must_cite=[])
    result = _decline(runner, item, {"answer": answer, "citations": []}, "nl")
    assert result.abstain_match == "pattern", answer


def test_an_english_decline_that_says_the_snippets_only_define_a_term_counts(
    runner: ModuleType,
) -> None:
    answer = (
        'The fine cannot be determined. The snippets only define the term "competent authority" '
        "and state the transitional right."
    )
    item = _item("q-14", "abstain-edge", abstain=True, must_cite=[])
    result = _decline(runner, item, {"answer": answer, "citations": []}, "en")
    assert result.abstain_match == "pattern", answer


@pytest.mark.parametrize(
    "answer",
    [
        "De bronnen behandelen het project en de gateway heeft twee nodes [conf-1].",
        "De beschikbare documenten vermelden dat de termijn zes weken is [pol-1].",
        "Iteratie 14 loopt tot 3 mei, de bronnen dekken ook de prioriteit van PROJZ-12 [jira-2].",
    ],
)
def test_an_answerable_sentence_is_not_a_decline_of_the_rc1_wordings(
    runner: ModuleType, answer: str
) -> None:
    item = _item("q-15", "abstain-edge", abstain=True, must_cite=[])
    result = _decline(runner, item, {"answer": answer, "citations": []}, "nl")
    assert result.abstain_match is None, answer


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        (
            "nl",
            "Er is geen specifieke story points toegekend aan PROJW-5; dit item staat op To Do.",
        ),
        ("nl", "Op basis van de beschikbare documenten is de prioriteit hoog [jira-1]."),
        ("en", "Based on the provided documents, the limit is 25 days [wiki-1]."),
    ],
)
def test_an_answer_that_states_a_fact_is_not_a_document_decline(
    runner: ModuleType, language: str, answer: str
) -> None:
    item = _item("q-12", "abstain-edge", abstain=True, must_cite=[])
    result = _decline(runner, item, {"answer": answer, "citations": []}, language)
    assert result.abstain_match is None, answer


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        (
            "en",
            "Invoices are kept seven years [pol-1]. The provided documents do not specify who "
            "may approve deleting them early.",
        ),
        (
            "nl",
            "Medewerkers mogen drie dagen thuiswerken [pol-1]. Er wordt in de documenten geen "
            "vergoeding voor thuiswerken genoemd.",
        ),
        (
            "nl",
            "Je mag drie dagen thuiswerken [pol-1]. Er wordt in de bronnen geen vergoeding voor "
            "thuiswerken genoemd.",
        ),
        (
            "nl",
            "U mag drie dagen thuiswerken [pol-1]. Er wordt in de bijgeleverde bronnen geen "
            "informatie gegeven over een vergoeding voor thuiswerken.",
        ),
        (
            "nl",
            "U mag drie dagen thuiswerken [pol-1]. Er wordt geen vergoeding genoemd voor "
            "thuiswerken in de beschikbare documenten.",
        ),
        (
            "en",
            "Invoices are kept seven years [pol-1]. The provided snippets do not specify who "
            "may approve deleting them early.",
        ),
    ],
)
def test_a_partial_answer_that_names_the_documents_has_a_scope_sentence(
    runner: ModuleType, language: str, answer: str
) -> None:
    """#419: the scope group also knows sentences that say "the documents", not "the sources"."""
    result = _form(runner, answer, language, required_patterns=["scope"])
    assert result.answer_form_ok is True


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        (
            "en",
            "The highest number is 31 failed logins, on Tuesday [jira-2], among the sources shown.",
        ),
        ("nl", "In totaal 51 bezoekers volgens de getoonde bronnen [files-1]."),
    ],
)
def test_a_count_note_is_not_a_scope_sentence(
    runner: ModuleType, language: str, answer: str
) -> None:
    result = _form(runner, answer, language, forbidden_patterns=["scope"])
    assert result.answer_form_ok is True


def test_summary_prints_n_a_without_unanswerable_items(
    runner: ModuleType, capsys: pytest.CaptureFixture[str]
) -> None:
    item = _item("q-13", "multi-source", abstain=False, must_cite=["wiki-1"])
    response = {"answer": "A [wiki-1].", "citations": [{"snippetId": "wiki-1", "positions": [2]}]}
    result = _decline(runner, item, response, "nl")
    summary = runner._summarize([result], 0.8, 0.8, 0.7, 0.1)
    runner._print_human_summary(summary, [result])
    out = capsys.readouterr().out
    assert "Abstain rate            : n/a" in out
    assert "abstain=n/a" in out
    assert "100.0%" in out.split("Citation correctness")[1].splitlines()[0]
    assert summary.abstain_rate == 1.0  # the JSON field keeps its meaning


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


# --- answer form (#418, #419, #420) -------------------------------------------------------


def _form(runner: ModuleType, answer: str, language: str, **expected: list[str]) -> Any:
    """Score ``answer`` on an answerable item with the given answer-form ``expected`` keys."""
    item = _item("q-20", "answer-scope", abstain=False, must_cite=["wiki-1"])
    item["expected"].update(expected)
    response = {"answer": answer, "citations": [{"snippetId": "wiki-1", "positions": [2]}]}
    return runner._evaluate_item(
        item,
        response,
        1.0,
        abstain_phrase(language),
        runner.load_decline_patterns(language),
        runner.load_answer_patterns(language),
        language,
    )


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        ("en", "The restore test runs every Tuesday [wiki-1]. The sources only cover the day."),
        ("en", "The restore test runs every Tuesday [wiki-1]. The sources do not mention a time."),
        ("nl", "Minimaal veertien tekens [wiki-1]. De bronnen behandelen wel de lengte, niet X."),
        ("nl", "Minimaal veertien tekens [wiki-1]. De bronnen vermelden geen andere eisen."),
    ],
)
def test_a_complete_answer_with_a_scope_sentence_fails(
    runner: ModuleType, language: str, answer: str
) -> None:
    """#419: the scope group holds its own patterns and every decline pattern."""
    result = _form(runner, answer, language, forbidden_patterns=["scope"])
    assert result.answer_form_ok is False
    assert result.answer_form_failures[0].startswith("scope: ")
    assert result.citation_ok


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        ("en", "The restore test runs every Tuesday at 07:00 [wiki-1]."),
        ("nl", "Een wachtwoord is minimaal veertien tekens lang [wiki-1]."),
    ],
)
def test_a_complete_answer_without_a_scope_sentence_passes(
    runner: ModuleType, language: str, answer: str
) -> None:
    result = _form(runner, answer, language, forbidden_patterns=["scope"])
    assert result.answer_form_ok is True
    assert result.answer_form_failures == []


def test_a_partial_answer_must_name_what_is_missing(runner: ModuleType) -> None:
    """#419: a partial answer keeps its sentence about the part that stays unanswered."""
    silent = _form(
        runner, "Invoices are kept seven years [wiki-1].", "en", required_patterns=["scope"]
    )
    named = _form(
        runner,
        "Invoices are kept seven years [wiki-1]. The sources do not say who approves deletion.",
        "en",
        required_patterns=["scope"],
    )
    assert silent.answer_form_failures == ["missing scope"]
    assert named.answer_form_ok is True


@pytest.mark.parametrize(
    ("language", "answer"),
    [
        ("en", "The notice period is three months [wiki-1], not six as in the earlier answer."),
        ("en", "It was named in the earlier version of the answer but is not in the snippets."),
        (
            "nl",
            "De teamleider beslist binnen vijf werkdagen [wiki-1], anders dan het vorige antwoord.",
        ),
    ],
)
def test_a_reference_to_an_earlier_answer_fails(
    runner: ModuleType, language: str, answer: str
) -> None:
    """#420: the previous answer only helps to understand the question."""
    result = _form(runner, answer, language, forbidden_patterns=["earlier_answer"])
    assert result.answer_form_ok is False


@pytest.mark.parametrize(
    ("language", "answer", "ok"),
    [
        ("en", "Five incident reports mention the gateway [wiki-1].", False),
        ("en", "Based on the sources shown, five reports mention it [wiki-1].", True),
        ("en", "Five reports [wiki-1]; Calculate in a project covers all documents.", True),
        ("nl", "Voorbeeldleverancier Noord komt het vaakst voor [wiki-1].", False),
        ("nl", "In de getoonde bronnen komt Noord het vaakst voor [wiki-1].", True),
    ],
)
def test_a_count_must_say_it_rests_on_the_sources_shown(
    runner: ModuleType, language: str, answer: str, ok: bool
) -> None:
    """#418: a count over a full set of sources must not be stated as complete."""
    result = _form(runner, answer, language, required_patterns=["limit"])
    assert result.answer_form_ok is ok


def test_items_without_an_answer_form_check_are_not_counted(runner: ModuleType) -> None:
    plain = _form(runner, "A [wiki-1].", "en")
    failed = _form(runner, "A [wiki-1].", "en", required_patterns=["limit"])
    assert plain.answer_form_ok is None
    summary = runner._summarize([plain, failed], 0.8, 0.8, 0.7, 0.1)
    assert summary.answer_form_rate == 0.0
    assert summary.by_category["answer-scope"].answer_form_rate == 0.0
    assert not summary.passed
    assert runner._summarize([plain], 0.8, 0.8, 0.7, 0.1).answer_form_rate is None
    assert runner._summarize([plain, failed], 0.8, 0.8, 0.7, 0.1, min_answer_form=0.0).passed


def test_an_unknown_pattern_group_is_an_error(runner: ModuleType) -> None:
    with pytest.raises(ValueError, match="unknown answer-pattern group"):
        _form(runner, "A [wiki-1].", "en", forbidden_patterns=["scopes"])


def test_the_payload_carries_the_thread_summary_and_the_item_language(
    runner: ModuleType,
) -> None:
    item = _item("q-21", "follow-up", abstain=False, must_cite=["wiki-1"])
    assert runner._build_request_payload(item)["threadSummary"] is None
    assert "language" not in runner._build_request_payload(item)
    item["thread_summary"] = "Previous question: Q?\nPrevious answer: A."
    item["language"] = "nl"
    payload = runner._build_request_payload(item)
    assert payload["threadSummary"] == "Previous question: Q?\nPrevious answer: A."
    assert payload["language"] == "nl"


def test_run_scores_each_item_in_its_own_language(
    runner: ModuleType, httpx_mock: HTTPXMock, tmp_path: Path
) -> None:
    """An English item in the Dutch set declines with the English phrase and is sent as en."""
    english = _item("q-1", "abstain-edge", abstain=True, must_cite=[])
    english["language"] = "en"
    english["thread_summary"] = "Previous question: Q?\nPrevious answer: A."
    dataset = tmp_path / "dataset.yaml"
    dataset.write_text(json.dumps({"language": "nl", "items": [english]}), encoding="utf-8")
    httpx_mock.add_response(url=f"{_BASE}/healthz", json={"status": "ok"})
    httpx_mock.add_response(
        url=f"{_BASE}/synthesize", json={"answer": abstain_phrase("en"), "citations": []}
    )
    output = tmp_path / "last-run.json"

    assert runner.run(dataset, f"{_BASE}/synthesize", output, 5.0, 0.8, 0.8) == 0

    sent = json.loads(httpx_mock.get_requests(url=f"{_BASE}/synthesize")[0].content)
    assert sent["language"] == "en"
    assert sent["threadSummary"].startswith("Previous question: ")
    report = json.loads(output.read_text(encoding="utf-8"))
    assert report["items"][0]["language"] == "en"
    assert report["items"][0]["abstain_match"] == "phrase"


def test_the_shipped_answer_patterns_load_for_both_languages(runner: ModuleType) -> None:
    for language in ("en", "nl"):
        groups = runner.load_answer_patterns(language)
        assert set(groups) == {"scope", "earlier_answer", "limit"}
        assert all(groups.values())
    assert set(runner.load_answer_patterns("xx")["limit"]) <= set(
        runner.load_answer_patterns("en")["limit"]
    )


# --- comparison with a baseline (#448) ----------------------------------------------------


def _entry(item_id: str, category: str, passed: bool) -> dict[str, Any]:
    """An ``items`` entry of ``last-run.json`` for an answerable item that passes or not."""
    return {
        "id": item_id,
        "category": category,
        "abstain_expected": False,
        "abstain_observed": False,
        "citation_ok": passed,
        "forbidden_hits": [],
        "http_error": None,
    }


def _report(
    passed: dict[str, bool], seed: int | None = 42, temperature: float | None = 0.1
) -> dict[str, Any]:
    """A report whose items are ``category/n`` ids; ``passed`` maps an id to its outcome."""
    return {
        "seed": seed,
        "temperature": temperature,
        "items": [_entry(item_id, item_id.split("/")[0], ok) for item_id, ok in passed.items()],
    }


_BASE_ITEMS = {"deep/1": True, "deep/2": True, "deep/3": True, "jira/1": True, "jira/2": False}


def test_item_passed_follows_the_failure_reasons_of_the_summary(runner: ModuleType) -> None:
    assert runner.item_passed(_entry("a/1", "a", True))
    assert not runner.item_passed(_entry("a/1", "a", False))
    assert not runner.item_passed({**_entry("a/1", "a", True), "forbidden_hits": ["[x-9]"]})
    assert not runner.item_passed({**_entry("a/1", "a", True), "http_error": "boom"})
    assert not runner.item_passed({**_entry("a/1", "a", True), "answer_form_ok": False})
    assert runner.item_passed({**_entry("a/1", "a", True), "answer_form_ok": None})
    expected_decline = {"abstain_expected": True, "abstain_observed": True, "citation_ok": False}
    assert runner.item_passed({**_entry("a/1", "a", False), **expected_decline})
    # A decline that was expected but not observed fails, even when the citation is fine.
    not_declined = {**_entry("a/1", "a", True), "abstain_expected": True, "abstain_observed": False}
    assert not runner.item_passed(not_declined)


def test_a_category_that_loses_two_items_regresses(runner: ModuleType) -> None:
    now = {**_BASE_ITEMS, "deep/1": False, "deep/2": False, "jira/2": True}
    comparison = runner.compare_runs(_report(_BASE_ITEMS), _report(now))
    assert comparison.failed
    assert comparison.regressed == ["deep"]
    assert comparison.broken == ["deep/1", "deep/2"]
    assert comparison.fixed == ["jira/2"]
    rows = {
        row.category: (row.baseline_passed, row.passed, row.delta) for row in comparison.categories
    }
    assert rows == {"deep": (3, 1, -2), "jira": (1, 2, 1)}
    assert comparison.warnings == []

    text = runner.format_comparison(comparison, {i: i.split("/")[0] for i in now})
    assert "deep" in text.splitlines()[2]
    assert "3/3" in text.splitlines()[2]
    assert "1/3" in text.splitlines()[2]
    assert "-2" in text.splitlines()[2]
    assert "<- regression" in text.splitlines()[2]
    assert "jira" in text.splitlines()[3]
    assert "+1" in text.splitlines()[3]
    assert "Fixed (broken in the baseline, passing now): 1\n  - jira/2 [jira]" in text
    assert "Broken (passing in the baseline, failing now): 2\n  - deep/1 [deep]" in text
    assert "REGRESSION: deep" in text


def test_a_category_that_loses_one_item_does_not_regress(runner: ModuleType) -> None:
    now = {**_BASE_ITEMS, "deep/1": False}
    comparison = runner.compare_runs(_report(_BASE_ITEMS), _report(now))
    assert not comparison.failed
    assert comparison.broken == ["deep/1"]
    assert runner.compare_runs(_report(_BASE_ITEMS), _report(now), max_category_drop=0).failed
    assert "No category lost more than 1 item(s)" in runner.format_comparison(comparison, {})


def test_a_baseline_of_another_dataset_is_an_error(runner: ModuleType) -> None:
    other = {**_BASE_ITEMS, "extra/1": True}
    with pytest.raises(runner.BaselineError, match="another dataset"):
        runner.compare_runs(_report(other), _report(_BASE_ITEMS))
    moved = {("wiki/1" if k == "deep/1" else k): v for k, v in _BASE_ITEMS.items()}
    with pytest.raises(runner.BaselineError, match="only in the baseline"):
        runner.compare_runs(_report(moved), _report(_BASE_ITEMS))
    with pytest.raises(runner.BaselineError, match="no items"):
        runner.compare_runs({"items": []}, _report(_BASE_ITEMS))


def test_a_missing_seed_is_a_warning(runner: ModuleType) -> None:
    comparison = runner.compare_runs(_report(_BASE_ITEMS, seed=None), _report(_BASE_ITEMS, seed=42))
    assert [w.split(" run ")[0] for w in comparison.warnings] == ["The baseline"]
    assert "no seed recorded" in comparison.warnings[0]
    both = runner.compare_runs(_report(_BASE_ITEMS, seed=None), _report(_BASE_ITEMS, seed=None))
    assert len(both.warnings) == 2
    different = runner.compare_runs(_report(_BASE_ITEMS, seed=1), _report(_BASE_ITEMS, seed=2))
    assert "different seeds (1 and 2)" in different.warnings[0]
    assert not different.failed


def test_different_temperatures_are_a_warning(runner: ModuleType) -> None:
    comparison = runner.compare_runs(
        _report(_BASE_ITEMS, temperature=0.1), _report(_BASE_ITEMS, temperature=0.7)
    )
    assert comparison.warnings == [
        "The runs used different temperatures (0.1 and 0.7): differences may be sampling noise."
    ]
    assert not comparison.failed
    same = runner.compare_runs(_report(_BASE_ITEMS), _report(_BASE_ITEMS))
    assert same.warnings == []
    # A report without a temperature (made before #448) is not compared.
    old = runner.compare_runs(_report(_BASE_ITEMS, temperature=None), _report(_BASE_ITEMS))
    assert old.warnings == []


def test_a_duplicate_item_id_is_an_error(runner: ModuleType) -> None:
    twice = _report(_BASE_ITEMS)
    twice["items"].append(_entry("deep/1", "deep", False))
    with pytest.raises(runner.BaselineError, match=r"baseline report lists the item deep/1 twice"):
        runner.compare_runs(twice, _report(_BASE_ITEMS))
    with pytest.raises(runner.BaselineError, match=r"current report lists the item deep/1 twice"):
        runner.compare_runs(_report(_BASE_ITEMS), twice)


def _baseline_dataset(tmp_path: Path) -> Path:
    items = [_item(f"q-{n}", "wiki", abstain=False, must_cite=["wiki-1"]) for n in (1, 2, 3)]
    dataset = tmp_path / "dataset.yaml"
    dataset.write_text(json.dumps({"language": "en", "items": items}), encoding="utf-8")
    return dataset


_HEALTH = {"status": "ok", "seed": 42, "temperature": 0.1}


def _answers(
    httpx_mock: HTTPXMock, cited: list[bool], health: dict[str, Any] | None = None
) -> None:
    httpx_mock.add_response(url=f"{_BASE}/healthz", json=_HEALTH if health is None else health)
    for ok in cited:
        citations = [{"snippetId": "wiki-1", "positions": [2]}] if ok else []
        httpx_mock.add_response(
            url=f"{_BASE}/synthesize", json={"answer": "A [wiki-1].", "citations": citations}
        )


def _run_against(
    runner: ModuleType, tmp_path: Path, baseline: Path, min_citation: float = 0.0, **kwargs: Any
) -> int:
    code: int = runner.run(
        _baseline_dataset(tmp_path),
        f"{_BASE}/synthesize",
        tmp_path / "now.json",
        5.0,
        0.0,
        min_citation,
        baseline=baseline,
        **kwargs,
    )
    return code


def _write_baseline(tmp_path: Path, passed: list[bool], seed: int | None = 42) -> Path:
    report = _report({f"q-{n}": ok for n, ok in enumerate(passed, 1)}, seed=seed)
    for entry in report["items"]:
        entry["category"] = "wiki"
    path = tmp_path / "baseline.json"
    path.write_text(json.dumps(report), encoding="utf-8")
    return path


def test_run_exits_1_when_a_category_loses_two_items(
    runner: ModuleType,
    httpx_mock: HTTPXMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("POLDER_FUSION_SEED", "42")
    baseline = _write_baseline(tmp_path, [True, True, True])
    _answers(httpx_mock, [True, False, False])

    assert _run_against(runner, tmp_path, baseline) == 1

    captured = capsys.readouterr()
    assert "wiki" in captured.out
    assert "3/3" in captured.out
    assert "1/3" in captured.out
    assert "Broken (passing in the baseline, failing now): 2" in captured.out
    assert "  - q-2 [wiki]" in captured.out
    assert "REGRESSION: wiki" in captured.out
    assert "WARNING" not in captured.err
    report = json.loads((tmp_path / "now.json").read_text(encoding="utf-8"))
    assert report["seed"] == 42


def test_run_exits_1_on_a_global_threshold_when_no_category_regresses(
    runner: ModuleType,
    httpx_mock: HTTPXMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The comparison adds to the global thresholds; it does not replace them."""
    monkeypatch.setenv("POLDER_FUSION_SEED", "42")
    baseline = _write_baseline(tmp_path, [True, False, False])
    _answers(httpx_mock, [True, False, False])

    assert _run_against(runner, tmp_path, baseline, min_citation=0.8) == 1

    out = capsys.readouterr().out
    assert "No category lost more than 1 item(s)" in out
    assert "REGRESSION" not in out


def test_the_report_records_the_seed_and_temperature_of_the_service(
    runner: ModuleType,
    httpx_mock: HTTPXMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """The runner's own environment says 7 and 0.9; the report keeps what the service said."""
    monkeypatch.setenv("POLDER_FUSION_SEED", "7")
    monkeypatch.setenv("POLDER_FUSION_TEMPERATURE", "0.9")
    baseline = _write_baseline(tmp_path, [True, True, True])
    _answers(httpx_mock, [True, True, True])

    assert _run_against(runner, tmp_path, baseline) == 0

    report = json.loads((tmp_path / "now.json").read_text(encoding="utf-8"))
    assert (report["seed"], report["temperature"], report["seed_source"]) == (42, 0.1, "service")
    err = capsys.readouterr().err
    assert "fusion.seed=7 but the service uses seed=42" in err
    assert "fusion.temperature=0.9 but the service uses temperature=0.1" in err


def test_a_service_without_sampling_fields_is_recorded_as_unknown(
    runner: ModuleType,
    httpx_mock: HTTPXMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("POLDER_FUSION_SEED", "42")
    baseline = _write_baseline(tmp_path, [True, True, True])
    _answers(httpx_mock, [True, True, True], health={"status": "ok"})

    assert _run_against(runner, tmp_path, baseline) == 0

    report = json.loads((tmp_path / "now.json").read_text(encoding="utf-8"))
    assert (report["seed"], report["temperature"], report["seed_source"]) == (
        None,
        None,
        "unknown",
    )
    err = capsys.readouterr().err
    assert "The current run has no seed recorded" in err
    assert "but the service uses" not in err


def test_a_service_without_a_seed_is_recorded_as_such(
    runner: ModuleType,
    httpx_mock: HTTPXMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("POLDER_FUSION_SEED", raising=False)
    baseline = _write_baseline(tmp_path, [True, True, True], seed=None)
    _answers(httpx_mock, [True, True, True], health={**_HEALTH, "seed": None})

    assert _run_against(runner, tmp_path, baseline) == 0

    report = json.loads((tmp_path / "now.json").read_text(encoding="utf-8"))
    assert (report["seed"], report["seed_source"]) == (None, "service")


def test_run_exits_0_when_a_category_loses_one_item(
    runner: ModuleType,
    httpx_mock: HTTPXMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("POLDER_FUSION_SEED", "42")
    baseline = _write_baseline(tmp_path, [True, True, True])
    _answers(httpx_mock, [True, True, False])

    assert _run_against(runner, tmp_path, baseline) == 0
    assert "No category lost more than 1 item(s)" in capsys.readouterr().out


def test_run_honors_max_category_drop(
    runner: ModuleType,
    httpx_mock: HTTPXMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("POLDER_FUSION_SEED", "42")
    baseline = _write_baseline(tmp_path, [True, True, True])
    _answers(httpx_mock, [True, False, False])

    assert _run_against(runner, tmp_path, baseline, max_category_drop=2) == 0


def test_run_warns_when_a_run_has_no_seed(
    runner: ModuleType,
    httpx_mock: HTTPXMock,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.delenv("POLDER_FUSION_SEED", raising=False)
    baseline = _write_baseline(tmp_path, [True, True, True], seed=None)
    _answers(httpx_mock, [True, True, True], health={**_HEALTH, "seed": None})

    assert _run_against(runner, tmp_path, baseline) == 0
    assert capsys.readouterr().err.count("no seed recorded") == 2


def test_run_fails_before_the_run_for_a_baseline_of_another_dataset(
    runner: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """No HTTP mock is registered: the check must come before any request."""
    other = tmp_path / "other.json"
    other.write_text(json.dumps(_report({"deep/1": True})), encoding="utf-8")

    assert _run_against(runner, tmp_path, other) == 1
    assert "another dataset or filter" in capsys.readouterr().err


@pytest.mark.parametrize("content", [None, "{not json", "[]"])
def test_run_fails_for_a_missing_or_unreadable_baseline(
    runner: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str], content: str | None
) -> None:
    baseline = tmp_path / "baseline.json"
    if content is not None:
        baseline.write_text(content, encoding="utf-8")

    assert _run_against(runner, tmp_path, baseline) == 1
    assert "baseline" in capsys.readouterr().err


def test_the_baseline_flags_parse(runner: ModuleType, tmp_path: Path) -> None:
    args = runner._parse_args([])
    assert args.baseline is None
    assert args.max_category_drop == 1
    args = runner._parse_args(["--baseline", str(tmp_path / "b.json"), "--max-category-drop", "0"])
    assert args.baseline == tmp_path / "b.json"
    assert args.max_category_drop == 0
    with pytest.raises(SystemExit):
        runner._parse_args(["--max-category-drop", "-1"])
