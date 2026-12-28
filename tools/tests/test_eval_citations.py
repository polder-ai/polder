"""Tests for tools/eval_citations.py against a fake gateway (stdlib http.server on 127.0.0.1).

The fake gateway answers with synthetic, hand-written /api/ask responses; no live service, no
model, no network beyond loopback.
"""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

import eval_citations as ec
from polder_fusion.prompt import abstain_phrase

REPO = Path(__file__).resolve().parents[2]
SECRET_ANSWER = "The vault code is 7319 [fs-1-0]"


# --- Fake gateway ----------------------------------------------------------------------------


class FakeGateway:
    """Records requests and answers /api/ask through ``respond(body, n) -> (status, json)``."""

    def __init__(self, respond: Callable[[dict[str, Any], int], tuple[int, Any]]):
        self.respond = respond
        self.requests: list[dict[str, Any]] = []
        self.lock = threading.Lock()


def _handler(gateway: FakeGateway) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # keep test output quiet
            return

        def _send(self, status: int, body: Any) -> None:
            raw = json.dumps(body).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._send(200, {"status": "ok", "service": "polder-api"})
            else:
                self._send(404, {"statusCode": 404})

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(length) or b"{}")
            with gateway.lock:
                gateway.requests.append(
                    {
                        "path": self.path,
                        "body": body,
                        "headers": {k.lower(): v for k, v in self.headers.items()},
                    }
                )
                n = sum(1 for r in gateway.requests if r["body"] == body)
            status, payload = gateway.respond(body, n)
            self._send(status, payload)

    return Handler


@pytest.fixture
def serve() -> Iterator[
    Callable[[Callable[[dict[str, Any], int], tuple[int, Any]]], tuple[str, FakeGateway]]
]:
    servers: list[ThreadingHTTPServer] = []

    def start(respond):
        gateway = FakeGateway(respond)
        server = ThreadingHTTPServer(("127.0.0.1", 0), _handler(gateway))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        return f"http://127.0.0.1:{server.server_address[1]}", gateway

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def _snippet(sid: str, relpath: str) -> dict[str, Any]:
    return {
        "id": sid,
        "source": "filesystem",
        "title": relpath,
        "url": f"file:///srv/corpus/{relpath.replace(' ', '%20')}",
        "score": 0.5,
        "text": "synthetic snippet",
        "metadata": {"relpath": relpath, "path": f"/srv/corpus/{relpath}"},
    }


def _answer(
    answer: str, snippets: list[dict[str, Any]], cited: list[str], **extra: Any
) -> dict[str, Any]:
    return {
        "answer": answer,
        "citations": [{"snippetId": c, "positions": [0]} for c in cited],
        "snippets": snippets,
        "meta": {"requestId": "r", "durationMs": 1, "agentLatencies": {}, "fusionLatencyMs": 1},
        **extra,
    }


def _demo_gateway(body: dict[str, Any], n: int) -> tuple[int, Any]:
    """Scripted answers for the five demo questions, with 201 Created like the NestJS gateway."""
    question = body["question"]
    if "SEV1" in question:  # cited from the expected document
        return 201, _answer(SECRET_ANSWER, [_snippet("fs-1-0", "oncall-runbook.md")], ["fs-1-0"])
    if "maaltijden" in question:  # cited, but from the wrong document; expected one retrieved
        snippets = [
            _snippet("fs-1-0", "werkplek-faq.html"),
            _snippet("fs-2-0", "expense-policy.md"),
        ]
        return 201, _answer(SECRET_ANSWER, snippets, ["fs-1-0"])
    if "vakantiedagen" in question:  # uncited model answer
        return 201, _answer(
            SECRET_ANSWER, [_snippet("fs-1-0", "verlofregeling.txt")], [], uncited=True
        )
    if "Rotawick" in question:  # the first run fails, later ones are cited
        if n == 1:
            return 500, {"statusCode": 500, "code": "fusion_unavailable", "message": "x"}
        return 201, _answer(SECRET_ANSWER, [_snippet("fs-1-0", "product-faq.txt")], ["fs-1-0"])
    # salary: the gateway's fixed answer
    return 201, _answer("No information found in the sources.", [], [], answerCode="no_results")


# --- The default set ---------------------------------------------------------------------------


