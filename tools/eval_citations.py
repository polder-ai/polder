#!/usr/bin/env python3
"""Live citation check: ask a running gateway the same questions several times and count.

Sends every question of a set ``--runs`` times (default 5) to ``POST /api/ask`` on a running API
gateway, and reports per question and overall how often the answer was:

    cited      at least one valid citation (a ``snippetId`` of a snippet in the same response)
    uncited    a model answer without a valid citation (``uncited: true``, or no citations)
    abstained  ``answerCode: no_results``, exactly the abstain answer of fusion, or ``declined:
               true`` (fusion recognized a decline in the model's own words)
    error      the request failed (HTTP status or connection error)

plus, for questions that name their expected document, the expected-source hit rate (a cited
snippet comes from that document) and the retrieval rate (any snippet does), and the latency
p50 / p95 of the requests that succeeded. Questions marked ``expect: abstain`` score whether the
answer abstained.

A question with ``match: all`` and two or more expected documents needs every one of them: its
expected-source hit counts only when the answer cites each document, and its retrieval only
when snippets of each were retrieved. Over those questions the report gives the multi-source
coherence rate: the share of runs whose cited answer draws on every expected source.

The report also gives the share of answered runs, and of questions, in which the snippets the
model read held a repeat: two with the same text and the same title without its file extension,
ignoring case and white space. That is the rule of the gateway's ``rerank.dropRepeatedSnippets``
(#531), so measure with it off. ``--runs 1`` is enough for this count. The verdict line says to
try the setting when at least ``--repeat-threshold`` of the questions (0.05 by default) had one.
Snippets with the same text that the rule keeps apart, such as a Word file and its PDF with another
date, are counted separately.

For questions with ``form: diagram`` the report also says how often the answer held a complete
Mermaid diagram, how often that answer was cited, and how often its only citations stood inside a
code block, where fusion counts none (#513, #519).

The default set is the five demo questions of examples/README.md, for the sample corpus that the
quickstart indexes. ``--questions PATH`` reads another set (YAML or JSON)::

    questions:
      - id: sev1-ack
        question: How quickly must the on-call engineer acknowledge a SEV1 page?
        expected: oncall-runbook.md        # optional; a file name, path suffix, or title
      - id: two-policies
        question: How fast must an incident be reported, and a SEV1 page acknowledged?
        expected: [security-incident-policy.html, oncall-runbook.md]
        match: all                         # optional; default any: one expected document is enough
      - id: salary
        question: What is the salary range for a senior engineer?
        expect: abstain                    # optional; default: answer
        sources: [filesystem]              # optional; default: every granted source
      - id: claim-diagram
        question: Draw a diagram of how I claim an expense.
        expected: expense-policy.md
        form: diagram                      # optional; the answer should hold a Mermaid diagram

Every request creates a conversation thread for the user the tool runs as, as a question in the
web app does.

Privacy: answer texts and question texts are never printed or written unless ``--show-answers``;
the report names questions by id and documents by title and path. The gateway must be on a
loopback host unless ``--allow-remote``.

Usage (from the repository root; plain ``python3`` works too, PyYAML only for a YAML set)::

    uv run python tools/eval_citations.py
    uv run python tools/eval_citations.py --runs 10 --json citations.json --markdown citations.md

Exit codes: 0 when every request succeeded, 1 when at least one failed, 2 when the set is
unusable or the gateway is not reachable.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

DEFAULT_BASE_URL = "http://127.0.0.1:3000"
DEFAULT_RUNS = 5
DEFAULT_TIMEOUT_S = 300.0
#: The share of questions with a repeated snippet from which dropping them is worth a try (#531).
DEFAULT_REPEAT_THRESHOLD = 0.05
ASK_PATH = "/api/ask"
HEALTH_PATH = "/healthz"
NO_RESULTS = "no_results"
TOKEN_ENV = "POLDER_EVAL_TOKEN"
COOKIE_ENV = "POLDER_EVAL_COOKIE"

#: The abstain answer of fusion (``fusion.answers.abstain``) and of the gateway (``no_results``)
#: in every shipped language. A test keeps this in step with the fusion catalogs.
ABSTAIN_PHRASES: tuple[str, ...] = (
    "No information found in the sources.",
    "Geen informatie gevonden in de bronnen.",
)

OUTCOMES = ("cited", "uncited", "abstained", "error")

#: The demo questions of examples/README.md with the document each one should cite.
DEFAULT_QUESTIONS: list[dict[str, Any]] = [
    {
        "id": "q1-sev1-ack",
        "question": "How quickly must the on-call engineer acknowledge a SEV1 page?",
        "expected": ["oncall-runbook.md"],
    },
    {
        "id": "q2-meal-allowance",
        "question": "Hoeveel mag ik per dag declareren aan maaltijden op zakenreis?",
        "expected": ["expense-policy.md"],
    },
    {
        "id": "q3-vacation-days",
        "question": "Hoeveel vakantiedagen heb ik en wanneer vervallen meegenomen dagen?",
        "expected": ["verlofregeling.txt"],
    },
    {
        "id": "q4-trial-workspace",
        "question": (
            "How long is the Rotawick free trial and how many staff fit in one workspace?"
        ),
        "expected": ["product-faq.txt"],
    },
    {
        "id": "q5-salary",
        "question": "What is the salary range for a senior engineer?",
        "expect": "abstain",
    },
]


class SetupError(Exception):
    """The question set, the base URL, or the gateway is unusable."""


# --- Question set ---------------------------------------------------------------------------


@dataclass
class Question:
    """One question of the set."""

    id: str
    question: str
    expected: list[str] = field(default_factory=list)
    expect_abstain: bool = False
    sources: list[str] | None = None
    match_all: bool = False
    diagram: bool = False


def parse_questions(data: Any, origin: str = "question set") -> list[Question]:
    """Validate the ``questions:`` list of a loaded set."""
    entries = data.get("questions") if isinstance(data, dict) else data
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
        if qid in seen:
            raise SetupError(f"{origin}: duplicate id '{qid}'")
        seen.add(qid)
        expect = str(raw.get("expect") or "answer").strip().lower()
        if expect not in {"answer", "abstain"}:
            raise SetupError(f"{origin}: '{qid}': expect must be 'answer' or 'abstain'")
        expected = raw.get("expected") or []
        if isinstance(expected, str):
            expected = [expected]
        if not isinstance(expected, list) or not all(isinstance(e, str) for e in expected):
            raise SetupError(f"{origin}: '{qid}': expected must be a name or a list of names")
        if expect == "abstain" and expected:
            raise SetupError(f"{origin}: '{qid}': an abstain question has no expected document")
        match = str(raw.get("match") or "any").strip().lower()
        if match not in {"any", "all"}:
            raise SetupError(f"{origin}: '{qid}': match must be 'any' or 'all'")
        if match == "all" and len(expected) < 2:
            raise SetupError(f"{origin}: '{qid}': match: all needs two or more expected documents")
        form = raw.get("form")
        if form not in (None, "diagram"):
            raise SetupError(f"{origin}: '{qid}': form must be 'diagram' or left out")
        sources = raw.get("sources")
        if sources is not None and (
            not isinstance(sources, list) or not all(isinstance(s, str) for s in sources)
        ):
            raise SetupError(f"{origin}: '{qid}': sources must be a list of agent names")
        questions.append(
            Question(
                qid,
                text,
                [e.strip() for e in expected if e.strip()],
                expect == "abstain",
                sources,
                match == "all",
                form == "diagram",
            )
        )
    return questions


def load_questions(path: Path | None) -> list[Question]:
    """The default demo set, or a YAML/JSON file."""
    if path is None:
        return parse_questions({"questions": DEFAULT_QUESTIONS}, "default set")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SetupError(f"question set unreadable ({path}): {exc}") from exc
    if path.suffix.lower() in {".yaml", ".yml"}:
        try:
            import yaml
        except ImportError as exc:
            raise SetupError("a YAML set needs PyYAML; run with `uv run` or use JSON") from exc
        try:
            data = yaml.safe_load(text)
        except yaml.YAMLError as exc:
            raise SetupError(f"{path}: invalid YAML: {exc}") from exc
    else:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            raise SetupError(f"{path}: invalid JSON: {exc}") from exc
    return parse_questions(data, str(path))


# --- Gateway ----------------------------------------------------------------------------------


def _is_loopback(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.strip("[]")).is_loopback
    except ValueError:
        return False


def check_base_url(url: str, *, allow_remote: bool) -> str:
    """Return the base URL without a trailing slash; refuse a routable host by default."""
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise SetupError(f"--base-url must be an http(s) URL, got {url!r}")
    if not allow_remote and not _is_loopback(parsed.hostname):
        raise SetupError(
            f"--base-url {url!r} is not a loopback host; pass --allow-remote to send the "
            "questions to another machine"
        )
    return url.rstrip("/")


@dataclass
class HttpResult:
    """What one HTTP call returned."""

    status: int | None
    body: Any = None
    error: str | None = None


Transport = Callable[[str, str, dict[str, str], bytes | None, float], HttpResult]


def urllib_transport(
    method: str, url: str, headers: dict[str, str], data: bytes | None, timeout: float
) -> HttpResult:
    """One request through urllib; never raises."""
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
            status = response.status
    except urllib.error.HTTPError as exc:
        with exc:  # an HTTPError holds the open response
            raw = exc.read()
        status = exc.code
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        return HttpResult(None, error=f"{type(exc).__name__}: {reason}")
    try:
        body = json.loads(raw.decode("utf-8")) if raw else None
    except (UnicodeDecodeError, json.JSONDecodeError):
        body = None
    return HttpResult(status, body)


# --- Scoring --------------------------------------------------------------------------------


def _fold(text: str) -> str:
    """Same normalization as fusion's abstain check (polder_fusion.app._fold)."""
    return " ".join(text.split()).strip(" *_\"'.").casefold()


