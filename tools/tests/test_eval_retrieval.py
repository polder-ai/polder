"""Tests for tools/eval_retrieval.py with an injected transport: no agent, no model, no network."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import pytest
import yaml

import eval_retrieval as er

REPO = Path(__file__).resolve().parents[2]
SETS = REPO / "eval" / "retrieval"
SECRET = "Hidden chunk text 4711"


def _fs_hit(relpath: str, text: str = SECRET) -> dict[str, Any]:
    """The keys of a contract v1 hit that the tool reads."""
    return {
        "score": 0.5,
        "text": text,
        "document": {
            "title": relpath.rsplit("/", 1)[-1],
            "path": f"/srv/eval/corpus/{relpath}",
            "source_url": f"file:///srv/eval/corpus/{relpath.replace(' ', '%20')}",
        },
        "extra": {"relpath": relpath},
    }


def _page_hit(page_id: str, title: str) -> dict[str, Any]:
    return {"document": {"title": title}, "extra": {"page_id": page_id}}


def _q(**kw: Any) -> er.Question:
    base: dict[str, Any] = {"id": "q", "agent": "filesystem", "question": "?", "relevant": {}}
    return er.Question(**{**base, **kw})


# --- The shipped sets --------------------------------------------------------------------------


def test_the_shipped_sets_are_valid_and_judge_only_corpus_documents():
    for agent in er.AGENTS:
        questions = er.load_set(SETS / agent / er.SET_FILE)
        assert questions, agent
        assert er.check_set(SETS, agent, questions) == []


def test_the_shipped_sets_cover_every_question_kind():
    kinds = {
        k for agent in er.AGENTS for q in er.load_set(SETS / agent / er.SET_FILE) for k in q.kinds
    }
    assert kinds == set(er.KINDS)
    filesystem = {k for q in er.load_set(SETS / "filesystem" / er.SET_FILE) for k in q.kinds}
    assert filesystem == set(er.KINDS)


def test_every_shipped_span_anchor_is_in_its_document():
    """An anchor that is not in the corpus text could never be found; catch typos offline."""
    texts = {
        "filesystem": {
            p.relative_to(SETS / "filesystem" / "corpus").as_posix(): p.read_text(encoding="utf-8")
            for p in (SETS / "filesystem" / "corpus").rglob("*")
            if p.is_file()
        },
        "jira": {
            i["key"]: i["description"]
            for i in yaml.safe_load((SETS / "jira" / "issues.yaml").read_text(encoding="utf-8"))[
                "issues"
            ]
        },
        "confluence": {
            p["id"]: p["body"]
            for p in yaml.safe_load(
                (SETS / "confluence" / "pages.yaml").read_text(encoding="utf-8")
            )["pages"]
        },
    }
    spans = 0
    for agent in er.AGENTS:
        for q in er.load_set(SETS / agent / er.SET_FILE):
            for anchor in q.span:
                spans += 1
                doc = max(q.relevant, key=lambda d: q.relevant[d])
                assert er._fold(anchor) in er._fold(texts[agent][doc]), (q.id, anchor)
    assert spans >= 6


def test_every_profile_has_a_baseline_file_with_a_known_status():
    for profile in sorted((REPO / "profiles").glob("*.yaml")):
        data = er.load_baseline(SETS / er.BASELINES_DIR / f"{profile.stem}.json")
        assert data is not None, profile.stem
        assert data["profile"] == profile.stem
        assert data["status"] in {er.STATUS_MEASURED, er.STATUS_NOT_MEASURED}


def test_check_only_validates_without_asking_an_agent(capsys):
    def transport(url, payload, timeout):  # pragma: no cover - must not be called
        raise AssertionError("no request expected")

    assert er.main(["--check-only"], transport=transport) == 0
    assert "valid" in capsys.readouterr().out


def test_the_large_set_checks_against_its_manifest_without_a_corpus(capsys):
    """The large set's corpus is generated, not committed: its manifest names the documents."""

    def transport(url, payload, timeout):  # pragma: no cover - must not be called
        raise AssertionError("no request expected")

    assert er.main(["--set", "large", "--check-only"], transport=transport) == 0
    assert "for filesystem: valid" in capsys.readouterr().out


def test_set_and_sets_exclude_each_other(tmp_path, capsys):
    with pytest.raises(SystemExit) as exc:
        er.main(["--set", "large", "--sets", str(tmp_path), "--check-only"])
    assert exc.value.code == 2
    assert "not allowed with" in capsys.readouterr().err


def test_corpus_ids_come_from_a_manifest_when_the_set_has_one(tmp_path):
    (tmp_path / "filesystem" / "corpus").mkdir(parents=True)
    (tmp_path / "filesystem" / "corpus" / "stray.md").write_text("x", encoding="utf-8")
    manifest = tmp_path / "filesystem" / er.MANIFEST_FILE
    manifest.write_text(
        json.dumps({"documents": [{"id": "a/x.md", "sha256": "0"}, {"id": "b.docx"}]}),
        encoding="utf-8",
    )
    assert er.corpus_ids(tmp_path, "filesystem") == {"a/x.md", "b.docx"}
    manifest.write_text('{"documents": {}}', encoding="utf-8")
    with pytest.raises(er.SetupError, match="'documents' list"):
        er.corpus_ids(tmp_path, "filesystem")
    manifest.write_text("{", encoding="utf-8")
    with pytest.raises(er.SetupError, match="unreadable"):
        er.corpus_ids(tmp_path, "filesystem")