def test_the_default_set_is_the_demo_table_of_examples_readme():
    readme = (REPO / "examples" / "README.md").read_text(encoding="utf-8")
    questions = ec.load_questions(None)

    assert len(questions) == 5
    for q in questions:
        assert q.question in readme
        for doc in q.expected:
            assert (REPO / "examples" / "corpus" / doc).is_file()
    assert [q.expect_abstain for q in questions] == [False, False, False, False, True]


def test_the_abstain_phrases_are_the_fusion_catalogs():
    assert set(ec.ABSTAIN_PHRASES) == {abstain_phrase("en"), abstain_phrase("nl")}


# --- Scoring -----------------------------------------------------------------------------------


def _q(**kw: Any) -> ec.Question:
    return ec.Question(id=kw.pop("id", "q"), question="?", **kw)


def test_a_valid_citation_of_the_expected_document_is_a_hit():
    body = _answer("a", [_snippet("fs-1-0", "dir/on call.md")], ["fs-1-0"])
    r = ec.score_response(_q(expected=["on call.md"]), body, run=1, latency_ms=5)
    assert (r.outcome, r.valid_citations, r.expected_hit, r.expected_retrieved) == (
        "cited",
        1,
        True,
        True,
    )
    assert r.cited_documents == ["dir/on call.md"]
    assert r.answer is None


def test_a_citation_of_an_unknown_snippet_does_not_count():
    body = _answer("a", [_snippet("fs-1-0", "a.md")], ["fs-9-9"])
    r = ec.score_response(_q(expected=["a.md"]), body, run=1, latency_ms=5)
    assert (r.outcome, r.citations, r.valid_citations) == ("uncited", 1, 0)
    assert (r.expected_hit, r.expected_retrieved) == (False, True)


def test_the_uncited_flag_wins_over_citations():
    body = _answer("a", [_snippet("fs-1-0", "a.md")], ["fs-1-0"], uncited=True)
    assert ec.score_response(_q(), body, run=1, latency_ms=5).outcome == "uncited"


@pytest.mark.parametrize(
    "body",
    [
        _answer("No information found in the sources.", [], [], answerCode="no_results"),
        _answer("**No information found in the sources**", [_snippet("fs-1-0", "a.md")], []),
        _answer("  geen informatie gevonden in de bronnen. ", [], []),
    ],
)
def test_abstentions_are_recognized_like_fusion_does(body):
    r = ec.score_response(_q(expect_abstain=True), body, run=1, latency_ms=5)
    assert r.outcome == "abstained"


def test_an_answer_that_only_mentions_the_phrase_is_not_an_abstention():
    body = _answer("No information found in the sources. But maybe 42.", [], [])
    assert ec.score_response(_q(), body, run=1, latency_ms=5).outcome == "uncited"


def test_a_decline_in_other_words_counts_when_fusion_says_so():
    """#519: only fusion judges the wording; without its flag the answer stays uncited."""
    text = "The sources contain no information about the salary range."
    declined = _answer(text, [_snippet("fs-1-0", "a.md")], [], declined=True)
    assert ec.score_response(_q(), declined, run=1, latency_ms=5).outcome == "abstained"
    older = _answer(text, [_snippet("fs-1-0", "a.md")], [])
    assert ec.score_response(_q(), older, run=1, latency_ms=5).outcome == "uncited"


DIAGRAM = "```mermaid\ngraph TD\nA[Photograph] --> B[Submit]\n```"


@pytest.mark.parametrize(
    ("answer", "cited", "diagram", "in_code"),
    [
        (f"The steps [fs-1-0]:\n\n{DIAGRAM}", ["fs-1-0"], True, False),
        (f"The steps:\n\n{DIAGRAM}", [], True, False),
        ("```mermaid\ngraph TD\nA[Submit] --> B[fs-1-0]\n```", [], True, True),
        ("```mermaid\ngraph TD\nA(Cite: fs-1-0)\n```\n", [], True, True),
        # A citation on the closing line leaves the block open, so there is no diagram to draw.
        ("```mermaid\ngraph TD\nA --> B\n``` [fs-1-0]", [], False, True),
        ("- ```mermaid\n  A --> B[fs-9-9]\n  ```", [], True, False),
        ("```python\nx = [1]\n```", [], False, False),
        ("1. Photograph the receipt.", [], False, False),
    ],
)
def test_a_diagram_question_says_what_the_code_block_holds(answer, cited, diagram, in_code):
    body = _answer(answer, [_snippet("fs-1-0", "a.md")], cited)
    r = ec.score_response(_q(diagram=True), body, run=1, latency_ms=5)
    assert (r.diagram, r.citation_in_code) == (diagram, in_code)
    assert r.answer is None
    # Other questions carry neither.
    r = ec.score_response(_q(), body, run=1, latency_ms=5)
    assert (r.diagram, r.citation_in_code) == (None, None)