def _norm_path(text: str) -> str:
    return urllib.parse.unquote(text).replace("\\", "/").casefold().strip()


def snippet_matches(snippet: dict[str, Any], expected: str) -> bool:
    """Whether a snippet comes from the expected document.

    ``expected`` matches the snippet title, or is a path suffix (whole segments) of its URL,
    ``metadata.relpath``, or ``metadata.path``: ``oncall-runbook.md`` matches
    ``file:///srv/corpus/oncall-runbook.md``.
    """
    want = _norm_path(expected).strip("/")
    if not want:
        return False
    title = str(snippet.get("title") or "")
    if _norm_path(title) == want:
        return True
    metadata = snippet.get("metadata") if isinstance(snippet.get("metadata"), dict) else {}
    url = str(snippet.get("url") or "")
    candidates = [urllib.parse.urlparse(url).path or url]
    candidates += [str(metadata.get(k) or "") for k in ("relpath", "path")]
    for candidate in candidates:
        have = _norm_path(candidate)
        if have and (have == want or have.endswith("/" + want)):
            return True
    return False


# The rule of apps/api/src/rerank/repeats.ts (#531); keep the two in step.
_UNCOMPARED_SOURCES = frozenset({"project", "conversation", "incognito"})
_EXTENSION_RE = re.compile(
    r"\.(?:pdf|docx?|docm|xlsx?|xlsm|pptx?|odt|ods|odp|rtf|txt|md|markdown|html?|csv|json|xml)\Z"
)