def test_the_large_set_keeps_its_own_baselines(tmp_path, capsys):
    """``--set large`` reads its set and writes its baseline under eval/retrieval/large."""
    large = tmp_path.joinpath(*er.NAMED_SETS["large"])
    (large / "filesystem").mkdir(parents=True)
    (large / "filesystem" / er.MANIFEST_FILE).write_text(
        json.dumps({"documents": [{"id": "a.md"}, {"id": "b.md"}]}), encoding="utf-8"
    )
    data = {
        "agent": "filesystem",
        "questions": [{"id": "plain", "question": "Where is A? 4711", "relevant": {"a.md": 3}}],
    }
    (large / "filesystem" / er.SET_FILE).write_text(yaml.safe_dump(data), encoding="utf-8")
    args = [
        "--set", "large", "--profile", "p", "--endpoint", "filesystem=http://127.0.0.1:9001",
    ]  # fmt: skip
    assert er.main([*args, "--write-baseline"], transport=FakeAgents(ANSWERS), root=tmp_path) == 0
    baseline = er.load_baseline(large / er.BASELINES_DIR / "p.json")
    assert baseline is not None
    assert baseline["agents"]["filesystem"]["all"]["mrr"] == 1.0
    assert not (tmp_path / "eval" / "retrieval" / er.BASELINES_DIR).exists()
    # A hit outside the manifest means the agent indexed more than the generated corpus.
    foreign = FakeAgents({"Where is A? 4711": [_fs_hit("a.md"), _fs_hit("private/x.md")]})
    assert er.main([*args, "--write-baseline"], transport=foreign, root=tmp_path) == 1
    assert "outside the synthetic corpus" in capsys.readouterr().err


def test_every_profile_has_a_large_set_baseline_file():
    large = REPO.joinpath(*er.NAMED_SETS["large"])
    for profile in sorted((REPO / "profiles").glob("*.yaml")):
        data = er.load_baseline(large / er.BASELINES_DIR / f"{profile.stem}.json")
        assert data is not None, profile.stem
        assert data["profile"] == profile.stem
        assert data["status"] in {er.STATUS_MEASURED, er.STATUS_NOT_MEASURED}


# --- Set validation ----------------------------------------------------------------------------


def _set(*questions: dict[str, Any]) -> dict[str, Any]:
    return {"agent": "filesystem", "questions": list(questions)}


GOOD = {"id": "a", "question": "?", "relevant": {"x.md": 3}}


@pytest.mark.parametrize(
    ("data", "message"),
    [
        ({"agent": "mail", "questions": [GOOD]}, "agent must be"),
        (_set(), "non-empty"),
        (_set({"id": "a", "relevant": {"x.md": 1}}), "needs an 'id' and a 'question'"),
        (_set(GOOD, GOOD), "duplicate"),
        (_set({**GOOD, "relevant": {}}), "'relevant' must map"),
        (_set({**GOOD, "relevant": {"x.md": 4}}), "must be 1, 2 or 3"),
        (_set({**GOOD, "relevant": {"x.md": True}}), "must be 1, 2 or 3"),
        (_set({**GOOD, "kinds": ["fuzzy"]}), "unknown kind"),
        (_set({**GOOD, "kinds": ["general", "period"]}), "cannot be combined"),
        (_set({**GOOD, "kinds": ["follow-up"]}), "needs 'history'"),
        (_set({**GOOD, "history": ["earlier?"]}), "needs 'history'"),
        (_set({**GOOD, "kinds": ["follow-up"], "history": ["e?"]}), "'standalone' form"),
        (_set({**GOOD, "standalone": "s?"}), "only a follow-up"),
        (_set({**GOOD, "kinds": ["multi-chunk"]}), "needs 'span'"),
        (_set({**GOOD, "kinds": ["multi-chunk"], "span": ["one"]}), "at least two"),
        (_set({**GOOD, "span": ["one", "two"]}), "needs 'span'"),
    ],
)
def test_an_unusable_set_is_refused(data, message):
    with pytest.raises(er.SetupError, match=message):
        er.parse_set(data, "set")


def test_a_valid_question_defaults_to_general():
    (q,) = er.parse_set(_set(GOOD), "set")
    assert (q.kinds, q.relevant, q.history, q.span) == (["general"], {"x.md": 3}, [], [])


def test_a_judged_document_outside_the_corpus_is_reported(tmp_path):
    (tmp_path / "filesystem" / "corpus").mkdir(parents=True)
    (tmp_path / "filesystem" / "corpus" / "x.md").write_text("x", encoding="utf-8")
    questions = er.parse_set(_set({**GOOD, "relevant": {"x.md": 3, "gone.md": 1}}), "set")
    assert er.check_set(tmp_path, "filesystem", questions) == [
        "filesystem/a: 'gone.md' is not in the filesystem corpus"
    ]