def test_an_abstain_answer_with_the_note_of_a_missing_source_still_abstains():
    note = "Could not use Jira; this answer may be incomplete."
    body = {"answer": f"{ec.ABSTAIN_PHRASES[0]}\n\n{note}", "missingSources": ["jira"]}
    r = ec.score_response(_q(expect_abstain=True), body, run=1, latency_ms=5)
    assert r.outcome == "abstained"


def test_an_extra_abstain_phrase_counts():
    body = _answer("Nothing relevant.", [], [])
    r = ec.score_response(_q(), body, run=1, latency_ms=5, abstain_phrases=["Nothing relevant"])
    assert r.outcome == "abstained"


@pytest.mark.parametrize(
    ("snippet", "expected", "match"),
    [
        (_snippet("fs-1-0", "oncall-runbook.md"), "oncall-runbook.md", True),
        (_snippet("fs-1-0", "oncall-runbook.md"), "runbook.md", False),
        (_snippet("fs-1-0", "ops/oncall-runbook.md"), "ops/oncall-runbook.md", True),
        (_snippet("fs-1-0", "ops/oncall-runbook.md"), "OPS\\Oncall-Runbook.md", True),
        (
            {"id": "x", "title": "Release procedure", "url": "", "metadata": {}},
            "release procedure",
            True,
        ),
        (
            {"id": "x", "title": "t", "url": "file:///C:/share/Plan%20Q3.md", "metadata": {}},
            "plan q3.md",
            True,
        ),
        (_snippet("fs-1-0", "a.md"), "", False),
    ],
)
def test_snippet_matches(snippet, expected, match):
    assert ec.snippet_matches(snippet, expected) is match


def test_percentile_is_nearest_rank():
    assert ec.percentile([], 95) is None
    assert ec.percentile([3.0, 1.0, 2.0], 50) == 2.0
    assert ec.percentile([float(v) for v in range(1, 21)], 95) == 19.0


@pytest.mark.parametrize(
    ("status", "outcome"),
    [(200, "cited"), (201, "cited"), (302, "error"), (404, "error"), (503, "error")],
)
def test_every_2xx_answer_is_scored(status, outcome):
    """POST /api/ask answers 201 Created (the NestJS default); that is an answer, not an error."""
    body = _answer("a", [_snippet("fs-1-0", "a.md")], ["fs-1-0"])

    def transport(method, url, headers, data, timeout):
        return ec.HttpResult(status, body)

    r = ec.ask(
        _q(),
        run=1,
        base_url="http://127.0.0.1:3000",
        headers={},
        timeout=1.0,
        transport=transport,
        abstain_phrases=ec.ABSTAIN_PHRASES,
        show_answers=False,
        sources=None,
    )
    assert (r.outcome, r.http_status) == (outcome, status)


# --- Question sets -----------------------------------------------------------------------------


def test_a_yaml_and_a_json_set_load_the_same(tmp_path):
    entries = [
        {"id": "a", "question": "Q1?", "expected": "x.md", "sources": ["filesystem"]},
        {"id": "b", "question": "Q2?", "expect": "abstain"},
    ]
    (tmp_path / "set.json").write_text(json.dumps({"questions": entries}), encoding="utf-8")
    (tmp_path / "set.yaml").write_text(
        "questions:\n"
        "  - {id: a, question: 'Q1?', expected: x.md, sources: [filesystem]}\n"
        "  - {id: b, question: 'Q2?', expect: abstain}\n",
        encoding="utf-8",
    )
    from_json = ec.load_questions(tmp_path / "set.json")
    assert ec.load_questions(tmp_path / "set.yaml") == from_json
    assert from_json[0] == ec.Question("a", "Q1?", ["x.md"], False, ["filesystem"])
    assert from_json[1].expect_abstain is True