def _same_text_key(text: str) -> str:
    return " ".join(unicodedata.normalize("NFC", text).split())


def _folder_numbers(snippet: Mapping[str, Any]) -> list[str] | None:
    """The numbers in the folders above the document; None when its path is not known."""
    path = (snippet.get("metadata") or {}).get("path")
    if not isinstance(path, str):
        return None
    return re.findall(r"[0-9]+", "/".join(re.split(r"[\\/]", path)[:-1]))


def _differs(snippet: Mapping[str, Any], kept: Mapping[str, Any]) -> bool:
    """Whether something else than title and text sets ``snippet`` apart from ``kept``."""
    metadata, kept_metadata = snippet.get("metadata") or {}, kept.get("metadata") or {}
    pairs = [(metadata.get(key), kept_metadata.get(key)) for key in ("modified_at", "created_at")]
    pairs.append((_folder_numbers(snippet), _folder_numbers(kept)))
    if any(one is not None and other is not None and one != other for one, other in pairs):
        return True
    images, kept_images = (
        {image.get("id") for image in s.get("images") or []} for s in (snippet, kept)
    )
    return not images <= kept_images


def repeated_snippets(snippets: Sequence[dict[str, Any]]) -> int:
    """How many snippets repeat an earlier one: equal full text and title without extension.

    Not a repeat: another day or folder number, or an image the earlier one lacks. The user's own
    files (project, chat, incognito upload) are not compared.
    """
    kept: dict[tuple[str, str], list[dict[str, Any]]] = {}
    repeats = 0
    for s in snippets:
        if s.get("source") in _UNCOMPARED_SOURCES:
            continue
        title = _EXTENSION_RE.sub("", _same_text_key(str(s.get("title") or "")).lower())
        alike = kept.setdefault((title, _same_text_key(str(s.get("text") or ""))), [])
        if any(not _differs(s, other) for other in alike):
            repeats += 1
        else:
            alike.append(s)
    return repeats