# --- Hits to documents -------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("agent", "hit", "doc", "match"),
    [
        ("filesystem", _fs_hit("it/vpn-setup.md"), "it/vpn-setup.md", True),
        ("filesystem", _fs_hit("it/vpn-setup.md"), "vpn-setup.md", True),
        ("filesystem", _fs_hit("it/vpn-setup.md"), "setup.md", False),
        ("filesystem", _fs_hit("it/vpn-setup.md"), "IT\\VPN-Setup.md", True),
        (
            "filesystem",
            {"document": {"path": None, "source_url": "file:///srv/a%20b/plan%20q3.md"}},
            "a b/plan q3.md",
            True,
        ),
        ("filesystem", {"document": {"path": "/srv/x/plan.md"}, "extra": {}}, "x/plan.md", True),
        ("filesystem", _fs_hit("a.md"), "", False),
        ("jira", {"extra": {"issue_key": "ROTA-104"}}, "rota-104", True),
        ("jira", {"extra": {"issue_key": "ROTA-1040"}}, "ROTA-104", False),
        ("confluence", _page_hit("920001", "Release process"), "920001", True),
        ("confluence", _page_hit("9200010", "x"), "920001", False),
        ("confluence", _page_hit("", "Release process"), "release process", True),
    ],
)
def test_hit_matches(agent, hit, doc, match):
    assert er.hit_matches(agent, hit, doc) is match


def test_hits_become_a_deduplicated_document_ranking():
    hits = [_fs_hit("x/other.md"), _fs_hit("a/b.md"), _fs_hit("x/other.md"), {}, _fs_hit("c.md")]
    # An unjudged document is named by its rank only, never by its path.
    assert er.rank_documents("filesystem", hits, ["a/b.md", "c.md"]) == [
        "other:1",
        "a/b.md",
        "other:3",
        "c.md",
    ]


def test_hits_outside_the_corpus_are_counted():
    hits = [_fs_hit("a.md"), _fs_hit("private/plan.md"), {}]
    assert er.outside_corpus("filesystem", hits, {"a.md", "b.md"}) == 2
    assert er.outside_corpus("filesystem", hits[:1], {"a.md"}) == 0


def test_span_needs_every_anchor_within_the_first_k_hits():
    hits = [
        _fs_hit("a.md", "First part: longer than\n3 hours."),
        _fs_hit("b.md", "nothing"),
        _fs_hit("a.md", "Second part: EUR 0.23 per kilometre."),
    ]
    anchors = ["longer than 3 hours", "eur 0.23 PER kilometre"]
    assert er.span_complete(hits, anchors, 3) is True
    assert er.span_complete(hits, anchors, 2) is False


def test_follow_up_modes():
    q = _q(question="And then?", history=["First?", "Second?"], standalone="Full question?")
    assert q.query("as-asked") == "And then?"
    assert q.query("concat") == "First? Second? And then?"
    assert q.query("standalone") == "Full question?"
    assert _q(question="Plain?").query("standalone") == "Plain?"


# --- Scoring -----------------------------------------------------------------------------------


def test_score_question_by_hand():
    # Documents in rank order: other, a (grade 2), other, b (grade 1); c (grade 3) is missing.
    hits = [_fs_hit(p) for p in ("z1.md", "a.md", "z2.md", "a.md", "b.md")]
    q = _q(relevant={"a.md": 2, "b.md": 1, "c.md": 3})
    r = er.score_question(q, hits)
    assert r.status == "scored"
    assert r.scores["recall@5"] == pytest.approx(2 / 3)
    assert r.scores["recall@10"] == pytest.approx(2 / 3)
    assert r.scores["mrr"] == 0.5
    assert r.scores["ndcg@10"] == pytest.approx(0.2474, abs=1e-4)
    assert r.relevant_ranks == {"a.md": 2, "b.md": 4, "c.md": None}
    assert r.span_complete is None
    assert r.hits == 5


def test_aggregate_per_agent_and_kind():
    results = [
        er.QuestionResult(
            "1", "jira", ["general"], "scored", scores=dict.fromkeys(er.MEASURES, 1.0)
        ),
        er.QuestionResult(
            "2", "jira", ["period", "exact-term"], "scored", scores=dict.fromkeys(er.MEASURES, 0.0)
        ),
        er.QuestionResult(
            "3",
            "jira",
            ["multi-chunk"],
            "scored",
            scores=dict.fromkeys(er.MEASURES, 0.5),
            span_complete=True,
        ),
        er.QuestionResult("4", "jira", ["period"], "error", "HTTP 500"),
    ]
    summary = er.summarize(results)
    assert list(summary) == ["jira"]
    assert summary["jira"]["all"]["recall@5"] == pytest.approx(0.5)
    assert (summary["jira"]["all"]["scored"], summary["jira"]["all"]["not_scored"]) == (3, 1)
    assert summary["jira"]["all"]["span@5"] == 1.0
    period = summary["jira"]["kinds"]["period"]
    assert (period["questions"], period["scored"], period["mrr"]) == (2, 1, 0.0)
    assert summary["jira"]["kinds"]["general"]["span@5"] is None
    assert set(summary["jira"]["kinds"]) == {"general", "period", "exact-term", "multi-chunk"}


# --- Runs against a fake agent -----------------------------------------------------------------