@pytest.mark.parametrize(
    ("entries", "message"),
    [
        ([], "non-empty"),
        ([{"id": "a"}], "needs an 'id' and a 'question'"),
        ([{"id": "a", "question": "?"}, {"id": "a", "question": "?"}], "duplicate"),
        ([{"id": "a", "question": "?", "expect": "maybe"}], "expect must be"),
        ([{"id": "a", "question": "?", "expect": "abstain", "expected": "x.md"}], "no expected"),
        ([{"id": "a", "question": "?", "sources": "filesystem"}], "sources must be"),
    ],
)
def test_an_unusable_set_is_refused(tmp_path, entries, message):
    path = tmp_path / "set.json"
    path.write_text(json.dumps({"questions": entries}), encoding="utf-8")
    with pytest.raises(ec.SetupError, match=message):
        ec.load_questions(path)


# --- End to end against the fake gateway ---------------------------------------------------------


def test_the_export_of_the_ratings_page_loads():
    """The gateway's feedback export (#299); its own test compares its answer to this file."""
    questions = ec.load_questions(Path(__file__).parent / "fixtures" / "feedback-export.json")
    assert [(q.id, q.expected, q.expect_abstain, q.sources) for q in questions] == [
        ("item-up", ["Leave policy", "handbook.md"], False, None),
        ("item-picked", ["PORTAL-12 Release checklist"], False, ["jira"]),
        ("item-down", [], True, None),
    ]


def test_the_demo_set_against_a_gateway(serve, tmp_path, capsys):
    base_url, gateway = serve(_demo_gateway)
    out_json, out_md = tmp_path / "r.json", tmp_path / "r.md"

    code = ec.main(
        [
            "--base-url", base_url, "--runs", "2", "--source", "filesystem",
            "--token", "t0ken", "--cookie", "polder_session=abc",
            "--json", str(out_json), "--markdown", str(out_md),
        ]
    )  # fmt: skip

    assert code == 1  # one failed request
    report = json.loads(out_json.read_text(encoding="utf-8"))
    by_id = {q["id"]: q for q in report["questions"]}
    assert (by_id["q1-sev1-ack"]["cited"], by_id["q1-sev1-ack"]["expected_hit_rate"]) == (2, 1.0)
    assert by_id["q2-meal-allowance"]["expected_hit_rate"] == 0.0
    assert by_id["q2-meal-allowance"]["expected_retrieved_rate"] == 1.0
    assert by_id["q3-vacation-days"]["uncited"] == 2
    assert (by_id["q4-trial-workspace"]["error"], by_id["q4-trial-workspace"]["cited"]) == (1, 1)
    assert by_id["q5-salary"]["abstained"] == 2
    assert by_id["q5-salary"]["correct_rate"] == 1.0

    overall = report["overall"]
    assert overall["runs"] == 10
    assert (overall["cited"], overall["uncited"], overall["abstained"], overall["error"]) == (
        5,
        2,
        2,
        1,
    )
    assert overall["expected_hit_rate"] == pytest.approx(3 / 7)
    assert overall["abstain_when_expected_rate"] == 1.0
    assert overall["abstain_when_answerable_rate"] == 0.0
    assert overall["correct_rate"] == pytest.approx(5 / 9)  # q1 x2, q4 x1, q5 x2
    assert overall["latency_ms_p50"] is not None
    assert [r["error"] for r in report["runs"] if r["outcome"] == "error"] == [
        "HTTP 500 (fusion_unavailable)"
    ]

    asks = [r for r in gateway.requests if r["path"] == "/api/ask"]
    assert len(asks) == 10
    assert asks[0]["body"] == {
        "question": ec.DEFAULT_QUESTIONS[0]["question"],
        "sources": ["filesystem"],
    }
    assert asks[0]["headers"]["authorization"] == "Bearer t0ken"
    assert asks[0]["headers"]["cookie"] == "polder_session=abc"
    assert asks[0]["headers"]["x-request-id"] == "eval-citations-q1-sev1-ack-1"

    captured = capsys.readouterr()
    assert captured.out == out_md.read_text(encoding="utf-8") + "\n"
    assert "| q2-meal-allowance | expense-policy.md | 2 | 0 | 0 | 0 | 0% | 100% |" in captured.out
    for text in (captured.out, captured.err, out_json.read_text(encoding="utf-8")):
        assert SECRET_ANSWER not in text
        assert "acknowledge a SEV1" not in text  # question texts stay out too