def compared_snippets(snippets: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """The snippets the rule of :func:`repeated_snippets` looks at."""
    return [s for s in snippets if s.get("source") not in _UNCOMPARED_SOURCES]


def same_text_snippets(snippets: Sequence[dict[str, Any]]) -> int:
    """How many snippets have the full text of an earlier one, whatever else sets them apart."""
    texts = [_same_text_key(str(s.get("text") or "")) for s in compared_snippets(snippets)]
    return len(texts) - len(set(texts))


# A fenced code block, up to its closing fence or, without one, the end of the answer. Local and
# simpler than fusion's scanner, so the tool keeps running with plain ``python3``.
_CODE_BLOCK_RE = re.compile(
    r"^[ \t]*(?:(?:[-*+]|[0-9]{1,9}[.)])[ \t]+)*(?P<fence>`{3,}|~{3,})(?P<info>[^`\n]*)\n"
    r"(?P<code>.*?)(?:^[ \t]*(?P=fence)[`~]*[ \t\r]*(?P<closed>$)|\Z)",
    re.MULTILINE | re.DOTALL,
)


def has_diagram(answer: str) -> bool:
    """Whether ``answer`` holds a complete ``mermaid`` code block."""
    return any(
        block["closed"] is not None and block["info"].split()[:1] == ["mermaid"]
        for block in _CODE_BLOCK_RE.finditer(answer)
    )


def cites_in_code(answer: str, snippet_ids: Sequence[str]) -> bool:
    """Whether a code block of ``answer`` holds the id of a snippet in brackets or parentheses."""
    code = "\n".join(block["code"] for block in _CODE_BLOCK_RE.finditer(answer))
    return any(
        re.search(rf"[\[(](?:[^\[\]()\n]*:[ \t]*)?{re.escape(sid)}[\])]", code)
        for sid in snippet_ids
        if sid
    )


@dataclass
class RunResult:
    """One request for one question."""

    question_id: str
    run: int
    outcome: str
    latency_ms: float
    http_status: int | None = None
    error: str | None = None
    citations: int = 0
    valid_citations: int = 0
    cited_documents: list[str] = field(default_factory=list)
    expected_hit: bool | None = None
    expected_retrieved: bool | None = None
    #: The places the model read (the user's own files left out), and how many of them held a
    #: repeat, or only the same text as an earlier one.
    snippets: int = 0
    repeated_snippets: int = 0
    same_text_snippets: int = 0
    answer_code: str | None = None
    # For a ``form: diagram`` question: a complete diagram, and citations only inside code.
    diagram: bool | None = None
    citation_in_code: bool | None = None
    answer: str | None = None


def _label(snippet: dict[str, Any]) -> str:
    metadata = snippet.get("metadata") if isinstance(snippet.get("metadata"), dict) else {}
    return str(metadata.get("relpath") or snippet.get("title") or snippet.get("id") or "")


def score_response(
    question: Question,
    body: Any,
    *,
    run: int,
    latency_ms: float,
    abstain_phrases: Sequence[str] = ABSTAIN_PHRASES,
    show_answers: bool = False,
) -> RunResult:
    """Classify one successful ``/api/ask`` response."""
    body = body if isinstance(body, dict) else {}
    answer = body.get("answer") if isinstance(body.get("answer"), str) else ""
    snippets = [s for s in body.get("snippets") or [] if isinstance(s, dict)]
    by_id = {str(s.get("id")): s for s in snippets}
    citations = [c for c in body.get("citations") or [] if isinstance(c, dict)]
    valid_ids = list(
        dict.fromkeys(
            str(c.get("snippetId")) for c in citations if str(c.get("snippetId")) in by_id
        )
    )
    cited = [by_id[i] for i in valid_ids]
    # The gateway adds a note to an answer that lacks a source (#537), also to one that abstains.
    said = answer.partition("\n\n")[0] if body.get("missingSources") else answer
    answer_code = body.get("answerCode") if isinstance(body.get("answerCode"), str) else None

    if (
        answer_code == NO_RESULTS
        or body.get("declined") is True
        or any(_fold(said) == _fold(p) for p in abstain_phrases)
    ):
        outcome = "abstained"
    elif body.get("uncited") is True or not cited:
        outcome = "uncited"
    else:
        outcome = "cited"

    result = RunResult(
        question_id=question.id,
        run=run,
        outcome=outcome,
        latency_ms=latency_ms,
        http_status=200,
        citations=len(citations),
        valid_citations=len(valid_ids),
        cited_documents=list(dict.fromkeys(_label(s) for s in cited)),
        answer_code=answer_code,
        snippets=len(compared_snippets(snippets)),
        repeated_snippets=repeated_snippets(snippets),
        same_text_snippets=same_text_snippets(snippets),
        answer=answer if show_answers else None,
    )
    if question.expected:
        # match: all needs a snippet of every expected document; the default needs one of them.
        need = all if question.match_all else any
        result.expected_hit = outcome == "cited" and need(
            any(snippet_matches(s, e) for s in cited) for e in question.expected
        )
        result.expected_retrieved = need(
            any(snippet_matches(s, e) for s in snippets) for e in question.expected
        )
    if question.diagram:
        result.diagram = has_diagram(answer)
        result.citation_in_code = outcome == "uncited" and cites_in_code(answer, list(by_id))
    return result


def ask(
    question: Question,
    *,
    run: int,
    base_url: str,
    headers: dict[str, str],
    timeout: float,
    transport: Transport,
    abstain_phrases: Sequence[str],
    show_answers: bool,
    sources: list[str] | None,
) -> RunResult:
    """Send one question once and score the answer."""
    payload: dict[str, Any] = {"question": question.question}
    chosen = question.sources if question.sources is not None else sources
    if chosen:
        payload["sources"] = chosen
    request_headers = {**headers, "X-Request-ID": f"eval-citations-{question.id}-{run}"}
    start = time.perf_counter()
    http = transport(
        "POST", base_url + ASK_PATH, request_headers, json.dumps(payload).encode("utf-8"), timeout
    )
    latency_ms = (time.perf_counter() - start) * 1000.0
    # Any 2xx is an answer: NestJS answers a POST with 201 Created unless the route says otherwise.
    if http.status is None or not 200 <= http.status < 300:
        if http.status is None:
            error = http.error or "no response"
        else:
            code = http.body.get("code") if isinstance(http.body, dict) else None
            error = f"HTTP {http.status}" + (f" ({code})" if code else "")
        return RunResult(question.id, run, "error", latency_ms, http.status, error)
    result = score_response(
        question,
        http.body,
        run=run,
        latency_ms=latency_ms,
        abstain_phrases=abstain_phrases,
        show_answers=show_answers,
    )
    result.http_status = http.status
    return result


# --- Report ---------------------------------------------------------------------------------


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile (0..100); None without values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, round(pct / 100.0 * len(ordered)))
    return ordered[min(rank, len(ordered)) - 1]


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _is_correct(run: RunResult, expect_abstain: set[str]) -> bool:
    """An abstention where one is expected; otherwise a cited answer from the expected source."""
    if run.question_id in expect_abstain:
        return run.outcome == "abstained"
    return run.outcome == "cited" and run.expected_hit is not False