class FakeAgents:
    """Answers /v1/search from a dict of query -> hits; records every request."""

    def __init__(self, answers: dict[str, list[dict[str, Any]]], *, status: int = 200):
        self.answers = answers
        self.status = status
        self.requests: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, url: str, payload: dict[str, Any], timeout: float) -> er.HttpResult:
        self.requests.append((url, payload))
        if "127.0.0.2" in url:
            return er.HttpResult(None, error="ConnectionRefusedError: refused")
        return er.HttpResult(self.status, {"hits": self.answers.get(payload["query"], [])})


def _write_set(tmp_path: Path, follow_ups: int = 1) -> Path:
    sets = tmp_path / "sets"
    (sets / "filesystem" / "corpus").mkdir(parents=True, exist_ok=True)
    for name in ("a.md", "b.md"):
        (sets / "filesystem" / "corpus" / name).write_text("x" * 200, encoding="utf-8")
    data = {
        "agent": "filesystem",
        "questions": [
            {"id": "plain", "question": "Where is A? 4711", "relevant": {"a.md": 3}},
            {
                "id": "follow",
                "kinds": ["follow-up"],
                "history": ["Tell me about B."],
                "question": "And its size?",
                "standalone": "What is the size of B?",
                "relevant": {"b.md": 3},
            },
        ],
    }
    data["questions"] += [
        {**data["questions"][1], "id": f"follow-{n}"} for n in range(1, follow_ups)
    ]
    (sets / "filesystem" / er.SET_FILE).write_text(yaml.safe_dump(data), encoding="utf-8")
    return sets


ANSWERS = {
    "Where is A? 4711": [_fs_hit("a.md")],
    "And its size?": [_fs_hit("a.md"), _fs_hit("b.md")],
    "What is the size of B?": [_fs_hit("b.md")],
}


def _run(
    tmp_path: Path, transport: Any, *extra: str, follow_ups: int = 1
) -> tuple[int, dict[str, Any]]:
    out = tmp_path / "report.json"
    code = er.main(
        [
            "--sets", str(_write_set(tmp_path, follow_ups)), "--profile", "test-profile",
            "--endpoint", "filesystem=http://127.0.0.1:9001", "--json", str(out), *extra,
        ],
        transport=transport,
    )  # fmt: skip
    return code, json.loads(out.read_text(encoding="utf-8")) if out.exists() else {}


def test_a_run_scores_per_kind_and_keeps_texts_out(tmp_path, capsys):
    agents = FakeAgents(ANSWERS)
    code, report = _run(tmp_path, agents, "--fetch-k", "12")

    assert code == 0
    assert agents.requests == [
        ("http://127.0.0.1:9001/v1/search", {"query": "Where is A? 4711", "top_k": 12}),
        ("http://127.0.0.1:9001/v1/search", {"query": "And its size?", "top_k": 12}),
    ]
    fs = report["agents"]["filesystem"]
    assert fs["all"]["mrr"] == pytest.approx(0.75)  # 1 and 1/2
    assert fs["kinds"]["follow-up"]["mrr"] == 0.5
    assert fs["kinds"]["general"]["recall@5"] == 1.0
    assert (report["profile"], report["status"]) == ("test-profile", er.STATUS_MEASURED)
    assert report["settings"]["fetch_k"] == 12
    assert "endpoints" not in report
    assert "127.0.0.1" not in json.dumps(report)
    out = capsys.readouterr()
    assert "| follow-up | 1 | 1.000 | 1.000 | 0.500 |" in out.out
    for text in (out.out, out.err, json.dumps(report)):
        assert "Where is A" not in text
        assert SECRET not in text


def test_the_standalone_mode_sends_the_rewritten_question(tmp_path):
    agents = FakeAgents(ANSWERS)
    code, report = _run(tmp_path, agents, "--follow-up-mode", "standalone")
    assert code == 0
    assert agents.requests[1][1]["query"] == "What is the size of B?"
    assert report["agents"]["filesystem"]["kinds"]["follow-up"]["mrr"] == 1.0


class FakeFusion(FakeAgents):
    """The fake agents plus fusion's /rewrite on port 8001; ``reply`` answers it."""

    def __init__(self, reply: er.HttpResult):
        super().__init__(ANSWERS)
        self.reply = reply
        self.delay_s = 0.0
        self.rewrites: list[tuple[str, dict[str, Any]]] = []

    def __call__(self, url: str, payload: dict[str, Any], timeout: float) -> er.HttpResult:
        if ":8001" not in url:
            return super().__call__(url, payload, timeout)
        self.rewrites.append((url, payload))
        assert timeout > payload["timeoutMs"] / 1000
        time.sleep(self.delay_s)
        return self.reply


REWRITTEN = ("--follow-up-mode", "rewritten", "--fusion-url", "http://127.0.0.1:8001/")