def test_show_answers_puts_questions_and_answers_in_the_reports(serve, tmp_path, capsys):
    base_url, _ = serve(_demo_gateway)
    out_json = tmp_path / "r.json"

    ec.main(["--base-url", base_url, "--runs", "1", "--json", str(out_json), "--show-answers"])

    report = json.loads(out_json.read_text(encoding="utf-8"))
    assert report["runs"][0]["answer"] == SECRET_ANSWER
    assert report["questions"][0]["question"] == ec.DEFAULT_QUESTIONS[0]["question"]
    assert SECRET_ANSWER in capsys.readouterr().out


def test_a_set_file_and_its_sources_are_used(serve, tmp_path):
    base_url, gateway = serve(_demo_gateway)
    path = tmp_path / "set.json"
    path.write_text(
        json.dumps({"questions": [{"id": "x", "question": "SEV1?", "sources": ["jira"]}]}),
        encoding="utf-8",
    )
    assert ec.main(["--base-url", base_url, "--runs", "3", "--questions", str(path)]) == 0
    asks = [r for r in gateway.requests if r["path"] == "/api/ask"]
    assert [r["body"] for r in asks] == [{"question": "SEV1?", "sources": ["jira"]}] * 3


def _closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def test_an_unreachable_gateway_stops_before_any_question(capsys):
    code = ec.main(["--base-url", f"http://127.0.0.1:{_closed_port()}", "--timeout", "2"])
    assert code == 2
    assert "does not answer" in capsys.readouterr().err


@pytest.mark.parametrize("url", ["http://192.0.2.10:3000", "https://polder.example.test"])
def test_a_remote_gateway_needs_allow_remote(url, capsys):
    calls: list[str] = []

    def transport(method, target, headers, data, timeout):
        calls.append(target)
        return ec.HttpResult(503)

    assert ec.main(["--base-url", url], transport=transport) == 2
    assert "--allow-remote" in capsys.readouterr().err
    assert calls == []
    assert ec.main(["--base-url", url, "--allow-remote"], transport=transport) == 2
    assert calls == [url + "/healthz"]


@pytest.mark.parametrize("argv", [["--runs", "0"], ["--base-url", "ftp://127.0.0.1"]])
def test_bad_arguments_exit_2(argv):
    assert ec.main(argv, transport=lambda *a: pytest.fail("no request expected")) == 2


# --- Multi-source coherence and the release set --------------------------------------------------


def test_the_release_set_starts_with_the_default_set_and_adds_multi_source_questions():
    release = ec.load_questions(REPO / "eval" / "citations" / "release-questions.yaml")
    default = ec.load_questions(None)
    assert release[: len(default)] == default
    multi = [q for q in release if q.match_all]
    assert len(multi) >= 2
    for q in multi:
        assert len(q.expected) >= 2
        for doc in q.expected:
            assert (REPO / "examples" / "corpus" / doc).is_file()


def test_match_all_needs_every_expected_document():
    q = _q(expected=["a.md", "b.md"], match_all=True)
    both = _answer(
        "x", [_snippet("fs-1-0", "a.md"), _snippet("fs-2-0", "b.md")], ["fs-1-0", "fs-2-0"]
    )
    one = _answer("x", [_snippet("fs-1-0", "a.md"), _snippet("fs-2-0", "b.md")], ["fs-1-0"])
    r_both = ec.score_response(q, both, run=1, latency_ms=1)
    r_one = ec.score_response(q, one, run=1, latency_ms=1)
    assert (r_both.expected_hit, r_both.expected_retrieved) == (True, True)
    assert (r_one.expected_hit, r_one.expected_retrieved) == (False, True)
    # Without match: all, one of the two is enough.
    assert ec.score_response(_q(expected=["a.md", "b.md"]), one, run=1, latency_ms=1).expected_hit


def test_the_report_gives_the_multi_source_coherence(serve, tmp_path, capsys):
    def respond(body, n):
        snippets = [_snippet("fs-1-0", "a.md"), _snippet("fs-2-0", "b.md")]
        cited = ["fs-1-0", "fs-2-0"] if n % 2 else ["fs-1-0"]  # odd runs cite both
        return 201, _answer("x", snippets, cited)

    base_url, _ = serve(respond)
    path = tmp_path / "set.yaml"
    path.write_text(
        "questions:\n"
        "  - {id: ms, question: 'A and B?', expected: [a.md, b.md], match: all}\n"
        "  - {id: single, question: 'A?', expected: a.md}\n",
        encoding="utf-8",
    )
    out = tmp_path / "r.json"
    args = ["--base-url", base_url, "--runs", "4", "--questions", str(path), "--json", str(out)]
    assert ec.main(args) == 0

    overall = json.loads(out.read_text(encoding="utf-8"))["overall"]
    assert (overall["multi_source_runs"], overall["multi_source_coherence_rate"]) == (4, 0.5)
    printed = capsys.readouterr().out
    assert "Multi-source coherence: 50% of 4 runs cite every expected source." in printed
    assert "| ms | a.md + b.md |" in printed


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"id": "a", "question": "?", "expected": ["x.md", "y.md"], "match": "most"}, "match must"),
        ({"id": "a", "question": "?", "expected": "x.md", "match": "all"}, "two or more"),
    ],
)
def test_an_unusable_match_is_refused(entry, message):
    with pytest.raises(ec.SetupError, match=message):
        ec.parse_questions({"questions": [entry]})