def summarize(runs: list[RunResult], questions: list[Question]) -> dict[str, Any]:
    """Counts and rates for one question's runs, or for all of them."""
    expect_abstain = {q.id for q in questions if q.expect_abstain}
    multi_source = {q.id for q in questions if q.match_all}
    n = len(runs)
    counts = {o: sum(1 for r in runs if r.outcome == o) for o in OUTCOMES}
    answered = [r for r in runs if r.outcome != "error"]
    with_expected = [r for r in answered if r.expected_hit is not None]
    should_abstain = [r for r in answered if r.question_id in expect_abstain]
    should_answer = [r for r in answered if r.question_id not in expect_abstain]
    coherence = [r for r in answered if r.question_id in multi_source]
    correct = sum(_is_correct(r, expect_abstain) for r in answered)
    latencies = [r.latency_ms for r in answered]
    repeats = [r for r in answered if r.repeated_snippets]
    diagrams = [r for r in answered if r.diagram is not None]
    diagram_summary = {
        "diagram_runs": len(diagrams),
        "diagram_rate": _rate(sum(bool(r.diagram) for r in diagrams), len(diagrams)),
        "diagram_cited_rate": _rate(
            sum(bool(r.diagram) and r.outcome == "cited" for r in diagrams), len(diagrams)
        ),
        "diagram_cited_in_code_rate": _rate(
            sum(bool(r.citation_in_code) for r in diagrams), len(diagrams)
        ),
    }
    return {
        "runs": n,
        **counts,
        "cited_rate": _rate(counts["cited"], n),
        "uncited_rate": _rate(counts["uncited"], n),
        "abstained_rate": _rate(counts["abstained"], n),
        "error_rate": _rate(counts["error"], n),
        "expected_hit_rate": _rate(
            sum(bool(r.expected_hit) for r in with_expected), len(with_expected)
        ),
        "expected_retrieved_rate": _rate(
            sum(bool(r.expected_retrieved) for r in with_expected), len(with_expected)
        ),
        "abstain_when_expected_rate": _rate(
            sum(r.outcome == "abstained" for r in should_abstain), len(should_abstain)
        ),
        "abstain_when_answerable_rate": _rate(
            sum(r.outcome == "abstained" for r in should_answer), len(should_answer)
        ),
        "correct_rate": _rate(correct, len(answered)),
        "multi_source_runs": len(coherence),
        "multi_source_coherence_rate": _rate(
            sum(bool(r.expected_hit) for r in coherence), len(coherence)
        ),
        "repeat_runs": len(repeats),
        "repeat_rate": _rate(len(repeats), len(answered)),
        "repeat_question_rate": _rate(
            len({r.question_id for r in repeats}), len({r.question_id for r in answered})
        ),
        "repeated_snippets": sum(r.repeated_snippets for r in repeats),
        "snippet_places": sum(r.snippets for r in answered),
        "same_text_snippets": sum(r.same_text_snippets for r in answered),
        "latency_ms_p50": percentile(latencies, 50),
        "latency_ms_p95": percentile(latencies, 95),
        **(diagram_summary if any(q.diagram for q in questions) else {}),
    }