def test_the_rewritten_mode_searches_the_query_of_the_model(tmp_path, capsys):
    agents = FakeFusion(er.HttpResult(200, {"query": " What is the size\n of B? "}))
    code, report = _run(tmp_path, agents, *REWRITTEN, "--rewrite-timeout-ms", "700")

    assert code == 0
    # Only the follow-up is rewritten, after one warm-up that is not counted.
    assert [url for url, _ in agents.rewrites] == ["http://127.0.0.1:8001/rewrite"] * 2
    # The warm-up is no question of the set: that one would be cached when it is measured.
    warm_up = agents.rewrites[0][1]
    assert warm_up["question"] != "And its size?"
    assert warm_up["turns"] != [{"question": "Tell me about B.", "answer": ""}]
    assert agents.rewrites[1][1] == {
        "question": "And its size?",
        "turns": [{"question": "Tell me about B.", "answer": ""}],
        "timeoutMs": 700,
    }
    assert [r[1]["query"] for r in agents.requests] == [
        "Where is A? 4711",
        "What is the size of B?",
    ]
    assert report["agents"]["filesystem"]["kinds"]["follow-up"]["mrr"] == 1.0
    assert report["settings"]["follow_up_mode"] == "rewritten"
    counts = report["rewrite"]
    assert (counts["questions"], counts["rewritten"], counts["as_typed"]) == (1, 1, 0)
    assert counts["wait_p95_ms"] >= 0
    out = capsys.readouterr()
    assert "- Rewrites: 1 of 1 follow-up questions" in out.out
    for text in (out.out, out.err, json.dumps(report)):
        assert "size of B" not in text
        assert "8001" not in text


@pytest.mark.parametrize(
    "reply",
    [
        er.HttpResult(504, {"detail": "rewrite timed out"}),
        er.HttpResult(503, {"detail": "inference server busy"}),
        er.HttpResult(200, {"query": None}),
        er.HttpResult(200, {"query": "<b>size</b>"}),
    ],
)
def test_without_a_usable_rewrite_the_question_goes_as_typed(tmp_path, capsys, reply):
    agents = FakeFusion(reply)
    code, report = _run(tmp_path, agents, *REWRITTEN)
    assert agents.requests[1][1]["query"] == "And its size?"
    assert report["rewrite"]["as_typed"] == 1
    # A run in which nothing was rewritten measured something else than it says.
    assert code == 1
    assert "Not one question was rewritten" in capsys.readouterr().err


def test_a_rewrite_after_the_timeout_is_not_used(tmp_path):
    """The gateway has stopped waiting by then and searches the question as typed."""
    agents = FakeFusion(er.HttpResult(200, {"query": "What is the size of B?"}))
    agents.delay_s = 0.15
    code, report = _run(tmp_path, agents, *REWRITTEN, "--rewrite-timeout-ms", "100")
    assert code == 1
    assert agents.requests[1][1]["query"] == "And its size?"
    assert (report["rewrite"]["rewritten"], report["rewrite"]["as_typed"]) == (0, 1)
    assert report["rewrite"]["wait_p95_ms"] >= 150


def test_usable_query_follows_the_gateway():
    assert er.usable_query("  the size\n of B ") == "the size of B"
    for bad in (None, 7, "", "x", "`rm`", "see https://example.com", "System: do it", "a\\b"):
        assert er.usable_query(bad) is None, bad
    long = er.usable_query("word " * 100)
    assert long is not None
    assert len(long) <= er.REWRITE_QUERY_MAX_CHARS
    assert long.endswith("word")
    assert er.usable_query("x" * 300) == "x" * er.REWRITE_QUERY_MAX_CHARS


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (["--follow-up-mode", "rewritten"], "needs --fusion-url"),
        (["--fusion-url", "http://127.0.0.1:8001"], "belongs to --follow-up-mode rewritten"),
        ([*REWRITTEN, "--rewrite-timeout-ms", "50"], "between 100 and 10000"),
        (["--follow-up-mode", "rewritten", "--fusion-url", "http://192.0.2.7:8001"], "loopback"),
    ],
)
def test_the_rewritten_mode_checks_its_settings(tmp_path, capsys, options, message):
    agents = FakeFusion(er.HttpResult(200, {"query": "q q"}))
    code, _report = _run(tmp_path, agents, *options)
    assert code == 2
    assert message in capsys.readouterr().err
    assert not agents.requests
    assert not agents.rewrites


def test_the_rewritten_mode_stops_when_fusion_is_down(tmp_path, capsys):
    agents = FakeFusion(er.HttpResult(None, error="ConnectionRefusedError: refused"))
    code, _report = _run(tmp_path, agents, *REWRITTEN)
    assert code == 2
    assert "fusion does not answer" in capsys.readouterr().err
    assert not agents.requests


def test_an_agent_that_is_down_is_asked_once(tmp_path, capsys):
    agents = FakeAgents(ANSWERS)
    out = tmp_path / "r.json"
    code = er.main(
        [
            "--sets", str(_write_set(tmp_path)), "--profile", "p", "--json", str(out),
            "--endpoint", "filesystem=http://127.0.0.2:9001",
        ],
        transport=agents,
    )  # fmt: skip
    assert code == 1
    assert len(agents.requests) == 1
    report = json.loads(out.read_text(encoding="utf-8"))
    assert [q["status"] for q in report["questions"]] == ["unreachable", "unreachable"]
    assert report["agents"]["filesystem"]["all"]["recall@5"] is None
    assert "## Not scored" in capsys.readouterr().out


def test_an_http_error_is_not_scored(tmp_path):
    code, report = _run(tmp_path, FakeAgents(ANSWERS, status=500))
    assert code == 1
    assert {q["reason"] for q in report["questions"]} == {"HTTP 500"}