# --- Repeated snippets (#531) --------------------------------------------------------------------


def _passage(
    sid: str, title: str, text: str = "One month notice.", source: str = "filesystem"
) -> dict[str, Any]:
    return {**_snippet(sid, title), "text": text, "source": source}


def test_repeated_snippets_follow_the_gateway_rule():
    first = _passage("a", "Leave policy.pdf")
    assert ec.repeated_snippets([first, _passage("b", "leave  POLICY.docx", "One month\n notice.")])
    assert ec.repeated_snippets([first] * 3) == 2
    for other in (
        _passage("b", "Leave policy.pdf", "Two months notice."),
        _passage("b", "Leave policy BE.pdf"),
        _passage("b", "Leave policy.pdf", "ONE month notice."),
        _passage("b", "Leave policy.pdf", source="incognito"),
        {**_passage("b", "Leave policy.pdf"), "images": [{"id": "x"}]},
    ):
        assert ec.repeated_snippets([first, other]) == 0
    for one, two in (
        ("Release 1.2", "Release 1.3"),
        ("Release 1.2b", "Release 1.3b"),
        ("Contract J.Jansen", "Contract J.Bakker"),
        ("Invoice 2025.Q1", "Invoice 2025.Q2"),
    ):
        assert ec.repeated_snippets([_passage("a", one), _passage("b", two)]) == 0


@pytest.mark.parametrize(
    ("first", "second", "repeats"),
    [
        ({"modified_at": "2024-01-01"}, {"modified_at": "2025-01-01"}, 0),
        ({"created_at": "2024-01-01"}, {"created_at": "2025-01-01"}, 0),
        ({"modified_at": "2024-01-01"}, {}, 1),
        ({"path": "2024/Contract.docx"}, {"path": "2025/Contract.docx"}, 0),
        ({"path": "2024/a/Contract.docx"}, {"path": "2024\\b\\Contract.docx"}, 1),
    ],
)
def test_copies_of_another_date_or_folder_are_no_repeats(first, second, repeats):
    snippets = [
        {**_passage(sid, "Contract.docx"), "metadata": metadata}
        for sid, metadata in (("a", first), ("b", second))
    ]
    assert ec.repeated_snippets(snippets) == repeats


def test_the_report_gives_the_share_with_repeated_snippets(serve, tmp_path, capsys):
    secret = "Vault 7319 opens at noon."

    def respond(body, n):
        snippets = [_passage("fs-1-0", "a.pdf", secret), _passage("fs-2-0", "b.md", secret)]
        if body["question"] == "A?" and n == 1:
            snippets.append(_passage("fs-3-0", "a.docx", secret))
        return 201, _answer(SECRET_ANSWER, snippets, ["fs-1-0"])

    base_url, _ = serve(respond)
    path = tmp_path / "set.json"
    questions = [{"id": "a", "question": "A?"}, {"id": "b", "question": "B?"}]
    path.write_text(json.dumps({"questions": questions}), encoding="utf-8")
    out = tmp_path / "r.json"
    args = ["--base-url", base_url, "--runs", "2", "--questions", str(path), "--json", str(out)]

    assert ec.main(args) == 0

    raw = out.read_text(encoding="utf-8")
    overall = json.loads(raw)["overall"]
    assert (overall["repeat_runs"], overall["repeated_snippets"]) == (1, 1)
    assert (overall["repeat_rate"], overall["repeat_question_rate"]) == (0.25, 0.5)
    printed = capsys.readouterr().out
    assert (
        "Repeated snippets: 25% of runs and 50% of questions read a snippet with the text and "
        "title of an earlier one (1 of 9 places). 4 more had the same text with another title"
        in printed
    )
    assert (overall["snippet_places"], overall["same_text_snippets"]) == (9, 5)
    assert "Verdict on repeats: TRY rerank.dropRepeatedSnippets: 50.0%" in printed
    assert "noon" not in raw + printed