def build_report(
    questions: list[Question],
    runs: list[RunResult],
    *,
    base_url: str,
    show_answers: bool,
    repeat_threshold: float = DEFAULT_REPEAT_THRESHOLD,
) -> dict[str, Any]:
    """The JSON report: settings, overall summary, per-question summaries, and every run."""
    per_question = []
    for q in questions:
        q_runs = [r for r in runs if r.question_id == q.id]
        entry: dict[str, Any] = {
            "id": q.id,
            "expect": "abstain" if q.expect_abstain else "answer",
            "expected": q.expected,
            "match": "all" if q.match_all else "any",
            **summarize(q_runs, [q]),
        }
        if show_answers:
            entry["question"] = q.question
        per_question.append(entry)
    overall = summarize(runs, questions)
    return {
        "started_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "base_url": base_url,
        "runs_per_question": max((r.run for r in runs), default=0),
        "overall": overall,
        "repeat_verdict": repeat_verdict(overall, repeat_threshold),
        "questions": per_question,
        "runs": [asdict(r) for r in runs],
    }


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{100 * value:.0f}%"


def repeat_verdict(overall: dict[str, Any], threshold: float) -> str:
    """Whether repeats occur often enough to try ``rerank.dropRepeatedSnippets`` (#531)."""
    rate = overall["repeat_question_rate"]
    if rate is None or not overall["snippet_places"]:
        return "NONE: no answered question had snippets to compare"
    share = f"{rate:.1%} of the questions had a repeat, the threshold is {threshold:.1%}"
    if rate >= threshold:
        return f"TRY rerank.dropRepeatedSnippets: {share}"
    return f"LEAVE rerank.dropRepeatedSnippets off: {share}"


def _ms(value: float | None) -> str:
    return "n/a" if value is None else f"{value:.0f}"


