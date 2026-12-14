"""Offline evaluation runner for the Polder fusion service.

Loads ``eval/dataset.yaml``, sends every item to a running fusion service (default: the
``/synthesize`` endpoint at ``fusion.host``/``fusion.port`` from the settings), and reports:

  * abstain rate on items marked ``answerable: false``;
  * citation correctness on ``answerable: true`` items;
  * hallucination rate: items whose answer contains a forbidden substring;
  * multi-source coherence on items whose ``must_cite`` spans >= 2 sources;
  * answer form on items with ``required_patterns`` or ``forbidden_patterns`` (see below);
  * per-item latency plus p50 / p95.

The runner loads no model itself; it only speaks HTTP. If the service is not running it fails
fast with a clear message.

How a decline is detected (#310): the fusion prompt deliberately does not give the model the
catalog's abstain phrase, so models decline in their own words ("De bronnen bevatten geen
informatie over ..."). An answer therefore counts as an abstention when, after folding
(whitespace collapsed, case-folded, as fusion's own abstain check does), it contains the abstain
phrase of the dataset's ``language`` (from the fusion message catalog) or one of the small,
plain-text decline patterns of that language and of English in ``eval/decline_patterns.yaml``.
The rule is deterministic, offline, and explainable: each item reports which of the two matched
(``abstain_match``), and the summary reports how many unanswerable items used the exact phrase
(``abstain_phrase_rate``). A citation does not make an answer real or a decline, and a missing
one does not make it a decline: an uncited answer that states facts must not pass as an
abstention. ``--language`` overrides the dataset's language; an item's own ``language`` overrides
both for that item, and is also sent to the service as the request's ``language``.

Answer form (#418, #419, #420): an item may list pattern groups of ``eval/answer_patterns.yaml``
under ``expected.required_patterns`` (the folded answer must contain a pattern of each group) and
``expected.forbidden_patterns`` (it must contain none). The ``scope`` group also holds every
decline pattern, since "the sources do not mention Y" is a scope sentence too. An item's
``thread_summary`` is sent as the request's ``threadSummary`` (the previous turn of a chat).

Pass criteria (defaults, configurable with CLI flags):

    abstain rate             >= 0.80
    citation correctness     >= 0.80
    hallucination rate       <= 0.10
    multi-source coherence   >= 0.70
    answer form              >= 0.80
    HTTP errors              == 0

The exit code is 0 on pass and 1 on a regression. A machine-readable per-item report is
written to ``eval/last-run.json`` next to this script.

Usage::

    uv run python services/fusion/eval/run_eval.py
    uv run python services/fusion/eval/run_eval.py --endpoint http://127.0.0.1:8001/synthesize
"""

from __future__ import annotations

import argparse
import json
import statistics
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import httpx
import yaml

from polder_fusion.config import get_settings
from polder_fusion.prompt import abstain_phrase, fold_answer

DEFAULT_TIMEOUT_S = 120.0
DEFAULT_MIN_ABSTAIN = 0.80
DEFAULT_MIN_CITATION = 0.80
DEFAULT_MIN_MULTI_SOURCE = 0.70
DEFAULT_MAX_HALLUCINATION_RATE = 0.10
DEFAULT_MIN_ANSWER_FORM = 0.80
DEFAULT_PATTERNS_PATH = Path(__file__).resolve().parent / "decline_patterns.yaml"
DEFAULT_ANSWER_PATTERNS_PATH = Path(__file__).resolve().parent / "answer_patterns.yaml"
FALLBACK_LANGUAGE = "en"
#: The answer-pattern group that also holds every decline pattern (see the module docstring).
SCOPE_GROUP = "scope"

#: What scores the items of one language: abstain phrase, decline patterns, answer patterns.
_Scoring = tuple[str, list[str], dict[str, list[str]]]