def test_the_verdict_on_repeats_follows_the_threshold():
    def verdict(rate, places=10):
        overall = {"repeat_question_rate": rate, "snippet_places": places}
        return ec.repeat_verdict(overall, ec.DEFAULT_REPEAT_THRESHOLD)

    assert verdict(0.05).startswith("TRY rerank.dropRepeatedSnippets: 5.0% of the questions")
    assert verdict(0.049).startswith("LEAVE rerank.dropRepeatedSnippets off: 4.9%")
    assert verdict(None).startswith("NONE: ")
    assert verdict(0.0, places=0).startswith("NONE: ")


def test_snippets_of_the_users_own_files_take_no_part_in_the_count():
    own = [_passage(sid, "a.pdf", source="project") for sid in ("a", "b")]
    assert ec.same_text_snippets(own) == 0
    assert ec.compared_snippets(own) == []


@pytest.mark.parametrize("value", ["0", "1.1"])
def test_a_repeat_threshold_outside_its_range_exits_2(value, capsys):
    assert ec.main(["--repeat-threshold", value]) == 2
    assert "--repeat-threshold must be above 0" in capsys.readouterr().err


# --- Diagram questions (#519) --------------------------------------------------------------------


def test_the_diagram_set_loads_and_names_documents_of_the_corpus():
    questions = ec.load_questions(REPO / "eval" / "citations" / "diagram-questions.yaml")
    diagrams = [q for q in questions if q.diagram]
    declines = [q for q in questions if q.expect_abstain]
    assert (len(diagrams), len(declines)) == (6, 6)
    assert len(diagrams) + len(declines) == len(questions)
    for q in diagrams:
        assert q.expected
        for doc in q.expected:
            assert (REPO / "examples" / "corpus" / doc).is_file()
    for q in questions:  # each in both languages
        assert {f"{q.id[:-2]}en", f"{q.id[:-2]}nl"} <= {other.id for other in questions}


@pytest.mark.parametrize("form", ["table", True, ["diagram"]])
def test_an_unknown_form_is_refused(form):
    entry = {"id": "a", "question": "?", "form": form}
    with pytest.raises(ec.SetupError, match="form must"):
        ec.parse_questions({"questions": [entry]})


def test_the_report_gives_the_diagram_rates_without_the_answers(serve, tmp_path, capsys):
    secret = "```mermaid\ngraph TD\nA[Vault 7319] --> B"

    def respond(body, n):
        snippets = [_snippet("fs-1-0", "a.md")]
        if n == 1:
            return 201, _answer(f"[fs-1-0]\n{secret}\n```", snippets, ["fs-1-0"])
        if n == 2:
            return 201, _answer(f"{secret}[fs-1-0]\n```", snippets, [], uncited=True)
        return 201, _answer("No diagram: vault 7319.", snippets, [], uncited=True)

    base_url, _ = serve(respond)
    path = tmp_path / "set.json"
    out = tmp_path / "r.json"
    args = ["--base-url", base_url, "--runs", "4", "--questions", str(path), "--json", str(out)]
    entry = {"id": "d", "question": "Draw A.", "expected": "a.md"}

    path.write_text(json.dumps({"questions": [{**entry, "form": "diagram"}]}), encoding="utf-8")
    assert ec.main(args) == 0
    raw = out.read_text(encoding="utf-8")
    overall = json.loads(raw)["overall"]
    assert overall["diagram_runs"] == 4
    assert (overall["diagram_rate"], overall["diagram_cited_rate"]) == (0.5, 0.25)
    assert overall["diagram_cited_in_code_rate"] == 0.25
    printed = capsys.readouterr().out
    assert (
        "Diagrams: 50% of 4 runs drew one, 25% drew one with a source, and 25% had a source only "
        "inside the code block." in printed
    )
    assert "7319" not in raw + printed

    # A set without such questions reports nothing about diagrams.
    path.write_text(json.dumps({"questions": [entry]}), encoding="utf-8")
    assert ec.main(args) == 0
    assert "diagram_rate" not in json.loads(out.read_text(encoding="utf-8"))["overall"]
    assert "Diagrams:" not in capsys.readouterr().out
