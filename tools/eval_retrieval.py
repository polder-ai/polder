#!/usr/bin/env python3
"""Retrieval evaluation per agent: Recall@5, Recall@10, MRR and nDCG@10, per question kind.

Asks every question of the evaluation sets under ``eval/retrieval/<agent>/questions.yaml`` to
the LIVE ``POST /v1/search`` of that agent (retrieval only, no language model), turns the hits into
a ranked list of documents, and scores it against the graded judgments of the question with
``tools/eval_metrics.py``. The agents must have indexed the synthetic corpus of the set first;
``docs/operations/evaluation.md`` gives the commands.

Measures, per question and averaged per agent and per question kind:

    recall@5, recall@10   share of the relevant documents among the first 5 / 10 documents
    mrr                   reciprocal rank of the first relevant document within the first 10
    ndcg@10               graded: gain 2**grade - 1, discount log2(rank + 1)
    span@5                multi-chunk questions only: every anchor phrase of the question
                          appears in the text of the first 5 hits (chunks), so a model that
                          gets those hits sees the whole answer

Hits are chunks. A document counts once, at the rank of its best chunk.

Question kinds (a question can have several): ``general``, ``exact-term`` (codes, names,
numbers), ``follow-up`` (has an earlier turn), ``multi-chunk`` (the answer spans two chunks),
``period`` (names a period), ``file-type`` (names a file type). A follow-up question is sent as
the user typed it (``--follow-up-mode as-asked``, what retrieval sees without rewriting), after
its earlier turns (``concat``), as its hand-written standalone form (``standalone``, the
upper bound of query rewriting), or as the local model rewrites it (``rewritten``, #433): fusion's
``POST /rewrite`` at ``--fusion-url`` gets the last two earlier questions, with empty answers since
the sets have none. Like the gateway, that mode searches the question as typed when the model gives
no usable query within ``--rewrite-timeout-ms``; the report counts how often.

The JSON report doubles as the baseline format: ``--write-baseline`` stores it as
``eval/retrieval/baselines/<profile>.json``, and every later run on that profile prints the
change against it. A placeholder baseline says ``"status": "not measured yet"``.

Two verdicts compare a run with an earlier report (``--baseline``) per agent. The settings and
the questions must be the same, or the verdict is FAIL.
``--max-kind-drop 0.02`` fails when Recall@10 of any question kind fell more than 0.02 (#297, #462),
and ``--expect-gain exact-term`` also wants Recall@10 or MRR of that kind to rise and neither to
fall (#478); it names how many questions of that kind there are, and needs two or more.

The report also has the time of the searches per agent: the first one of the run, the median, the
p95 and the slowest (#537). ``--rounds N`` asks the set N times for steadier times; the scores
come from the first round. ``--label`` names the state of the system, such as ``cold`` for a run
right after a start, and ``--max-search-seconds`` fails the run when a search took longer.

Privacy: question texts and hit texts are never printed or written. The report names questions
by id, judged documents by their id in the synthetic corpus, and every other document only by
its rank (``other:3``): an agent that also indexed real files never puts a real path or title in
a report. ``--write-baseline`` refuses a run in which any hit lies outside the corpus (the agent
indexed more than the corpus), and the report holds no endpoint. Every agent needs an explicit
``--endpoint``: the agent's own configuration may point at the instance with real data. Agents
must be on a loopback host unless ``--allow-remote``; requests never go through a proxy.

Two sets ship: ``--set small`` (default, ``eval/retrieval/``) is the fast regression alarm,
``--set large`` (``eval/retrieval/large/``) the measurement set for retrieval changes. The large
set's corpus is generated, not committed: ``eval/retrieval/large/generate_corpus.py`` writes it,
and the set's ``filesystem/manifest.json`` lists its document ids.

Usage (from the repository root)::

    uv run python tools/eval_retrieval.py --check-only
    uv run python tools/eval_retrieval.py --set large --check-only
    uv run python tools/eval_retrieval.py --profile apple-silicon-16gb --agent filesystem \\
        --endpoint filesystem=http://127.0.0.1:17777 --json retrieval.json

Exit codes: 0 when every question was scored (and no measure dropped more than ``--max-drop``
below the baseline, and every verdict asked for is PASS), 1 otherwise, 2 when a set is unusable or a
setting is wrong.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

import eval_metrics as metrics

AGENTS: tuple[str, ...] = ("filesystem", "jira", "confluence")
KINDS: tuple[str, ...] = (
    "general",
    "exact-term",
    "follow-up",
    "multi-chunk",
    "period",
    "file-type",
)
REWRITTEN = "rewritten"
FOLLOW_UP_MODES: tuple[str, ...] = ("as-asked", "concat", "standalone", REWRITTEN)
MEASURES: tuple[str, ...] = ("recall@5", "recall@10", "mrr", "ndcg@10")
MAX_GRADE = 3
REPORT_FORMAT = 1
STATUS_MEASURED = "measured"
STATUS_NOT_MEASURED = "not measured yet"

#: Default number of hits (chunks) to fetch: enough for ten distinct documents in most cases.
#: The agent contract accepts at most 50.
DEFAULT_FETCH_K = 20
MAX_FETCH_K = 50
DEFAULT_TIMEOUT_S = 120.0
#: The follow-up rewrite (#433), as the gateway asks for it and checks it
#: (apps/api/src/fusion/followup-rewrite.service.ts).
DEFAULT_REWRITE_TIMEOUT_MS = 1000
REWRITE_TIMEOUT_RANGE_MS = (100, 10_000)
REWRITE_MAX_TURNS = 2
REWRITE_QUESTION_CHARS = 500
REWRITE_QUERY_MAX_CHARS = 256
#: Seconds on top of the rewrite's own timeout before the request itself is given up.
REWRITE_GRACE_S = 5.0
_NOT_A_QUERY = re.compile(r"[<>{}\[\]`|\\]|://|^\s*(?:system|assistant|user)\s*:", re.IGNORECASE)
#: Rounds of --rounds, so a typo cannot keep a machine busy for days.
MAX_ROUNDS = 100
#: The state a run was measured in, for a report (--label).
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9._=+-]{0,63}")
#: The verdicts read these; a change smaller than _EVEN is rounding, not a change.
VERDICT_MEASURE = "recall@10"
GAIN_MEASURES: tuple[str, ...] = (VERDICT_MEASURE, "mrr")
_EVEN = 1e-9
#: --expect-gain: one question that got lucky is no gain.
MIN_GAIN_QUESTIONS = 2
RECALL_KS = (5, 10)
MRR_K = 10
NDCG_K = 10
SPAN_K = 5

SET_FILE = "questions.yaml"
BASELINES_DIR = "baselines"
#: A filesystem set whose corpus is generated lists its document ids here instead of a corpus/.
MANIFEST_FILE = "manifest.json"
#: Named sets, relative to the repository root: the small set is the fast regression alarm, the
#: large one (#470) the measurement set for retrieval changes.
NAMED_SETS: dict[str, tuple[str, ...]] = {
    "small": ("eval", "retrieval"),
    "large": ("eval", "retrieval", "large"),
}
PROFILE_ENV = "POLDER_PROFILE"


class SetupError(Exception):
    """A set, a setting, or a baseline is unusable."""


class AgentDown(Exception):
    """The agent cannot be reached at all."""


class AgentError(Exception):
    """The agent answered, but not usably."""


# --- Question sets ---------------------------------------------------------------------------


@dataclass
class Question:
    """One judged question of an agent's set."""

    id: str
    agent: str
    question: str
    relevant: dict[str, int]
    kinds: list[str] = field(default_factory=lambda: ["general"])
    history: list[str] = field(default_factory=list)
    standalone: str = ""
    span: list[str] = field(default_factory=list)

    def query(self, mode: str) -> str:
        """The text sent to ``/v1/search`` for this question under a follow-up mode.

        ``rewritten`` needs the model: see :class:`Rewriter`.
        """
        if mode == REWRITTEN and self.history:
            raise ValueError("a rewritten question comes from the Rewriter")
        if not self.history or mode == "as-asked":
            return self.question
        if mode == "concat":
            return " ".join([*self.history, self.question])
        return self.standalone