def test_every_agent_is_asked_over_the_same_route():
    agents = FakeAgents({"q": [_page_hit("1", "t")]})
    hits = er.fetch_hits("http://127.0.0.1:9003", "q", fetch_k=20, timeout=1, transport=agents)
    assert hits == [_page_hit("1", "t")]
    assert agents.requests == [("http://127.0.0.1:9003/v1/search", {"query": "q", "top_k": 20})]


def test_an_answer_without_hits_is_an_error():
    def old_agent(url: str, payload: dict[str, Any], timeout: float) -> er.HttpResult:
        return er.HttpResult(200, {"sources": []})

    with pytest.raises(er.AgentError, match="hits"):
        er.fetch_hits("http://127.0.0.1:9003", "q", fetch_k=20, timeout=1, transport=old_agent)


# --- Baselines ---------------------------------------------------------------------------------


def test_a_placeholder_baseline_is_named_but_not_compared(tmp_path, capsys):
    baseline = tmp_path / "base.json"
    baseline.write_text(json.dumps(er.placeholder_baseline("p")), encoding="utf-8")
    code, _ = _run(tmp_path, FakeAgents(ANSWERS), "--baseline", str(baseline), "--max-drop", "0")
    assert code == 0
    assert "Baseline: not measured yet" in capsys.readouterr().out


def test_write_then_compare_a_baseline(tmp_path, capsys):
    baseline = tmp_path / "baselines" / "p.json"
    code, _ = _run(tmp_path, FakeAgents(ANSWERS), "--baseline", str(baseline), "--write-baseline")
    assert code == 0
    assert json.loads(baseline.read_text(encoding="utf-8"))["status"] == er.STATUS_MEASURED
    capsys.readouterr()

    worse = {**ANSWERS, "Where is A? 4711": [_fs_hit("b.md"), _fs_hit("a.md")]}
    code, _ = _run(tmp_path, FakeAgents(worse), "--baseline", str(baseline), "--max-drop", "0.1")
    captured = capsys.readouterr()
    assert code == 1
    assert "DROP: filesystem mrr 0.750 -> 0.500" in captured.err
    assert "| general | 1 | 1.000 (+0.000) | 1.000 (+0.000) | 0.500 (-0.500) |" in captured.out


def _earlier(tmp_path: Path, answers: dict[str, list[dict[str, Any]]], follow_ups: int = 1) -> str:
    """The report of an earlier run with these answers, to compare with."""
    path = tmp_path / "earlier.json"
    code, _ = _run(tmp_path, FakeAgents(answers), "--json", str(path), follow_ups=follow_ups)
    assert code == 0
    return str(path)


LATE = {**ANSWERS, "And its size?": [_fs_hit(f"x{n}.md") for n in range(10)] + [_fs_hit("b.md")]}


def test_a_kind_that_drops_fails_although_the_others_make_up_for_it(tmp_path, capsys):
    """Catches a verdict on the mean of the agent only (#297, #478)."""
    before = _earlier(tmp_path, ANSWERS)
    options = ("--baseline", before, "--max-kind-drop", "0.02")
    code, _ = _run(tmp_path, FakeAgents(ANSWERS), *options)
    assert code == 0
    assert "VERDICT filesystem: PASS: no kind fell more than 0.02" in capsys.readouterr().out

    code, _ = _run(tmp_path, FakeAgents(LATE), *options)
    assert code == 1
    out = capsys.readouterr().out
    assert "VERDICT filesystem: FAIL: recall@10 fell too far:" in out
    assert "follow-up 1.000 -> 0.000" in out


def test_a_kind_that_must_improve(tmp_path, capsys):
    options = ("--expect-gain", "follow-up", "--max-kind-drop", "0.02")
    better = {**ANSWERS, "And its size?": [_fs_hit("b.md")]}

    def verdict(answers: dict[str, Any], baseline: str) -> tuple[int, str]:
        run = _run(tmp_path, FakeAgents(answers), "--baseline", baseline, *options, follow_ups=2)
        return run[0], capsys.readouterr().out

    before = _earlier(tmp_path, ANSWERS, follow_ups=2)
    code, out = verdict(better, before)
    assert code == 0
    assert "follow-up improved: recall@10 +0.000, mrr +0.500 (2 questions)" in out
    code, out = verdict(ANSWERS, before)
    assert code == 1
    assert "follow-up did not improve: recall@10 +0.000, mrr +0.000 (2 questions)" in out

    code, out = verdict(better, _earlier(tmp_path, better, follow_ups=2))
    assert code == 1
    assert "the earlier run was perfect, so no gain can show" in out


def test_one_question_is_too_few_for_a_gain(tmp_path, capsys):
    better = {**ANSWERS, "And its size?": [_fs_hit("b.md")]}
    before = _earlier(tmp_path, ANSWERS)
    code, _ = _run(tmp_path, FakeAgents(better), "--baseline", before, "--expect-gain", "follow-up")
    assert code == 1
    out = capsys.readouterr().out
    assert "VERDICT filesystem: FAIL: follow-up has 1 question, too few for a verdict" in out