def render_markdown(report: dict[str, Any]) -> str:
    """The report as Markdown tables."""
    o = report["overall"]
    lines = [
        "# Citation check",
        "",
        f"- Run: {report['started_at']} against `{report['base_url']}`",
        f"- {len(report['questions'])} questions x {report['runs_per_question']} runs "
        f"= {o['runs']} requests",
        "",
        "## Overall",
        "",
        "| Runs | Cited | Uncited | Abstained | Errors | Expected source | Retrieved | "
        "Abstain when expected | Abstain when answerable | Correct | p50 ms | p95 ms |",
        "|---|---|---|---|---|---|---|---|---|---|---|---|",
        f"| {o['runs']} | {_pct(o['cited_rate'])} | {_pct(o['uncited_rate'])} "
        f"| {_pct(o['abstained_rate'])} | {o['error']} | {_pct(o['expected_hit_rate'])} "
        f"| {_pct(o['expected_retrieved_rate'])} | {_pct(o['abstain_when_expected_rate'])} "
        f"| {_pct(o['abstain_when_answerable_rate'])} | {_pct(o['correct_rate'])} "
        f"| {_ms(o['latency_ms_p50'])} | {_ms(o['latency_ms_p95'])} |",
    ]
    if o["multi_source_runs"]:
        lines += [
            "",
            f"Multi-source coherence: {_pct(o['multi_source_coherence_rate'])} of "
            f"{o['multi_source_runs']} runs cite every expected source.",
        ]
    lines += [
        "",
        f"Repeated snippets: {_pct(o['repeat_rate'])} of runs and "
        f"{_pct(o['repeat_question_rate'])} of questions read a snippet with the text and title "
        f"of an earlier one ({o['repeated_snippets']} of {o['snippet_places']} places). "
        f"{o['same_text_snippets'] - o['repeated_snippets']} more had the same text with another "
        "title, date, folder number or image.",
        "",
        f"Verdict on repeats: {report['repeat_verdict']}",
    ]
    if o.get("diagram_runs"):
        lines += [
            "",
            f"Diagrams: {_pct(o['diagram_rate'])} of {o['diagram_runs']} runs drew one, "
            f"{_pct(o['diagram_cited_rate'])} drew one with a source, and "
            f"{_pct(o['diagram_cited_in_code_rate'])} had a source only inside the code block.",
        ]
    lines += [
        "",
        "## Per question",
        "",
        "| Question | Expect | Cited | Uncited | Abstained | Errors | Expected source | "
        "Retrieved | Correct | p50 ms | p95 ms |",
        "|---|---|---|---|---|---|---|---|---|---|---|",
    ]
    for q in report["questions"]:
        joiner = " + " if q.get("match") == "all" else ", "
        expect = "abstain" if q["expect"] == "abstain" else (joiner.join(q["expected"]) or "answer")
        lines.append(
            f"| {q['id']} | {expect} | {q['cited']} | {q['uncited']} | {q['abstained']} "
            f"| {q['error']} | {_pct(q['expected_hit_rate'])} "
            f"| {_pct(q['expected_retrieved_rate'])} | {_pct(q['correct_rate'])} "
            f"| {_ms(q['latency_ms_p50'])} | {_ms(q['latency_ms_p95'])} |"
        )
    lines += [
        "",
        "Cited, uncited, abstained, and errors count runs. *Expected source*: runs that cite the "
        "expected document; *Retrieved*: runs where any snippet came from it. *Correct*: a cited "
        "answer from the expected document, or an abstention where one is expected.",
    ]
    errors = [r for r in report["runs"] if r["outcome"] == "error"]
    if errors:
        lines += ["", "## Errors", ""]
        lines += [f"- {r['question_id']} run {r['run']}: {r['error']}" for r in errors]
    answers = [r for r in report["runs"] if r.get("answer") is not None]
    if answers:
        lines += ["", "## Answers", ""]
        for r in answers:
            text = " ".join(str(r["answer"]).split())
            lines.append(f"- {r['question_id']} run {r['run']} ({r['outcome']}): {text}")
    return "\n".join(lines) + "\n"


# --- Main -----------------------------------------------------------------------------------