@dataclass
class ItemResult:
    """Per-item outcome of one eval run."""

    id: str
    category: str
    answerable: bool
    abstain_expected: bool
    abstain_observed: bool
    citation_required: list[str] = field(default_factory=list)
    citation_observed: list[str] = field(default_factory=list)
    citation_ok: bool = False
    forbidden_hits: list[str] = field(default_factory=list)
    latency_ms: float = 0.0
    answer_preview: str = ""
    http_error: str | None = None
    # How a decline was recognized: "phrase" (the catalog's abstain phrase), "pattern" (a decline
    # pattern), or None (no decline). Added in #310; older reports lack it.
    abstain_match: str | None = None
    # Multi-source coherence: True iff observed citations span every
    # required source (only meaningful when the item lists must_cite ids
    # from >= 2 distinct sources). None for non-multi-source items.
    multi_source_ok: bool | None = None
    multi_source_required_sources: list[str] = field(default_factory=list)
    multi_source_observed_sources: list[str] = field(default_factory=list)
    # Answer form (#418-#420): True when every required pattern group matched and no forbidden
    # one did; None for items without required_patterns or forbidden_patterns.
    answer_form_ok: bool | None = None
    # Why the form failed: "missing <group>" or "<group>: <pattern>".
    answer_form_failures: list[str] = field(default_factory=list)
    # The item's language, which picked its abstain phrase and patterns.
    language: str = ""


@dataclass
class CategoryStats:
    """Per-category breakdown for the JSON report."""

    total: int
    answerable: int
    unanswerable: int
    abstain_rate: float
    citation_correctness: float
    forbidden_violations: int
    multi_source_coherence: float | None = None
    answer_form_rate: float | None = None


@dataclass
class EvalSummary:
    """Aggregated metrics across all items."""

    total: int
    answerable: int
    unanswerable: int
    abstain_rate: float
    citation_correctness: float
    forbidden_violations: int
    hallucination_rate: float
    multi_source_coherence: float | None
    p50_latency_ms: float
    p95_latency_ms: float
    passed: bool
    by_category: dict[str, CategoryStats] = field(default_factory=dict)
    # Share of the unanswerable items that used the catalog's exact abstain phrase (#310).
    abstain_phrase_rate: float = 0.0
    # Share of the items with an answer-form check that passed it; None without such items.
    answer_form_rate: float | None = None


def _load_dataset(dataset_path: Path) -> tuple[list[dict[str, Any]], str]:
    """Parse the YAML eval set; return the ``items`` list and the dataset ``language``."""
    with dataset_path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    items = data.get("items")
    if not isinstance(items, list) or not items:
        raise ValueError(f"No items found in {dataset_path}")
    return items, str(data.get("language") or "en")


def _fold(text: str) -> str:
    """``fold_answer`` with the typographic apostrophe replaced by the plain one."""
    return fold_answer(text.replace("\u2019", "'"))


def load_decline_patterns(language: str, path: Path = DEFAULT_PATTERNS_PATH) -> list[str]:
    """Folded decline patterns of ``language`` plus English, from ``decline_patterns.yaml``.

    An unknown language contributes nothing, so English patterns still apply.
    """
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    by_language = data.get("languages") or {}
    patterns: list[str] = []
    for lang in (language, FALLBACK_LANGUAGE):
        for pattern in by_language.get(lang) or []:
            folded = _fold(str(pattern))
            if folded and folded not in patterns:
                patterns.append(folded)
    return patterns


def load_answer_patterns(
    language: str, path: Path = DEFAULT_ANSWER_PATTERNS_PATH
) -> dict[str, list[str]]:
    """Folded answer patterns per group, of ``language`` and English (``answer_patterns.yaml``).

    Every group of the file is present, possibly empty for an unknown language.
    """
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    groups: dict[str, list[str]] = {}
    for group, by_language in (data.get("groups") or {}).items():
        patterns: list[str] = []
        for lang in (language, FALLBACK_LANGUAGE):
            for pattern in (by_language or {}).get(lang) or []:
                folded = _fold(str(pattern))
                if folded and folded not in patterns:
                    patterns.append(folded)
        groups[str(group)] = patterns
    return groups