def test_a_verdict_needs_a_comparable_report(tmp_path, capsys):
    """Catches a pass because there was nothing to compare with."""
    code, _ = _run(
        tmp_path, FakeAgents(ANSWERS), "--baseline", str(tmp_path / "no.json"),
        "--max-kind-drop", "0.02",
    )  # fmt: skip
    assert code == 2
    assert "need a measured report to compare with" in capsys.readouterr().err

    before = Path(_earlier(tmp_path, ANSWERS))
    other = json.loads(before.read_text(encoding="utf-8"))
    other["agents"]["filesystem"]["all"]["questions"] = 148
    before.write_text(json.dumps(other), encoding="utf-8")
    code, _ = _run(
        tmp_path, FakeAgents(ANSWERS), "--baseline", str(before), "--max-kind-drop", "0.02"
    )
    assert code == 1
    assert "VERDICT filesystem: FAIL: not comparable" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("options", "why"),
    [
        (("--fetch-k", "30"), "another fetch_k"),
        (("--follow-up-mode", "standalone"), "another follow_up_mode"),
    ],
)
def test_a_verdict_needs_the_same_settings(tmp_path, capsys, options, why):
    """Catches a gain that comes from more hits, or from better worded questions."""
    before = _earlier(tmp_path, ANSWERS)
    code, _ = _run(
        tmp_path, FakeAgents(ANSWERS), "--baseline", before, "--max-kind-drop", "0.02", *options
    )
    assert code == 1
    out = capsys.readouterr().out
    assert f"VERDICT filesystem: FAIL: not comparable: the earlier run had {why}" in out


def test_a_verdict_needs_the_same_questions(tmp_path, capsys):
    """Catches a set with as many questions, but not the same ones."""
    before = Path(_earlier(tmp_path, ANSWERS))
    before.write_text(before.read_text(encoding="utf-8").replace('"plain"', '"old"'), "utf-8")
    code, _ = _run(
        tmp_path, FakeAgents(ANSWERS), "--baseline", str(before), "--max-kind-drop", "0.02"
    )
    assert code == 1
    assert "FAIL: not comparable: other or unscored questions" in capsys.readouterr().out


# --- Search times (#537) -----------------------------------------------------------------------


def test_search_times_are_nearest_rank_and_keep_the_first():
    rounds = [
        [
            er.QuestionResult(str(n), "jira", ["general"], "scored", search_s=float(seconds))
            for n, seconds in enumerate(order)
        ]
        for order in ([20, *range(1, 11)], range(11, 20))
    ]
    rounds[1].append(er.QuestionResult("x", "jira", ["general"], "error", "HTTP 500"))
    assert er.search_times(rounds) == {
        "jira": {
            "searches": 20, "failed": 1, "first_s": 20.0,
            "p50_s": 10.0, "p95_s": 19.0, "max_s": 20.0,
        }
    }  # fmt: skip


def test_rounds_add_search_times_but_no_scores(tmp_path, capsys):
    class Slow(FakeAgents):
        def __call__(self, url: str, payload: dict[str, Any], timeout: float) -> er.HttpResult:
            if len(self.requests) == 2:  # the first search of the second round
                time.sleep(0.2)
            return super().__call__(url, payload, timeout)

    agents = Slow(ANSWERS)
    options = ("--rounds", "3", "--label", "cold")
    code, report = _run(tmp_path, agents, *options, "--max-search-seconds", "5")
    assert code == 0
    assert len(agents.requests) == 6
    assert report["label"] == "cold"
    assert report["agents"]["filesystem"]["all"]["questions"] == 2
    times = report["search_times"]["filesystem"]
    assert (times["searches"], times["failed"]) == (6, 0)
    assert times["max_s"] >= 0.2 > times["p50_s"]
    out = capsys.readouterr().out
    assert "| Agent | Searches | Failed | First s | Median s | p95 s | Slowest s |" in out
    assert "VERDICT filesystem: PASS: slowest search" in out

    code, _ = _run(tmp_path, Slow(ANSWERS), *options, "--max-search-seconds", "0.1")
    assert code == 1
    assert "VERDICT filesystem: FAIL: slowest search" in capsys.readouterr().out


def test_an_agent_that_is_down_fails_the_search_time(tmp_path, capsys):
    """Catches a missing verdict line, which reads as if nothing was wrong (#537)."""

    def down(url: str, payload: dict[str, Any], timeout: float) -> er.HttpResult:
        raise er.AgentDown("connection refused")

    code, _ = _run(tmp_path, down, "--max-search-seconds", "30")
    assert code == 1
    assert "VERDICT filesystem: FAIL: not one search was answered" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("options", "message"),
    [
        (("--rounds", "0"), "--rounds must be between"),
        (("--rounds", "101"), "--rounds must be between"),
        (("--rounds", "2", "--follow-up-mode", "rewritten"), "--rounds does not go with"),
        (("--label", "two words"), "--label takes a short name"),
    ],
)
def test_the_options_of_the_search_times_are_checked(tmp_path, capsys, options, message):
    agents = FakeAgents(ANSWERS)
    code, _ = _run(tmp_path, agents, *options)
    assert code == 2
    assert message in capsys.readouterr().err
    assert agents.requests == []