def _strings(value: Any, what: str, origin: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise SetupError(f"{origin}: {what} must be a text or a list of texts")
    return [v.strip() for v in value]


def parse_set(data: Any, origin: str) -> list[Question]:
    """Validate a loaded ``questions.yaml``: ``agent:`` plus a ``questions:`` list."""
    if not isinstance(data, dict):
        raise SetupError(f"{origin}: the top level must be a mapping")
    agent = str(data.get("agent") or "").strip()
    if agent not in AGENTS:
        raise SetupError(f"{origin}: agent must be one of {', '.join(AGENTS)}, got {agent!r}")
    entries = data.get("questions")
    if not isinstance(entries, list) or not entries:
        raise SetupError(f"{origin}: needs a non-empty 'questions:' list")
    questions: list[Question] = []
    seen: set[str] = set()
    for i, raw in enumerate(entries, start=1):
        if not isinstance(raw, dict):
            raise SetupError(f"{origin}: question #{i} is not a mapping")
        qid = str(raw.get("id") or "").strip()
        text = str(raw.get("question") or "").strip()
        if not qid or not text:
            raise SetupError(f"{origin}: question #{i} needs an 'id' and a 'question'")
        where = f"{origin}: '{qid}'"
        if qid in seen:
            raise SetupError(f"{origin}: duplicate id '{qid}'")
        seen.add(qid)

        kinds = _strings(raw.get("kinds"), "kinds", where) or ["general"]
        unknown = [k for k in kinds if k not in KINDS]
        if unknown:
            raise SetupError(f"{where}: unknown kind(s) {unknown}; choose from {', '.join(KINDS)}")
        if "general" in kinds and len(kinds) > 1:
            raise SetupError(f"{where}: 'general' cannot be combined with another kind")

        relevant_raw = raw.get("relevant")
        if not isinstance(relevant_raw, dict) or not relevant_raw:
            raise SetupError(f"{where}: 'relevant' must map document ids to grades")
        relevant: dict[str, int] = {}
        for doc, grade in relevant_raw.items():
            if not isinstance(grade, int) or isinstance(grade, bool) or not 1 <= grade <= MAX_GRADE:
                raise SetupError(f"{where}: grade of '{doc}' must be 1, 2 or 3")
            relevant[str(doc).strip()] = grade

        history = _strings(raw.get("history"), "history", where)
        standalone = str(raw.get("standalone") or "").strip()
        if ("follow-up" in kinds) != bool(history):
            raise SetupError(f"{where}: a follow-up question needs 'history', and only it has one")
        if "follow-up" in kinds and not standalone:
            raise SetupError(f"{where}: a follow-up question needs its 'standalone' form")
        if standalone and "follow-up" not in kinds:
            raise SetupError(f"{where}: only a follow-up question has a 'standalone' form")

        span = _strings(raw.get("span"), "span", where)
        if ("multi-chunk" in kinds) != bool(span):
            raise SetupError(f"{where}: a multi-chunk question needs 'span', and only it has one")
        if span and len(span) < 2:
            raise SetupError(f"{where}: 'span' needs at least two anchor phrases")

        questions.append(Question(qid, agent, text, relevant, kinds, history, standalone, span))
    return questions


def load_set(path: Path) -> list[Question]:
    """Read and validate one ``questions.yaml``."""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise SetupError(f"question set unreadable ({path}): {exc}") from exc
    except yaml.YAMLError as exc:
        raise SetupError(f"{path}: invalid YAML: {exc}") from exc
    return parse_set(data, str(path))


def available_agents(set_dir: Path) -> list[str]:
    """Agents with a ``questions.yaml`` under the set directory, in :data:`AGENTS` order."""
    return [a for a in AGENTS if (set_dir / a / SET_FILE).is_file()]


def corpus_ids(set_dir: Path, agent: str) -> set[str]:
    """The document ids of an agent's synthetic corpus, as a question judges them.

    filesystem: the ids in ``filesystem/manifest.json`` when the set has one (a generated
    corpus), else the paths below ``filesystem/corpus`` (``/`` separated); jira: issue keys of
    ``jira/issues.yaml``; confluence: page ids of ``confluence/pages.yaml``.
    """
    base = set_dir / agent
    if agent == "filesystem":
        if (base / MANIFEST_FILE).is_file():
            return manifest_ids(base / MANIFEST_FILE)
        root = base / "corpus"
        return {p.relative_to(root).as_posix() for p in root.rglob("*") if p.is_file()}
    name, key = ("issues.yaml", "key") if agent == "jira" else ("pages.yaml", "id")
    try:
        data = yaml.safe_load((base / name).read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise SetupError(f"{base / name}: unreadable: {exc}") from exc
    entries = data.get("issues" if agent == "jira" else "pages") if isinstance(data, dict) else []
    return {str(e.get(key)) for e in entries or [] if isinstance(e, dict) and e.get(key)}


def manifest_ids(path: Path) -> set[str]:
    """The document ids of a generated corpus: ``documents[].id`` of its manifest."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SetupError(f"{path}: unreadable: {exc}") from exc
    entries = data.get("documents") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        raise SetupError(f"{path}: needs a 'documents' list")
    ids = {str(e.get("id")) for e in entries if isinstance(e, dict) and e.get("id")}
    if not ids:
        raise SetupError(f"{path}: lists no document ids")
    return ids


def check_set(set_dir: Path, agent: str, questions: Sequence[Question]) -> list[str]:
    """Problems that make a set useless offline: judged documents missing from the corpus."""
    known = corpus_ids(set_dir, agent)
    problems = []
    for q in questions:
        problems += [
            f"{agent}/{q.id}: '{doc}' is not in the {agent} corpus"
            for doc in q.relevant
            if doc not in known
        ]
    return problems


# --- Hits to documents -----------------------------------------------------------------------


def _norm(text: str) -> str:
    return urllib.parse.unquote(str(text)).replace("\\", "/").strip().casefold()


def _fold(text: str) -> str:
    return " ".join(str(text).split()).casefold()


def _hit_value(hit: Mapping[str, Any], part: str, key: str) -> str:
    """A text of a contract v1 hit: ``part`` is ``document`` or the agent's own ``extra``."""
    values = hit.get(part)
    return str(values.get(key) or "").strip() if isinstance(values, Mapping) else ""


def _hit_paths(hit: Mapping[str, Any]) -> list[str]:
    """What names the file of a filesystem hit: its path below the root, its path, its link."""
    return [
        _hit_value(hit, "extra", "relpath"),
        _hit_value(hit, "document", "path"),
        _hit_value(hit, "document", "source_url"),
    ]


def hit_identity(agent: str, hit: Mapping[str, Any]) -> str:
    """The document a hit comes from, as the agent names it ("" when it names none)."""
    if agent == "jira":
        return _hit_value(hit, "extra", "issue_key")
    if agent == "confluence":
        return _hit_value(hit, "extra", "page_id") or _hit_value(hit, "document", "title")
    return next((path for path in _hit_paths(hit) if path), "")


def hit_matches(agent: str, hit: Mapping[str, Any], doc: str) -> bool:
    """Whether a hit comes from the judged document ``doc``.

    filesystem: ``doc`` equals the hit's path or is a suffix of whole segments of it
    (``/`` and ``\\`` alike, case-insensitive); jira: the issue key, case-insensitive;
    confluence: the exact page id, or the title case-insensitive.
    """
    want = _norm(doc).strip("/")
    if not want:
        return False
    if agent == "jira":
        return _norm(_hit_value(hit, "extra", "issue_key")) == want
    if agent == "confluence":
        return _hit_value(hit, "extra", "page_id") == doc.strip() or (
            _norm(_hit_value(hit, "document", "title")) == want
        )
    relpath, path, url = _hit_paths(hit)
    haves = (_norm(relpath), _norm(path), _norm(urllib.parse.urlparse(url).path))
    return any(have and (have == want or have.endswith("/" + want)) for have in haves)


def rank_documents(
    agent: str, hits: Sequence[Mapping[str, Any]], judged: Sequence[str]
) -> list[str]:
    """Hits in rank order as document ids: the judged id when a hit matches one.

    A document counts once, at the rank of its best hit. An unjudged document is named by its
    rank only (``other:<rank>``, 1-based): its path or title never reaches a report, and the
    prefix can never collide with a judged id.
    """
    keys = []
    for i, hit in enumerate(hits):
        doc = next((d for d in judged if hit_matches(agent, hit, d)), None)
        keys.append(doc if doc is not None else f"\0{hit_identity(agent, hit) or i}")
    ranking = metrics.dedupe(keys)
    return [f"other:{rank}" if key.startswith("\0") else key for rank, key in enumerate(ranking, 1)]


def outside_corpus(agent: str, hits: Sequence[Mapping[str, Any]], corpus: set[str]) -> int:
    """How many hits match no document of the agent's synthetic corpus."""
    return sum(1 for hit in hits if not any(hit_matches(agent, hit, doc) for doc in corpus))


def span_complete(hits: Sequence[Mapping[str, Any]], anchors: Sequence[str], k: int) -> bool:
    """Every anchor phrase appears in the text of the first ``k`` hits."""
    text = " ".join(_fold(hit.get("text") or "") for hit in hits[:k])
    return all(_fold(a) in text for a in anchors)


# --- Scoring ---------------------------------------------------------------------------------


@dataclass
class QuestionResult:
    """The outcome of one question. Texts are never stored, only ids and numbers."""

    id: str
    agent: str
    kinds: list[str]
    status: str  # scored | error | unreachable
    reason: str = ""
    scores: dict[str, float] = field(default_factory=dict)
    span_complete: bool | None = None
    relevant_ranks: dict[str, int | None] = field(default_factory=dict)
    top_documents: list[str] = field(default_factory=list)
    hits: int = 0
    #: Hits from no document of the corpus; None when the corpus was not given.
    outside_corpus: int | None = None
    #: How long the agent took to answer; None when it did not answer usably.
    search_s: float | None = None


def score_question(
    question: Question, hits: Sequence[Mapping[str, Any]], corpus: set[str] | None = None
) -> QuestionResult:
    """Score the hits of one question against its judgments (and count those outside ``corpus``)."""
    ranking = rank_documents(question.agent, hits, list(question.relevant))
    scores = {
        **{f"recall@{k}": metrics.recall_at_k(ranking, question.relevant, k) for k in RECALL_KS},
        "mrr": metrics.reciprocal_rank(ranking, question.relevant, MRR_K),
        f"ndcg@{NDCG_K}": metrics.ndcg_at_k(ranking, question.relevant, NDCG_K),
    }
    ranks = {doc: (ranking.index(doc) + 1 if doc in ranking else None) for doc in question.relevant}
    return QuestionResult(
        id=question.id,
        agent=question.agent,
        kinds=list(question.kinds),
        status="scored",
        scores=scores,
        span_complete=span_complete(hits, question.span, SPAN_K) if question.span else None,
        relevant_ranks=ranks,
        top_documents=ranking[:NDCG_K],
        hits=len(hits),
        outside_corpus=None if corpus is None else outside_corpus(question.agent, hits, corpus),
    )


def aggregate(results: Sequence[QuestionResult]) -> dict[str, Any]:
    """Means of the measures over the scored results, plus counts."""
    scored = [r for r in results if r.status == "scored"]
    spans = [r.span_complete for r in scored if r.span_complete is not None]
    out: dict[str, Any] = {
        "questions": len(results),
        "scored": len(scored),
        "not_scored": len(results) - len(scored),
    }
    for name in MEASURES:
        out[name] = metrics.mean(r.scores[name] for r in scored)
    out["span@5"] = metrics.mean(1.0 if s else 0.0 for s in spans)
    return out


def summarize(results: Sequence[QuestionResult]) -> dict[str, Any]:
    """Per agent: ``all`` plus one entry per question kind that occurs."""
    agents: dict[str, Any] = {}
    for agent in AGENTS:
        mine = [r for r in results if r.agent == agent]
        if not mine:
            continue
        kinds = {k: aggregate([r for r in mine if k in r.kinds]) for k in KINDS}
        agents[agent] = {
            "all": aggregate(mine),
            "kinds": {k: v for k, v in kinds.items() if v["questions"]},
        }
    return agents


# --- Agents over HTTP ------------------------------------------------------------------------


@dataclass
class HttpResult:
    """What one HTTP call returned."""

    status: int | None
    body: Any = None
    error: str | None = None


Transport = Callable[[str, dict[str, Any], float], HttpResult]


def urllib_transport(url: str, payload: dict[str, Any], timeout: float) -> HttpResult:
    """POST JSON without any proxy (queries stay on this machine); never raises."""
    from polder_sdk.net import direct_opener

    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    try:
        with direct_opener().open(request, timeout=timeout) as response:
            raw, status = response.read(), response.status
    except urllib.error.HTTPError as exc:
        with exc:
            raw, status = exc.read(), exc.code
    except (urllib.error.URLError, OSError) as exc:
        return HttpResult(None, error=f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}")
    try:
        body = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        body = None
    return HttpResult(status, body)


def fetch_hits(
    endpoint: str, query: str, *, fetch_k: int, timeout: float, transport: Transport
) -> list[dict[str, Any]]:
    """``POST /v1/search`` on one agent; the ranked hits."""
    payload = {"query": query, "top_k": fetch_k}
    http = transport(endpoint.rstrip("/") + "/v1/search", payload, timeout)
    if http.status is None:
        raise AgentDown(http.error or "no response")
    if not 200 <= http.status < 300:
        raise AgentError(f"HTTP {http.status}")
    hits = http.body.get("hits") if isinstance(http.body, dict) else None
    if not isinstance(hits, list):
        raise AgentError("no 'hits' list in the response")
    return [h for h in hits if isinstance(h, dict)]


def usable_query(raw: Any) -> str | None:
    """The model's query as the gateway would search it, or None when it would not use it."""
    query = " ".join(raw.split()) if isinstance(raw, str) else ""
    if len(query) < 2 or _NOT_A_QUERY.search(query):
        return None
    if len(query) > REWRITE_QUERY_MAX_CHARS:
        head = query[:REWRITE_QUERY_MAX_CHARS]
        query = head[: head.rfind(" ")] if " " in head[1:] else head
    return query


#: What :meth:`Rewriter.warm_up` asks; in no set, and never searched.
WARM_UP_QUESTION = Question(
    id="warm-up",
    agent="",
    question="And who waters them?",
    relevant={},
    history=["Where are the plants of the example office?"],
)


@dataclass
class Rewriter:
    """Asks fusion's ``POST /rewrite`` for the search query of a follow-up question (#433)."""

    endpoint: str
    timeout_ms: int
    transport: Transport
    #: Outcome of every question asked: whether its query was used, and the seconds it took.
    used: list[bool] = field(default_factory=list)
    waits: list[float] = field(default_factory=list)

    def _ask(self, question: Question, timeout_ms: int) -> HttpResult:
        turns = [
            {"question": earlier[:REWRITE_QUESTION_CHARS], "answer": ""}
            for earlier in question.history[-REWRITE_MAX_TURNS:]
        ]
        payload = {"question": question.question, "turns": turns, "timeoutMs": timeout_ms}
        return self.transport(
            self.endpoint + "/rewrite", payload, timeout_ms / 1000 + REWRITE_GRACE_S
        )

    def warm_up(self) -> None:
        """One discarded request, so the first measured one does not read the whole prompt.

        It sends a question of its own: one of the set would be in the prompt cache of the server
        when its turn comes, and measure too fast. Raises SetupError when nothing answers: the run
        would only measure the typed questions.
        """
        http = self._ask(WARM_UP_QUESTION, REWRITE_TIMEOUT_RANGE_MS[1])
        if http.status is None:
            raise SetupError(f"fusion does not answer: {http.error or 'no response'}")

    def query(self, question: Question) -> str:
        """The rewritten question, or the question as typed when there is no usable rewrite.

        A rewrite that took longer than ``timeout_ms`` is not used: the gateway stops waiting then
        and searches the question as typed.
        """
        started = time.perf_counter()
        http = self._ask(question, self.timeout_ms)
        waited = time.perf_counter() - started
        self.waits.append(waited)
        body = http.body if http.status == 200 and isinstance(http.body, dict) else {}
        query = usable_query(body.get("query")) if waited * 1000 <= self.timeout_ms else None
        self.used.append(query is not None)
        return query or question.question

    def report(self) -> dict[str, Any]:
        """Counts and waits for the report; never a question or a query."""
        ranked = sorted(self.waits)

        def wait_ms(share: float) -> int | None:
            if not ranked:
                return None
            return round(ranked[max(1, math.ceil(share * len(ranked))) - 1] * 1000)

        return {
            "timeout_ms": self.timeout_ms,
            "questions": len(self.used),
            "rewritten": sum(self.used),
            "as_typed": len(self.used) - sum(self.used),
            "wait_p50_ms": wait_ms(0.5),
            "wait_p95_ms": wait_ms(0.95),
        }


def run_eval(
    questions: Sequence[Question],
    endpoints: Mapping[str, str],
    *,
    fetch_k: int,
    follow_up_mode: str,
    timeout: float,
    transport: Transport = urllib_transport,
    progress: Callable[[str], None] | None = None,
    corpus: Mapping[str, set[str]] | None = None,
    rewriter: Rewriter | None = None,
) -> list[QuestionResult]:
    """Ask every question once. An agent that is down is not asked again.

    ``corpus``: the document ids of each agent's corpus, to count the hits outside it.
    ``rewriter``: gives the query of a follow-up question under the mode ``rewritten``.
    """
    results: list[QuestionResult] = []
    down: set[str] = set()
    for q in questions:
        if q.agent in down:
            result = QuestionResult(q.id, q.agent, list(q.kinds), "unreachable", "agent down")
        else:
            try:
                query = rewriter.query(q) if rewriter and q.history else q.query(follow_up_mode)
                started = time.perf_counter()
                hits = fetch_hits(
                    endpoints[q.agent],
                    query,
                    fetch_k=fetch_k,
                    timeout=timeout,
                    transport=transport,
                )
                waited = time.perf_counter() - started
                result = score_question(
                    q, hits, None if corpus is None else corpus.get(q.agent, set())
                )
                result.search_s = round(waited, 4)
            except AgentDown as exc:
                down.add(q.agent)
                result = QuestionResult(q.id, q.agent, list(q.kinds), "unreachable", str(exc))
            except AgentError as exc:
                result = QuestionResult(q.id, q.agent, list(q.kinds), "error", str(exc))
        results.append(result)
        if progress is not None:
            detail = (
                f"ndcg@10 {result.scores['ndcg@10']:.2f}"
                if result.status == "scored"
                else f"{result.status}: {result.reason}"
            )
            progress(f"{q.agent} {q.id}: {detail}")
    return results


def search_times(rounds: Sequence[Sequence[QuestionResult]]) -> dict[str, dict[str, Any]]:
    """Seconds per search of each agent over all rounds; p95 is the nearest rank (#537)."""
    out: dict[str, dict[str, Any]] = {}
    for agent in AGENTS:
        results = [r for one in rounds for r in one if r.agent == agent]
        times = [r.search_s for r in results if r.search_s is not None]
        if not times:
            continue
        ranked = sorted(times)
        out[agent] = {
            "searches": len(times),
            "failed": len(results) - len(times),
            "first_s": times[0],
            "p50_s": ranked[math.ceil(0.5 * len(ranked)) - 1],
            "p95_s": ranked[math.ceil(0.95 * len(ranked)) - 1],
            "max_s": ranked[-1],
        }
    return out


# --- Report and baseline ---------------------------------------------------------------------


def build_report(
    results: Sequence[QuestionResult],
    *,
    profile: str,
    fetch_k: int,
    follow_up_mode: str,
    rewriter: Rewriter | None = None,
    label: str = "",
    more_rounds: Sequence[Sequence[QuestionResult]] = (),
) -> dict[str, Any]:
    """The JSON report; the same shape is the baseline format. It names no endpoint.

    ``rewrite`` is there only for a run with a ``rewriter``. ``more_rounds`` count for the search
    times only.
    """
    return {
        "format": REPORT_FORMAT,
        "profile": profile,
        "status": STATUS_MEASURED,
        "measured_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "settings": {
            "fetch_k": fetch_k,
            "follow_up_mode": follow_up_mode,
            "recall_k": list(RECALL_KS),
            "mrr_k": MRR_K,
            "ndcg_k": NDCG_K,
            "span_k": SPAN_K,
        },
        **({} if rewriter is None else {"rewrite": rewriter.report()}),
        **({"label": label} if label else {}),
        "agents": summarize(results),
        "search_times": search_times([results, *more_rounds]),
        "questions": [asdict(r) for r in results],
    }


def placeholder_baseline(profile: str) -> dict[str, Any]:
    """A baseline for a profile nobody has measured yet."""
    return {
        "format": REPORT_FORMAT,
        "profile": profile,
        "status": STATUS_NOT_MEASURED,
        "measured_at": None,
        "settings": None,
        "agents": {},
    }


def load_baseline(path: Path) -> dict[str, Any] | None:
    """A baseline file, or None when there is none for the profile."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise SetupError(f"baseline unreadable ({path}): {exc}") from exc
    if not isinstance(data, dict) or data.get("format") != REPORT_FORMAT:
        raise SetupError(f"{path}: not a baseline of format {REPORT_FORMAT}")
    return data


def compare(report: Mapping[str, Any], baseline: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Per agent, kind and measure: the value now, in the baseline, and the change."""
    rows = []
    for agent, now in report["agents"].items():
        base = (baseline.get("agents") or {}).get(agent)
        if not isinstance(base, dict):
            continue
        groups = [("all", now["all"], base.get("all") or {})]
        groups += [
            (kind, value, (base.get("kinds") or {}).get(kind) or {})
            for kind, value in now["kinds"].items()
        ]
        for kind, now_group, base_group in groups:
            for name in (*MEASURES, "span@5"):
                a, b = now_group.get(name), base_group.get(name)
                if a is None or b is None:
                    continue
                row = {"agent": agent, "kind": kind, "measure": name, "now": a, "base": b}
                rows.append({**row, "delta": a - b})
    return rows


def drops(rows: Sequence[Mapping[str, Any]], max_drop: float) -> list[Mapping[str, Any]]:
    """Rows of an agent's ``all`` group that fell more than ``max_drop`` below the baseline."""
    return [r for r in rows if r["kind"] == "all" and r["delta"] < -max_drop]


def _change(rows: Sequence[Mapping[str, Any]], kind: str, measure: str) -> float | None:
    return next((r["delta"] for r in rows if (r["kind"], r["measure"]) == (kind, measure)), None)


def _question_ids(report: Mapping[str, Any], agent: str) -> list[str]:
    """The ids of the questions ``report`` asked ``agent``, sorted."""
    return sorted(str(q["id"]) for q in report.get("questions") or [] if q["agent"] == agent)


def verdicts(
    report: Mapping[str, Any],
    baseline: Mapping[str, Any],
    *,
    max_kind_drop: float | None,
    expect_gain: str | None,
) -> list[tuple[str, bool, str]]:
    """(agent, passed, why) per agent, for ``--max-kind-drop`` and ``--expect-gain``.

    A run that cannot be compared does not pass: other settings, other questions, questions that
    were not scored, or an agent or a kind that one of the two lacks.
    """
    settings, base_settings = report["settings"], baseline.get("settings") or {}
    changed = [name for name in settings if settings[name] != base_settings.get(name)]
    if changed:
        why = f"not comparable: the earlier run had another {', '.join(changed)}"
        return [(agent, False, why) for agent in report["agents"]]
    out = []
    for agent, now in report["agents"].items():
        base = (baseline.get("agents") or {}).get(agent) or {}
        groups = {"all": now["all"], **now["kinds"]}
        base_groups = {"all": base.get("all") or {}, **(base.get("kinds") or {})}
        same = _question_ids(report, agent) == _question_ids(baseline, agent)
        same = same and groups.keys() == base_groups.keys()
        same = same and all(
            group["questions"] == base_groups[kind].get("questions")
            and not group["not_scored"]
            and not base_groups[kind].get("not_scored")
            for kind, group in groups.items()
        )
        if not same:
            out.append((agent, False, "not comparable: other or unscored questions"))
            continue
        rows = [r for r in compare(report, baseline) if r["agent"] == agent]
        problems, notes = [], []
        if max_kind_drop is not None:
            fallen = [
                f"{r['kind']} {r['base']:.3f} -> {r['now']:.3f}"
                for r in rows
                if r["measure"] == VERDICT_MEASURE and r["delta"] < -max_kind_drop - _EVEN
            ]
            if fallen:
                problems.append(f"{VERDICT_MEASURE} fell too far: {', '.join(fallen)}")
            else:
                notes.append(f"no kind fell more than {max_kind_drop:g} on {VERDICT_MEASURE}")
        if expect_gain is not None:
            changes = {m: _change(rows, expect_gain, m) for m in GAIN_MEASURES}
            known = {m: change for m, change in changes.items() if change is not None}
            shown = ", ".join(f"{m} {change:+.3f}" for m, change in known.items())
            count = groups.get(expect_gain, {}).get("questions", 0)
            shown = f"{shown} ({count} questions)"
            if not known:
                problems.append(f"the set has no {expect_gain} question")
            elif count < MIN_GAIN_QUESTIONS:
                problems.append(f"{expect_gain} has {count} question, too few for a verdict")
            elif min(known.values()) < -_EVEN or max(known.values()) <= _EVEN:
                top = all(base_groups[expect_gain].get(m) == 1.0 for m in known)
                why = " (the earlier run was perfect, so no gain can show)" if top else ""
                problems.append(f"{expect_gain} did not improve: {shown}{why}")
            else:
                notes.append(f"{expect_gain} improved: {shown}")
        out.append((agent, not problems, "; ".join(problems or notes)))
    return out


def _num(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.3f}"


def render_markdown(
    report: Mapping[str, Any],
    baseline: Mapping[str, Any] | None,
    rows: Sequence[Mapping[str, Any]],
) -> str:
    """The report as Markdown tables, with the baseline change when there is one."""
    s = report["settings"]
    lines = [
        "# Retrieval evaluation",
        "",
        f"- Profile: `{report['profile']}`, run {report['measured_at']}",
        f"- {s['fetch_k']} hits fetched per question; follow-up mode `{s['follow_up_mode']}`",
    ]
    if report.get("label"):
        lines.append(f"- Label: {report['label']}")
    if rewrite := report.get("rewrite"):
        lines.append(
            f"- Rewrites: {rewrite['rewritten']} of {rewrite['questions']} follow-up questions; "
            f"the others were searched as typed (timeout {rewrite['timeout_ms']} ms, "
            f"wait p50 {rewrite['wait_p50_ms']} ms, p95 {rewrite['wait_p95_ms']} ms)"
        )
    if baseline is None:
        lines.append("- Baseline: none for this profile")
    elif baseline.get("status") != STATUS_MEASURED:
        lines.append(f"- Baseline: {baseline.get('status')}")
    else:
        lines.append(f"- Baseline: measured {baseline.get('measured_at')}")
        if baseline.get("settings") and baseline["settings"] != s:
            lines.append("- Note: the baseline was measured with other settings")
    delta = {(r["agent"], r["kind"], r["measure"]): r["delta"] for r in rows}
    for agent, data in report["agents"].items():
        lines += [
            "",
            f"## {agent}",
            "",
            "| Kind | Questions | Recall@5 | Recall@10 | MRR | nDCG@10 | Span@5 |",
            "|---|---|---|---|---|---|---|",
        ]
        for kind, group in [("all", data["all"]), *data["kinds"].items()]:
            cells = []
            for name in (*MEASURES, "span@5"):
                cell = _num(group[name])
                change = delta.get((agent, kind, name))
                if change is not None:
                    cell += f" ({change:+.3f})"
                cells.append(cell)
            count = f"{group['scored']}" + (
                f" (+{group['not_scored']} not scored)" if group["not_scored"] else ""
            )
            lines.append(f"| {kind} | {count} | " + " | ".join(cells) + " |")
    if times := report.get("search_times"):
        lines += [
            "",
            "## Search times",
            "",
            "| Agent | Searches | Failed | First s | Median s | p95 s | Slowest s |",
            "|---|---|---|---|---|---|---|",
        ]
        lines += [
            f"| {agent} | {t['searches']} | {t['failed']} | {t['first_s']:.2f} | "
            f"{t['p50_s']:.2f} | {t['p95_s']:.2f} | {t['max_s']:.2f} |"
            for agent, t in times.items()
        ]
    failed = [q for q in report["questions"] if q["status"] != "scored"]
    if failed:
        lines += ["", "## Not scored", ""]
        lines += [f"- {q['agent']} {q['id']}: {q['status']} ({q['reason']})" for q in failed]
    lines += [
        "",
        "Means over the scored questions. A document counts once, at the rank of its best hit. "
        "MRR is cut at rank 10. Span@5: share of the multi-chunk questions whose anchor phrases "
        "all appear in the first 5 hits. Changes against the baseline are in parentheses.",
    ]
    return "\n".join(lines) + "\n"


# --- Main ------------------------------------------------------------------------------------


def default_root() -> Path:
    """The repository root (the parent of ``tools/``)."""
    return Path(__file__).resolve().parents[1]


def parse_endpoints(values: Sequence[str]) -> dict[str, str]:
    """``AGENT=URL`` pairs from the command line."""
    out: dict[str, str] = {}
    for value in values:
        agent, sep, url = value.partition("=")
        if not sep or agent.strip() not in AGENTS or not url.strip():
            raise SetupError(f"--endpoint wants AGENT=URL with AGENT in {AGENTS}, got {value!r}")
        out[agent.strip()] = url.strip()
    return out


def check_endpoint(agent: str, url: str, *, allow_remote: bool) -> str:
    """Refuse a URL that is not http(s), or not loopback unless allowed."""
    from polder_sdk.net import is_loopback_url

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise SetupError(f"endpoint of {agent} must be an http(s) URL, got {url!r}")
    if not allow_remote and not is_loopback_url(url):
        raise SetupError(
            f"endpoint of {agent} ({url}) is not a loopback host; pass --allow-remote to send "
            "the questions to another machine"
        )
    return url.rstrip("/")


def build_parser(root: Path) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Score the retrieval of the live agents on the synthetic evaluation sets.",
    )
    which = parser.add_mutually_exclusive_group()
    which.add_argument(
        "--set",
        choices=tuple(NAMED_SETS),
        default="small",
        help="named set: small (eval/retrieval, the default fast set) or large "
        "(eval/retrieval/large, the measurement set; generate its corpus first)",
    )
    which.add_argument(
        "--sets",
        type=Path,
        default=None,
        help="directory with <agent>/questions.yaml, instead of a named --set",
    )
    parser.add_argument(
        "--agent",
        action="append",
        choices=AGENTS,
        default=None,
        help="evaluate only this agent (repeatable; default: every agent with a set)",
    )
    parser.add_argument(
        "--endpoint",
        action="append",
        default=[],
        metavar="AGENT=URL",
        help="base URL of the agent that indexed the synthetic corpus (repeatable; one per "
        "evaluated agent, required: the agent's own config may point at real data)",
    )
    parser.add_argument(
        "--profile",
        default=os.environ.get(PROFILE_ENV, ""),
        help=f"system profile the agents run with (default: ${PROFILE_ENV})",
    )
    parser.add_argument(
        "--fetch-k",
        type=int,
        default=DEFAULT_FETCH_K,
        help=f"hits to request per question (default {DEFAULT_FETCH_K}, at most {MAX_FETCH_K})",
    )
    parser.add_argument(
        "--follow-up-mode",
        choices=FOLLOW_UP_MODES,
        default="as-asked",
        help="what a follow-up question sends (default as-asked); rewritten asks the local model "
        "through --fusion-url",
    )
    parser.add_argument(
        "--fusion-url",
        default="",
        help="base URL of the fusion service, for --follow-up-mode rewritten only",
    )
    parser.add_argument(
        "--rewrite-timeout-ms",
        type=int,
        default=DEFAULT_REWRITE_TIMEOUT_MS,
        help="how long one rewrite may take, as threads.followupRewrite.timeoutMs "
        f"(default {DEFAULT_REWRITE_TIMEOUT_MS})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"seconds per request (default {DEFAULT_TIMEOUT_S:.0f})",
    )
    parser.add_argument(
        "--baseline",
        type=Path,
        default=None,
        help="baseline to compare with (default: <sets>/baselines/<profile>.json)",
    )
    parser.add_argument(
        "--max-drop",
        type=float,
        default=None,
        help="exit 1 when a measure of an agent falls more than this below the baseline",
    )
    parser.add_argument(
        "--max-kind-drop",
        type=float,
        default=None,
        metavar="DROP",
        help="verdict per agent: fail when Recall@10 of any question kind fell more than this "
        "below the baseline (0.02 is 2 points)",
    )
    parser.add_argument(
        "--expect-gain",
        choices=KINDS,
        default=None,
        metavar="KIND",
        help="verdict per agent: Recall@10 or MRR of this question kind must rise and neither "
        f"may fall against the baseline, over {MIN_GAIN_QUESTIONS} questions or more "
        f"({', '.join(KINDS)})",
    )
    parser.add_argument(
        "--rounds",
        type=int,
        default=1,
        help="ask the set this many times for steadier search times; the scores come from the "
        "first round (default 1)",
    )
    parser.add_argument(
        "--label",
        default="",
        help="name of the state that is measured, for the report (for example cold, or index-run)",
    )
    parser.add_argument(
        "--max-search-seconds",
        type=float,
        default=None,
        metavar="SECONDS",
        help="verdict per agent: fail when a search took longer than this",
    )
    parser.add_argument(
        "--write-baseline",
        action="store_true",
        help="store this run as the baseline of the profile (only when every question scored "
        "and every hit came from the synthetic corpus)",
    )
    parser.add_argument("--json", type=Path, default=None, help="write the JSON report here")
    parser.add_argument("--markdown", type=Path, default=None, help="write the Markdown here")
    parser.add_argument(
        "--check-only",
        action="store_true",
        help="validate the sets against their corpus and exit; no agent is asked",
    )
    parser.add_argument(
        "--allow-remote", action="store_true", help="allow an agent on a non-loopback host"
    )
    return parser