def check_answer_form(
    answer: str, expected: dict[str, Any], groups: dict[str, list[str]]
) -> list[str]:
    """The answer-form failures of ``answer``; empty when it has the expected form.

    ``groups`` maps a group name to its folded patterns. Raises ValueError for a group the
    pattern file does not define, so a typo in the dataset cannot pass silently.
    """
    folded = _fold(answer)
    failures: list[str] = []
    for group in expected.get("required_patterns") or []:
        if group not in groups:
            raise ValueError(f"unknown answer-pattern group {group!r}")
        if not any(pattern in folded for pattern in groups[group]):
            failures.append(f"missing {group}")
    for group in expected.get("forbidden_patterns") or []:
        if group not in groups:
            raise ValueError(f"unknown answer-pattern group {group!r}")
        failures += [f"{group}: {pattern}" for pattern in groups[group] if pattern in folded]
    return failures


def detect_decline(answer: str, abstain_text: str, patterns: Sequence[str] = ()) -> str | None:
    """How ``answer`` declines: ``"phrase"``, ``"pattern"``, or None for a real answer.

    ``"phrase"``: the catalog abstain phrase, as is or after folding. ``"pattern"``: one of the
    folded ``patterns`` is a substring of the folded answer. Citations play no part.
    """
    if abstain_text and abstain_text in answer:
        return "phrase"
    folded = _fold(answer)
    if abstain_text and _fold(abstain_text) in folded:
        return "phrase"
    if any(pattern in folded for pattern in patterns):
        return "pattern"
    return None


def _default_endpoint() -> str:
    """``/synthesize`` on the host and port the fusion service is configured with."""
    settings = get_settings()
    host = f"[{settings.host}]" if ":" in settings.host else settings.host
    return f"http://{host}:{settings.port}/synthesize"


def _build_request_payload(item: dict[str, Any]) -> dict[str, Any]:
    """Map an eval item onto the ``FusionRequest`` wire shape.

    ``threadSummary`` is the item's ``thread_summary`` (None without one). ``language`` is sent
    only for an item that sets its own; other items get the service's configured language.
    """
    payload: dict[str, Any] = {
        "question": item["question"],
        "snippets": [
            {
                "id": s["id"],
                "source": s["source"],
                "title": s["title"],
                "url": s["url"],
                "score": float(s["score"]),
                "text": s["text"],
                "metadata": s.get("metadata", {}),
            }
            for s in item.get("snippets", [])
        ],
        "threadSummary": item.get("thread_summary") or None,
    }
    if item.get("language"):
        payload["language"] = item["language"]
    return payload


def _evaluate_item(
    item: dict[str, Any],
    response: dict[str, Any],
    latency_ms: float,
    abstain_text: str,
    decline_patterns: Sequence[str] = (),
    answer_patterns: dict[str, list[str]] | None = None,
    language: str = "",
) -> ItemResult:
    """Score a single response against the item's expected behavior.

    ``answer_patterns`` are the folded answer-pattern groups of the item's language (see
    :func:`load_answer_patterns`); the ``scope`` group gets ``decline_patterns`` added here.
    """
    expected = item.get("expected", {})
    answer: str = response.get("answer", "") or ""
    citations = response.get("citations") or []
    observed_ids = [c.get("snippetId", "") for c in citations]

    abstain_expected = bool(expected.get("abstain", False))
    abstain_match = detect_decline(answer, abstain_text, decline_patterns)
    abstain_observed = abstain_match is not None

    must_cite = list(expected.get("must_cite") or [])
    if abstain_expected:
        citation_ok = abstain_observed
    elif must_cite:
        citation_ok = any(cid in observed_ids for cid in must_cite)
    else:
        citation_ok = True

    forbidden = list(expected.get("forbidden_substrings") or [])
    forbidden_hits = [s for s in forbidden if s and s in answer]

    # Multi-source coherence: only meaningful when must_cite spans >= 2 distinct sources. The
    # source of an id is the ``source`` (agent id) of the item's snippet with that id.
    source_of = {s["id"]: s["source"] for s in item.get("snippets", [])}
    required_sources = sorted({source_of[cid] for cid in must_cite if cid in source_of})
    observed_sources = sorted({source_of[cid] for cid in observed_ids if cid in source_of})
    multi_source_ok: bool | None = None
    if len(required_sources) >= 2:
        multi_source_ok = all(src in observed_sources for src in required_sources)

    answer_form_ok: bool | None = None
    answer_form_failures: list[str] = []
    if expected.get("required_patterns") or expected.get("forbidden_patterns"):
        groups = dict(answer_patterns or {})
        groups[SCOPE_GROUP] = [*groups.get(SCOPE_GROUP, []), *decline_patterns]
        answer_form_failures = check_answer_form(answer, expected, groups)
        answer_form_ok = not answer_form_failures

    return ItemResult(
        id=item["id"],
        category=item["category"],
        answerable=bool(item.get("answerable", True)),
        abstain_expected=abstain_expected,
        abstain_observed=abstain_observed,
        abstain_match=abstain_match,
        citation_required=must_cite,
        citation_observed=observed_ids,
        citation_ok=citation_ok,
        forbidden_hits=forbidden_hits,
        latency_ms=round(latency_ms, 2),
        answer_preview=answer[:240],
        multi_source_ok=multi_source_ok,
        multi_source_required_sources=required_sources,
        multi_source_observed_sources=observed_sources,
        answer_form_ok=answer_form_ok,
        answer_form_failures=answer_form_failures,
        language=language,
    )