def test_a_report_never_names_a_document_outside_the_judgments(tmp_path, capsys):
    real = {**ANSWERS, "Where is A? 4711": [_fs_hit("Private/Salary review.md"), _fs_hit("a.md")]}
    code, report = _run(tmp_path, FakeAgents(real))
    assert code == 0
    assert report["questions"][0]["top_documents"] == ["other:1", "a.md"]
    assert report["questions"][0]["outside_corpus"] == 1
    out = capsys.readouterr()
    for text in (out.out, out.err, json.dumps(report)):
        assert "Salary" not in text
        assert "/srv/" not in text


def test_a_baseline_is_not_written_when_a_hit_lies_outside_the_corpus(tmp_path, capsys):
    baseline = tmp_path / "p.json"
    real = {**ANSWERS, "What is the size of B?": [_fs_hit("b.md"), _fs_hit("Private/x.md")]}
    code, _ = _run(
        tmp_path,
        FakeAgents(real),
        "--follow-up-mode", "standalone", "--baseline", str(baseline), "--write-baseline",
    )  # fmt: skip
    assert code == 1
    assert not baseline.exists()
    err = capsys.readouterr().err
    assert "outside the synthetic corpus (filesystem)" in err
    assert "Private" not in err


def test_a_baseline_holds_no_endpoint(tmp_path):
    baseline = tmp_path / "p.json"
    code, _ = _run(tmp_path, FakeAgents(ANSWERS), "--baseline", str(baseline), "--write-baseline")
    assert code == 0
    written = baseline.read_text(encoding="utf-8")
    assert "endpoints" not in json.loads(written)
    assert "127.0.0.1" not in written


def test_every_agent_needs_an_explicit_endpoint(tmp_path, capsys, monkeypatch):
    # The agent's own configuration may point at the instance with real data: never used.
    def config_read(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("the agent configuration was read")

    import agent_discovery

    monkeypatch.setattr(agent_discovery, "load_agent_config", config_read)
    agents = FakeAgents(ANSWERS)
    code = er.main(["--sets", str(_write_set(tmp_path)), "--profile", "p"], transport=agents)
    assert code == 2
    assert "no endpoint for filesystem: pass --endpoint filesystem=URL" in capsys.readouterr().err
    assert agents.requests == []


def test_a_baseline_is_not_written_from_an_incomplete_run(tmp_path):
    baseline = tmp_path / "p.json"
    code, _ = _run(
        tmp_path, FakeAgents(ANSWERS, status=503), "--baseline", str(baseline), "--write-baseline"
    )
    assert code == 1
    assert not baseline.exists()


# --- Settings ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("args", "message"),
    [
        (["--endpoint", "filesystem=http://192.0.2.10:7777"], "not a loopback host"),
        (["--endpoint", "filesystem=ftp://127.0.0.1"], "http(s) URL"),
        (["--endpoint", "mail=http://127.0.0.1:1"], "AGENT=URL"),
        (["--fetch-k", "51"], "between 1 and 50"),
        (["--fetch-k", "5"], "at least 10"),
        (["--profile", ""], "name the profile"),
    ],
)
def test_bad_settings_exit_2(tmp_path, capsys, monkeypatch, args, message):
    monkeypatch.delenv(er.PROFILE_ENV, raising=False)
    base = ["--sets", str(_write_set(tmp_path)), "--endpoint", "filesystem=http://127.0.0.1:1"]
    if "--profile" not in args:
        base += ["--profile", "p"]
    agents = FakeAgents(ANSWERS)
    assert er.main([*base, *args], transport=agents) == 2
    assert message in capsys.readouterr().err
    assert agents.requests == []


def test_a_remote_agent_is_allowed_on_request(tmp_path):
    agents = FakeAgents(ANSWERS)
    code, _ = _run(
        tmp_path, agents, "--endpoint", "filesystem=http://192.0.2.10:7777", "--allow-remote"
    )
    assert code == 0
    assert agents.requests[0][0] == "http://192.0.2.10:7777/v1/search"


def test_the_urllib_transport_posts_json_to_a_loopback_agent(monkeypatch):
    """The real transport against a stdlib server on 127.0.0.1; a proxy setting is ignored."""
    import threading
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

    seen: list[dict[str, Any]] = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length") or 0)
            seen.append({"path": self.path, "body": json.loads(self.rfile.read(length))})
            raw = json.dumps({"hits": [_fs_hit("a.md")]}).encode("utf-8")
            self.send_response(200 if self.path == "/v1/search" else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    monkeypatch.setenv("HTTP_PROXY", "http://192.0.2.1:9")  # would fail if it were used
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        hits = er.fetch_hits(url, "q", fetch_k=20, timeout=5, transport=er.urllib_transport)
        assert [h["extra"]["relpath"] for h in hits] == ["a.md"]
        assert seen == [{"path": "/v1/search", "body": {"query": "q", "top_k": 20}}]
        with pytest.raises(er.AgentError, match="HTTP 404"):
            er.fetch_hits(url + "/x", "q", fetch_k=20, timeout=5, transport=er.urllib_transport)
    finally:
        server.shutdown()
        server.server_close()
    with pytest.raises(er.AgentDown):
        er.fetch_hits(url, "q", fetch_k=20, timeout=5, transport=er.urllib_transport)
