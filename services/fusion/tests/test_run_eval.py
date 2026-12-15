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
        "De bronnen dekken iteratie 14 en iteratie 15, niet iteratie 9.",
        "De bronnen dekken de prioriteit van PROJZ-12, maar niet de prioriteit van PROJY-77.",
        "De gangbare bewaartermijn voor productie-backups is niet beschreven in de beschikbare "
        "documenten.",
        "De prioriteit van issue PROJY-77 is niet gevonden in de beschikbare documenten.",
        "De beschikbare documenten vermelden niet welke maximale duur een iteratie kent.",
        "De gangbare bewaartermijn wordt in de beschikbare bronnen niet vermeld.",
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