def make_rewriter(
    args: argparse.Namespace, questions: Sequence[Question], transport: Transport
) -> Rewriter | None:
    """The warmed-up rewriter of ``--follow-up-mode rewritten``; None in the other modes."""
    url = str(args.fusion_url).strip()
    if args.follow_up_mode != REWRITTEN:
        if url:
            raise SetupError(f"--fusion-url belongs to --follow-up-mode {REWRITTEN}")
        return None
    if not url:
        raise SetupError(f"--follow-up-mode {REWRITTEN} needs --fusion-url")
    low, high = REWRITE_TIMEOUT_RANGE_MS
    if not low <= args.rewrite_timeout_ms <= high:
        raise SetupError(f"--rewrite-timeout-ms must be between {low} and {high}")
    if not any(q.history for q in questions):
        raise SetupError("the set has no follow-up question to rewrite")
    endpoint = check_endpoint("fusion", url, allow_remote=args.allow_remote)
    rewriter = Rewriter(endpoint, args.rewrite_timeout_ms, transport)
    rewriter.warm_up()
    return rewriter


def main(
    argv: list[str] | None = None,
    transport: Transport = urllib_transport,
    root: Path | None = None,
) -> int:
    root = root or default_root()
    args = build_parser(root).parse_args(argv)
    try:
        set_dir: Path = args.sets or root.joinpath(*NAMED_SETS[args.set])
        agents = args.agent or available_agents(set_dir)
        if not agents:
            raise SetupError(f"no <agent>/{SET_FILE} under {set_dir}")
        questions: list[Question] = []
        problems: list[str] = []
        corpus: dict[str, set[str]] = {}
        for agent in dict.fromkeys(agents):
            loaded = load_set(set_dir / agent / SET_FILE)
            if any(q.agent != agent for q in loaded):
                raise SetupError(f"{set_dir / agent / SET_FILE}: 'agent' must be {agent}")
            problems += check_set(set_dir, agent, loaded)
            corpus[agent] = corpus_ids(set_dir, agent)
            questions += loaded
        if problems:
            raise SetupError(
                "judged documents missing from the corpus:\n  " + "\n  ".join(problems)
            )
        if args.check_only:
            print(f"{len(questions)} questions for {', '.join(dict.fromkeys(agents))}: valid")
            return 0
        if not 1 <= args.fetch_k <= MAX_FETCH_K:
            raise SetupError(f"--fetch-k must be between 1 and {MAX_FETCH_K}")
        if not 1 <= args.rounds <= MAX_ROUNDS:
            raise SetupError(f"--rounds must be between 1 and {MAX_ROUNDS}")
        if args.rounds > 1 and args.follow_up_mode == REWRITTEN:
            raise SetupError(f"--rounds does not go with --follow-up-mode {REWRITTEN}")
        if args.label and not _LABEL.fullmatch(args.label):
            raise SetupError("--label takes a short name such as cold (letters, digits, ._=+-)")
        if args.fetch_k < NDCG_K:
            raise SetupError(f"--fetch-k must be at least {NDCG_K} for the @10 measures")
        profile = str(args.profile).strip()
        if not profile:
            raise SetupError(f"name the profile the agents run with: --profile or ${PROFILE_ENV}")
        given = parse_endpoints(args.endpoint)
        endpoints = {}
        for agent in dict.fromkeys(agents):
            url = given.get(agent, "")
            if not url:
                raise SetupError(
                    f"no endpoint for {agent}: pass --endpoint {agent}=URL of an instance that "
                    "indexed the synthetic corpus (the agent's own configuration is not used: it "
                    "may point at real data); or leave the agent out with --agent"
                )
            endpoints[agent] = check_endpoint(agent, url, allow_remote=args.allow_remote)
        baseline_path = args.baseline or set_dir / BASELINES_DIR / f"{profile}.json"
        baseline = load_baseline(baseline_path)
        measured = baseline is not None and baseline.get("status") == STATUS_MEASURED
        wants_verdict = args.max_kind_drop is not None or args.expect_gain is not None
        if wants_verdict and not measured:
            raise SetupError(
                f"--max-kind-drop and --expect-gain need a measured report to compare with; "
                f"{baseline_path} is none (pass --baseline)"
            )
        rewriter = make_rewriter(args, questions, transport)
    except SetupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    results, *more_rounds = [
        run_eval(
            questions,
            endpoints,
            fetch_k=args.fetch_k,
            follow_up_mode=args.follow_up_mode,
            timeout=args.timeout,
            transport=transport,
            progress=lambda line: print(line, file=sys.stderr, flush=True),
            corpus=corpus,
            rewriter=rewriter,
        )
        for _ in range(args.rounds)
    ]
    report = build_report(
        results,
        profile=profile,
        fetch_k=args.fetch_k,
        follow_up_mode=args.follow_up_mode,
        rewriter=rewriter,
        label=args.label,
        more_rounds=more_rounds,
    )
    rows = compare(report, baseline) if measured and baseline is not None else []
    markdown = render_markdown(report, baseline, rows)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    if args.markdown:
        args.markdown.write_text(markdown, encoding="utf-8")
    print(markdown)

    complete = all(r.status == "scored" for one in (results, *more_rounds) for r in one)
    if rewriter is not None and not any(rewriter.used):
        print("Not one question was rewritten: this run measured them as typed.", file=sys.stderr)
        complete = False
    code = 0 if complete else 1
    if args.max_drop is not None and measured:
        fallen = drops(rows, args.max_drop)
        for r in fallen:
            print(
                f"DROP: {r['agent']} {r['measure']} {r['base']:.3f} -> {r['now']:.3f}",
                file=sys.stderr,
            )
        if fallen:
            code = 1
    if wants_verdict and baseline is not None:
        for agent, passed, why in verdicts(
            report, baseline, max_kind_drop=args.max_kind_drop, expect_gain=args.expect_gain
        ):
            print(f"VERDICT {agent}: {'PASS' if passed else 'FAIL'}: {why}")
            code = code if passed else 1
    if args.max_search_seconds is not None:
        for agent in report["agents"]:
            times = report["search_times"].get(agent)
            if times is None:  # an agent that is down has no times, and must not go unnoticed
                print(f"VERDICT {agent}: FAIL: not one search was answered")
                code = 1
                continue
            passed = times["max_s"] <= args.max_search_seconds and not times["failed"]
            print(
                f"VERDICT {agent}: {'PASS' if passed else 'FAIL'}: slowest search "
                f"{times['max_s']:.2f} s, {times['failed']} failed "
                f"(limit {args.max_search_seconds:g} s)"
            )
            code = code if passed else 1
    if args.write_baseline:
        if not complete:
            print("Baseline not written: the run is not complete.", file=sys.stderr)
            return 1
        foreign = sorted({r.agent for r in results if r.outside_corpus})
        if foreign:
            print(
                "Baseline not written: hits from documents outside the synthetic corpus "
                f"({', '.join(foreign)}). Point --endpoint at an instance that indexed only "
                "the corpus.",
                file=sys.stderr,
            )
            return 1
        baseline_path.parent.mkdir(parents=True, exist_ok=True)
        baseline_path.write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        print(f"Baseline written to {baseline_path}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