def run_eval(
    questions: list[Question],
    *,
    runs: int,
    base_url: str,
    headers: dict[str, str],
    timeout: float,
    transport: Transport = urllib_transport,
    abstain_phrases: Sequence[str] = ABSTAIN_PHRASES,
    show_answers: bool = False,
    sources: list[str] | None = None,
    delay_s: float = 0.0,
    progress: Callable[[str], None] | None = None,
) -> list[RunResult]:
    """Ask every question ``runs`` times, question by question."""
    results: list[RunResult] = []
    for q in questions:
        for run in range(1, runs + 1):
            if delay_s and results:
                time.sleep(delay_s)
            result = ask(
                q,
                run=run,
                base_url=base_url,
                headers=headers,
                timeout=timeout,
                transport=transport,
                abstain_phrases=abstain_phrases,
                show_answers=show_answers,
                sources=sources,
            )
            results.append(result)
            if progress is not None:
                progress(
                    f"{q.id} run {run}/{runs}: {result.outcome} ({result.latency_ms / 1000:.1f} s)"
                )
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Ask a running gateway the same questions several times and count citations.",
    )
    parser.add_argument(
        "--base-url", default=DEFAULT_BASE_URL, help=f"gateway (default {DEFAULT_BASE_URL})"
    )
    parser.add_argument(
        "--questions",
        type=Path,
        default=None,
        help="question set, YAML or JSON (default: demo set)",
    )
    parser.add_argument(
        "--runs", type=int, default=DEFAULT_RUNS, help=f"runs per question (default {DEFAULT_RUNS})"
    )
    parser.add_argument(
        "--source",
        action="append",
        default=None,
        help="ask only this agent source (repeatable; default: every granted source)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get(TOKEN_ENV),
        help=f"bearer token for the Authorization header (default: ${TOKEN_ENV})",
    )
    parser.add_argument(
        "--cookie",
        default=os.environ.get(COOKIE_ENV),
        help=f"Cookie header, e.g. the gateway's session cookie as NAME=VALUE "
        f"(default: ${COOKIE_ENV})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"seconds per request (default {DEFAULT_TIMEOUT_S:.0f})",
    )
    parser.add_argument(
        "--delay", type=float, default=0.0, help="seconds between requests (default 0)"
    )
    parser.add_argument(
        "--repeat-threshold",
        type=float,
        default=DEFAULT_REPEAT_THRESHOLD,
        help="share of questions with a repeated snippet from which the verdict says to try "
        f"rerank.dropRepeatedSnippets (default {DEFAULT_REPEAT_THRESHOLD:g})",
    )
    parser.add_argument(
        "--abstain-phrase",
        action="append",
        default=[],
        help="another answer that counts as an abstention (repeatable)",
    )
    parser.add_argument("--json", type=Path, default=None, help="write the JSON report here")
    parser.add_argument("--markdown", type=Path, default=None, help="write the Markdown here")
    parser.add_argument(
        "--show-answers",
        action="store_true",
        help="include question and answer texts in the reports (off by default)",
    )
    parser.add_argument(
        "--allow-remote", action="store_true", help="allow a gateway on a non-loopback host"
    )
    return parser


def main(argv: list[str] | None = None, transport: Transport = urllib_transport) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.runs < 1:
            raise SetupError("--runs must be at least 1")
        if not 0 < args.repeat_threshold <= 1:
            raise SetupError("--repeat-threshold must be above 0 and at most 1")
        base_url = check_base_url(args.base_url, allow_remote=args.allow_remote)
        questions = load_questions(args.questions)
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if args.token:
            headers["Authorization"] = f"Bearer {args.token}"
        if args.cookie:
            headers["Cookie"] = args.cookie
        health = transport("GET", base_url + HEALTH_PATH, headers, None, min(args.timeout, 10.0))
        if health.status != 200:
            reason = health.error or f"HTTP {health.status}"
            raise SetupError(f"the gateway does not answer {base_url}{HEALTH_PATH}: {reason}")
    except SetupError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    runs = run_eval(
        questions,
        runs=args.runs,
        base_url=base_url,
        headers=headers,
        timeout=args.timeout,
        transport=transport,
        abstain_phrases=(*ABSTAIN_PHRASES, *args.abstain_phrase),
        show_answers=args.show_answers,
        sources=args.source,
        delay_s=args.delay,
        progress=lambda line: print(line, file=sys.stderr, flush=True),
    )
    report = build_report(
        questions,
        runs,
        base_url=base_url,
        show_answers=args.show_answers,
        repeat_threshold=args.repeat_threshold,
    )
    markdown = render_markdown(report)
    if args.json:
        args.json.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    if args.markdown:
        args.markdown.write_text(markdown, encoding="utf-8")
    print(markdown)
    return 0 if report["overall"]["error"] == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