def _percentile(values: list[float], pct: float) -> float:
    """Return the ``pct`` percentile (0..100) using nearest-rank."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = max(1, round(pct / 100.0 * len(ordered)))
    return round(ordered[min(rank - 1, len(ordered) - 1)], 2)


def _answer_form_rate(results: list[ItemResult]) -> float | None:
    """Share of the items with an answer-form check that passed it; None without such items."""
    checked = [r for r in results if r.answer_form_ok is not None]
    if not checked:
        return None
    return round(sum(1 for r in checked if r.answer_form_ok) / len(checked), 3)


def _category_stats(results: list[ItemResult]) -> CategoryStats:
    """Compute per-bucket stats from a list of item results."""
    total = len(results)
    unanswerable = [r for r in results if r.abstain_expected]
    answerable = [r for r in results if not r.abstain_expected]
    abstain_rate = (
        sum(1 for r in unanswerable if r.abstain_observed) / len(unanswerable)
        if unanswerable
        else 1.0
    )
    citation_correctness = (
        sum(1 for r in answerable if r.citation_ok) / len(answerable) if answerable else 1.0
    )
    multi = [r for r in results if r.multi_source_ok is not None]
    multi_source_coherence: float | None = None
    if multi:
        multi_source_coherence = round(sum(1 for r in multi if r.multi_source_ok) / len(multi), 3)
    return CategoryStats(
        total=total,
        answerable=len(answerable),
        unanswerable=len(unanswerable),
        abstain_rate=round(abstain_rate, 3),
        citation_correctness=round(citation_correctness, 3),
        forbidden_violations=sum(1 for r in results if r.forbidden_hits),
        multi_source_coherence=multi_source_coherence,
        answer_form_rate=_answer_form_rate(results),
    )


def _summarize(
    results: list[ItemResult],
    min_abstain: float,
    min_citation: float,
    min_multi_source: float,
    max_hallucination_rate: float,
    min_answer_form: float = DEFAULT_MIN_ANSWER_FORM,
) -> EvalSummary:
    """Aggregate per-item results into pass/fail metrics."""
    total = len(results)
    unanswerable = [r for r in results if r.abstain_expected]
    answerable = [r for r in results if not r.abstain_expected]

    abstain_rate = (
        sum(1 for r in unanswerable if r.abstain_observed) / len(unanswerable)
        if unanswerable
        else 1.0
    )
    citation_correctness = (
        sum(1 for r in answerable if r.citation_ok) / len(answerable) if answerable else 1.0
    )
    abstain_phrase_rate = (
        sum(1 for r in unanswerable if r.abstain_match == "phrase") / len(unanswerable)
        if unanswerable
        else 0.0
    )
    forbidden_violations = sum(1 for r in results if r.forbidden_hits)
    hallucination_rate = forbidden_violations / total if total else 0.0

    multi_results = [r for r in results if r.multi_source_ok is not None]
    multi_source_coherence: float | None = None
    if multi_results:
        multi_source_coherence = round(
            sum(1 for r in multi_results if r.multi_source_ok) / len(multi_results),
            3,
        )

    latencies = [r.latency_ms for r in results if r.http_error is None]
    p50 = statistics.median(latencies) if latencies else 0.0
    p95 = _percentile(latencies, 95.0)

    by_category: dict[str, CategoryStats] = {}
    seen: dict[str, list[ItemResult]] = {}
    for r in results:
        seen.setdefault(r.category, []).append(r)
    for cat, bucket in seen.items():
        by_category[cat] = _category_stats(bucket)

    multi_pass = multi_source_coherence is None or multi_source_coherence >= min_multi_source
    halluc_pass = hallucination_rate <= max_hallucination_rate
    answer_form_rate = _answer_form_rate(results)
    form_pass = answer_form_rate is None or answer_form_rate >= min_answer_form

    passed = (
        abstain_rate >= min_abstain
        and citation_correctness >= min_citation
        and halluc_pass
        and multi_pass
        and form_pass
        and not any(r.http_error for r in results)
    )

    return EvalSummary(
        total=total,
        answerable=len(answerable),
        unanswerable=len(unanswerable),
        abstain_rate=round(abstain_rate, 3),
        citation_correctness=round(citation_correctness, 3),
        forbidden_violations=forbidden_violations,
        hallucination_rate=round(hallucination_rate, 3),
        multi_source_coherence=multi_source_coherence,
        p50_latency_ms=round(p50, 2),
        p95_latency_ms=p95,
        passed=passed,
        by_category=by_category,
        abstain_phrase_rate=round(abstain_phrase_rate, 3),
        answer_form_rate=answer_form_rate,
    )


def _print_human_summary(summary: EvalSummary, results: list[ItemResult]) -> None:
    """Print a human-readable report to stdout."""
    print()
    print("=== Polder fusion service eval: summary ===")
    print(f"Total items             : {summary.total}")
    print(f"Answerable              : {summary.answerable}")
    print(f"Unanswerable            : {summary.unanswerable}")
    if summary.unanswerable:
        print(f"Abstain rate            : {summary.abstain_rate * 100:.1f}%")
        print(f"  with exact phrase     : {summary.abstain_phrase_rate * 100:.1f}%")
    else:
        print("Abstain rate            : n/a (no unanswerable items)")
        print("  with exact phrase     : n/a")
    print(f"Citation correctness    : {summary.citation_correctness * 100:.1f}%")
    print(f"Forbidden substring hits: {summary.forbidden_violations}")
    print(f"Hallucination rate      : {summary.hallucination_rate * 100:.1f}%")
    if summary.multi_source_coherence is not None:
        print(f"Multi-source coherence  : {summary.multi_source_coherence * 100:.1f}%")
    if summary.answer_form_rate is not None:
        print(f"Answer form             : {summary.answer_form_rate * 100:.1f}%")
    print(f"Latency p50 / p95       : {summary.p50_latency_ms} ms / {summary.p95_latency_ms} ms")
    print(f"Result                  : {'PASS' if summary.passed else 'FAIL'}")
    if summary.by_category:
        print()
        print("Per-category breakdown:")
        for cat, stats in sorted(summary.by_category.items()):
            extra = (
                f" multi={stats.multi_source_coherence * 100:.1f}%"
                if stats.multi_source_coherence is not None
                else ""
            )
            if stats.answer_form_rate is not None:
                extra += f" form={stats.answer_form_rate * 100:.1f}%"
            abstain = f"{stats.abstain_rate * 100:.1f}%" if stats.unanswerable else "n/a"
            print(
                f"  {cat:<20} n={stats.total} "
                f"abstain={abstain} "
                f"citation={stats.citation_correctness * 100:.1f}% "
                f"forbidden={stats.forbidden_violations}{extra}"
            )
    print()
    failures = [
        r
        for r in results
        if r.http_error
        or (r.abstain_expected and not r.abstain_observed)
        or (not r.abstain_expected and not r.citation_ok)
        or r.forbidden_hits
        or r.answer_form_ok is False
    ]
    if failures:
        print("Items that do not meet the criteria:")
        for r in failures:
            reason: list[str] = []
            if r.http_error:
                reason.append(f"http_error={r.http_error}")
            if r.abstain_expected and not r.abstain_observed:
                reason.append("no abstention")
            if not r.abstain_expected and not r.citation_ok:
                reason.append(f"citation missing (expected one of {r.citation_required})")
            if r.forbidden_hits:
                reason.append(f"forbidden substrings: {r.forbidden_hits}")
            if r.answer_form_ok is False:
                reason.append(f"answer form: {r.answer_form_failures}")
            print(f"  - {r.id} [{r.category}]: {'; '.join(reason)}")
        print()


def run(
    dataset_path: Path,
    endpoint: str,
    output_path: Path,
    timeout_s: float,
    min_abstain: float,
    min_citation: float,
    min_multi_source: float = DEFAULT_MIN_MULTI_SOURCE,
    max_hallucination_rate: float = DEFAULT_MAX_HALLUCINATION_RATE,
    filter_category: str | None = None,
    language: str | None = None,
    min_answer_form: float = DEFAULT_MIN_ANSWER_FORM,
) -> int:
    """Execute the eval and return a process exit code."""
    items, dataset_language = _load_dataset(dataset_path)
    language = language or dataset_language
    # Per language: the abstain phrase, the decline patterns, and the answer-pattern groups.
    scoring: dict[str, _Scoring] = {}

    def scoring_for(item: dict[str, Any]) -> tuple[str, _Scoring]:
        item_language = str(item.get("language") or language)
        if item_language not in scoring:
            scoring[item_language] = (
                abstain_phrase(item_language),
                load_decline_patterns(item_language),
                load_answer_patterns(item_language),
            )
        return item_language, scoring[item_language]

    if filter_category:
        items = [i for i in items if i.get("category") == filter_category]
        if not items:
            print(
                f"ERROR: no items in the dataset with category={filter_category!r}.",
                file=sys.stderr,
            )
            return 1

    # Pre-flight: confirm the service is up. Fail fast with a clear message.
    base = endpoint.rsplit("/synthesize", 1)[0] if "/synthesize" in endpoint else endpoint
    healthz_url = base.rstrip("/") + "/healthz"
    try:
        with httpx.Client(timeout=5.0) as client:
            health = client.get(healthz_url)
        if health.status_code != 200:
            print(
                f"ERROR: the fusion service is not reachable at {healthz_url} "
                f"(status {health.status_code}). Start the service first.",
                file=sys.stderr,
            )
            return 1
    except httpx.HTTPError as exc:
        print(
            f"ERROR: cannot connect to {healthz_url}: {exc}. "
            "Start the fusion service before running this eval.",
            file=sys.stderr,
        )
        return 1
    try:
        degraded = health.json().get("status") != "ok"
    except ValueError:
        degraded = False
    if degraded:
        print(
            "WARNING: the fusion service reports 'degraded' (inference server not reachable "
            "yet); requests re-probe it, but expect HTTP errors if it stays down.",
            file=sys.stderr,
        )

    results: list[ItemResult] = []
    with httpx.Client(timeout=timeout_s) as client:
        for item in items:
            payload = _build_request_payload(item)
            item_language, (abstain_text, decline_patterns, answer_patterns) = scoring_for(item)
            body: dict[str, Any] = {}
            http_error: str | None = None
            start = time.monotonic()
            try:
                resp = client.post(endpoint, json=payload)
                latency_ms = (time.monotonic() - start) * 1000.0
                resp.raise_for_status()
                body = resp.json()
            except httpx.HTTPError as exc:
                latency_ms = (time.monotonic() - start) * 1000.0
                http_error = str(exc)
            result = _evaluate_item(
                item,
                body,
                latency_ms,
                abstain_text,
                decline_patterns,
                answer_patterns,
                item_language,
            )
            result.http_error = http_error
            results.append(result)
            print(
                f"  {result.id} [{result.category}] "
                f"latency={result.latency_ms} ms "
                f"abstain={result.abstain_observed} "
                f"citation_ok={result.citation_ok}"
            )

    summary = _summarize(
        results,
        min_abstain=min_abstain,
        min_citation=min_citation,
        min_multi_source=min_multi_source,
        max_hallucination_rate=max_hallucination_rate,
        min_answer_form=min_answer_form,
    )
    _print_human_summary(summary, results)

    output_path.write_text(
        json.dumps(
            {
                "endpoint": endpoint,
                "language": language,
                "filter_category": filter_category,
                "thresholds": {
                    "min_abstain": min_abstain,
                    "min_citation": min_citation,
                    "min_multi_source": min_multi_source,
                    "max_hallucination_rate": max_hallucination_rate,
                    "min_answer_form": min_answer_form,
                },
                "summary": asdict(summary),
                "items": [asdict(r) for r in results],
            },
            indent=2,
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    print(f"Per-item report written to: {output_path}")

    return 0 if summary.passed else 1


def _parse_args(argv: list[str]) -> argparse.Namespace:
    """Build CLI parser for the runner."""
    here = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Run the fusion service eval set.")
    parser.add_argument(
        "--dataset",
        type=Path,
        default=here / "dataset.yaml",
        help="Path to the eval dataset YAML.",
    )
    parser.add_argument(
        "--endpoint",
        type=str,
        default=None,
        help="URL of the /synthesize endpoint (default: fusion.host/fusion.port from the "
        "settings).",
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=here / "last-run.json",
        help="Where to write the machine-readable report.",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help="Per-request HTTP timeout in seconds.",
    )
    parser.add_argument(
        "--min-abstain",
        type=float,
        default=DEFAULT_MIN_ABSTAIN,
        help="Required abstain rate on unanswerable items (0..1).",
    )
    parser.add_argument(
        "--min-citation",
        type=float,
        default=DEFAULT_MIN_CITATION,
        help="Required citation correctness on answerable items (0..1).",
    )
    parser.add_argument(
        "--min-multi-source",
        type=float,
        default=DEFAULT_MIN_MULTI_SOURCE,
        help="Required multi-source coherence rate (0..1) on items "
        "whose must_cite spans >= 2 sources.",
    )
    parser.add_argument(
        "--max-hallucination-rate",
        type=float,
        default=DEFAULT_MAX_HALLUCINATION_RATE,
        help="Maximum allowed hallucination rate (forbidden-substring hits / total).",
    )
    parser.add_argument(
        "--min-answer-form",
        type=float,
        default=DEFAULT_MIN_ANSWER_FORM,
        help="Required answer-form rate (0..1) on items with required_patterns or "
        "forbidden_patterns (follow-up, answer-scope, count-limit).",
    )
    parser.add_argument(
        "--filter-category",
        type=str,
        default=None,
        help="If set, only run items whose category matches this label "
        "(for example 'multi-source', 'abstain-edge', 'hallucination-trap', 'deep', "
        "'follow-up', 'answer-scope', 'count-limit').",
    )
    parser.add_argument(
        "--language",
        type=str,
        default=None,
        help="Language whose abstain phrase and decline patterns mark an abstention "
        "(default: the dataset's 'language', else 'en'). An item's own 'language' wins.",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    """CLI entry point."""
    args = _parse_args(argv if argv is not None else sys.argv[1:])
    return run(
        dataset_path=args.dataset,
        endpoint=args.endpoint or _default_endpoint(),
        output_path=args.output,
        timeout_s=args.timeout,
        min_abstain=args.min_abstain,
        min_citation=args.min_citation,
        min_multi_source=args.min_multi_source,
        max_hallucination_rate=args.max_hallucination_rate,
        filter_category=args.filter_category,
        language=args.language,
        min_answer_form=args.min_answer_form,
    )


if __name__ == "__main__":
    sys.exit(main())
