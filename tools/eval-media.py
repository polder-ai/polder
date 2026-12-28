#!/usr/bin/env python3
"""Operator tool: media evaluation, scores how findable images are.

This script reads an evaluation set (a YAML file with questions and the identifiers they should
find, never document content) and asks every question to `POST /v1/search` of the LIVE loopback
agent of the source it belongs to (retrieval only, no language model).

Per question it scores three things:

    R1  findability   is the expected document in the top-k (rank)?
    R2  image         does that hit carry a non-empty images[] list, and is the expected
                      file name among them?
    R3  boilerplate   how many images come along in total? (informational; suspiciously many
                      can mean a house-style image leak)

Template entries (`template: true`) are skipped. An agent that is not running counts as a MISS
with the reason "agent not reachable"; the summary says which service to start. The default
endpoint of each source comes from that agent's `server.host` and `server.port` setting.

The dataset format is described in eval/README.md; a synthetic example lives in
eval/media-questions.example.yaml.

Examples:

    # The whole set, all sources:
    uv run python tools/eval-media.py

    # Only the Confluence questions, with a wider top-k:
    uv run python tools/eval-media.py --source confluence --top-k 10

    # Machine-readable result for trend comparison:
    uv run python tools/eval-media.py --json eval-run.json

    # Another endpoint (for example a test instance):
    uv run python tools/eval-media.py --endpoint-jira http://127.0.0.1:9998

Exit code 0 when every filled-in (non-template) question passes R1, otherwise 1. Exit code 2 for
an unusable dataset.

Privacy: this script reads no databases or exports; it only queries the HTTP APIs of locally
running agents and logs only identifiers and file names, never document content.
"""

from __future__ import annotations

import argparse
import json
import sys
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import yaml

from agent_discovery import default_root, load_agent_config

# The sources this tool can evaluate. Each one names its documents in its own way
# (hit_matches_doc), so this is deliberately a fixed list rather than discovery.
SOURCES: tuple[str, ...] = ("confluence", "jira", "filesystem")

# The most hits the agent contract lets one search return.
TOP_K_MAX = 50

# R3: more images than this in a single answer is flagged as a suspected boilerplate leak
# (house-style images slipping past the boilerplate filter).
R3_FLAG_THRESHOLD = 10

DEFAULT_DATASET_NAME = "media-questions.yaml"


# ---------------------------------------------------------------------------
# Dataset
# ---------------------------------------------------------------------------


class DatasetError(Exception):
    """The dataset file is missing, unreadable, or malformed."""


@dataclass
class Question:
    """One entry from the evaluation set."""

    id: str
    question: str
    source: str
    doc: str
    images: list[str] = field(default_factory=list)
    note: str = ""
    template: bool = False


def load_dataset(path: Path) -> list[Question]:
    """Parse the YAML dataset into Question objects.

    Template entries (`template: true`) are kept but never validated beyond id and source, so
    half-filled placeholders do not block a run.
    """
    if not path.exists():
        raise DatasetError(
            f"dataset not found: {path} (copy eval/media-questions.example.yaml to start one)"
        )
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError) as exc:
        raise DatasetError(f"dataset unreadable ({path}): {exc}") from exc

    entries = data.get("questions") if isinstance(data, dict) else None
    if not isinstance(entries, list) or not entries:
        raise DatasetError(f"dataset has no 'questions:' list: {path}")

    questions: list[Question] = []
    seen_ids: set[str] = set()
    for i, raw in enumerate(entries, start=1):
        if not isinstance(raw, dict):
            raise DatasetError(f"question #{i} is not a mapping")
        qid = str(raw.get("id") or "").strip()
        if not qid:
            raise DatasetError(f"question #{i} is missing an 'id'")
        if qid in seen_ids:
            raise DatasetError(f"duplicate id in the dataset: '{qid}'")
        seen_ids.add(qid)

        source = str(raw.get("source") or "").strip()
        if source not in SOURCES:
            raise DatasetError(
                f"question '{qid}': unknown source '{source}' (choose from: {', '.join(SOURCES)})"
            )

        template = bool(raw.get("template", False))
        text = str(raw.get("question") or "").strip()
        expected = raw.get("expected") or {}
        if not isinstance(expected, dict):
            raise DatasetError(f"question '{qid}': 'expected' is not a mapping")
        doc = str(expected.get("doc") or "").strip()

        if not template and (not text or not doc):
            raise DatasetError(
                f"question '{qid}': 'question' and 'expected.doc' are required "
                f"(or mark the entry with 'template: true')"
            )

        image = expected.get("image")
        if image is None:
            fragments: list[str] = []
        elif isinstance(image, str):
            fragments = [image.strip()] if image.strip() else []
        elif isinstance(image, list):
            fragments = [str(f).strip() for f in image if str(f).strip()]
        else:
            raise DatasetError(f"question '{qid}': 'expected.image' must be a string or a list")

        questions.append(
            Question(
                id=qid,
                question=text,
                source=source,
                doc=doc,
                images=fragments,
                note=str(raw.get("note") or "").strip(),
                template=template,
            )
        )
    return questions


# ---------------------------------------------------------------------------
# Scoring (pure functions, covered by tools/tests/test_eval_media.py)
# ---------------------------------------------------------------------------


@dataclass
class Score:
    """R1/R2/R3 verdict for one scored question."""

    r1_ok: bool
    r1_rank: int | None
    r1_detail: str
    r2_ok: bool
    r2_detail: str
    r3_image_count: int
    r3_flagged: bool


def _hit_value(hit: dict[str, Any], part: str, key: str) -> str:
    """A text of a contract v1 hit: `part` is `document` or the agent's own `extra`."""
    values = hit.get(part)
    return str(values.get(key) or "").strip() if isinstance(values, dict) else ""


def hit_matches_doc(source: str, hit: dict[str, Any], fragment: str) -> bool:
    """Does one hit satisfy the expected-document identifier for its source?

    confluence: exact page_id match, or case-insensitive title fragment.
    jira:       case-insensitive exact issue-key match.
    filesystem: case-insensitive path fragment; / and \\ are equivalent.
    """
    frag = fragment.strip().lower()
    if not frag:
        return False
    if source == "confluence":
        page_id = _hit_value(hit, "extra", "page_id")
        if page_id and page_id.lower() == frag:
            return True
        return frag in _hit_value(hit, "document", "title").lower()
    if source == "jira":
        return _hit_value(hit, "extra", "issue_key").lower() == frag
    # filesystem: the path below the root, the path users see, and the link.
    frag = frag.replace("\\", "/")
    haystack = "|".join(
        (
            _hit_value(hit, "extra", "relpath"),
            _hit_value(hit, "document", "path"),
            _hit_value(hit, "document", "source_url"),
        )
    )
    return frag in haystack.lower().replace("\\", "/")


def score_question(
    question: Question, hits: list[dict[str, Any]], *, r3_threshold: int = R3_FLAG_THRESHOLD
) -> Score:
    """Score one answered question against its expectations.

    R2 requires the R1 hit: without the right document there is no "matching source" whose
    images[] could be judged.
    """
    total_images = sum(len(h.get("images") or []) for h in hits)
    r3_flagged = total_images > r3_threshold

    rank: int | None = None
    match: dict[str, Any] | None = None
    for i, hit in enumerate(hits, start=1):
        if hit_matches_doc(question.source, hit, question.doc):
            rank, match = i, hit
            break

    if match is None:
        return Score(
            r1_ok=False,
            r1_rank=None,
            r1_detail=f"'{question.doc}' not in the top {len(hits)}",
            r2_ok=False,
            r2_detail="source document not found (R1 missed)",
            r3_image_count=total_images,
            r3_flagged=r3_flagged,
        )

    r1_detail = f"rank {rank} ({question.doc})"
    images = [img for img in (match.get("images") or []) if isinstance(img, dict)]
    if not images:
        r2_ok, r2_detail = False, "the hit carries no images[]"
    elif question.images:
        names = [str(img.get("file_name") or "") for img in images]
        missing = [
            frag for frag in question.images if not any(frag.lower() in n.lower() for n in names)
        ]
        if missing:
            r2_ok = False
            r2_detail = (
                "expected image(s) missing: "
                + ", ".join(f"'{m}'" for m in missing)
                + f" (but {len(images)} other(s) present)"
            )
        else:
            r2_ok = True
            r2_detail = "expected image(s) present: " + ", ".join(f"'{f}'" for f in question.images)
    else:
        r2_ok, r2_detail = True, f"{len(images)} image(s) on the hit"

    return Score(
        r1_ok=True,
        r1_rank=rank,
        r1_detail=r1_detail,
        r2_ok=r2_ok,
        r2_detail=r2_detail,
        r3_image_count=total_images,
        r3_flagged=r3_flagged,
    )


def hits_from_payload(payload: dict[str, Any], top_k: int) -> list[dict[str, Any]]:
    """The ranked hits of a `POST /v1/search` response, at most `top_k`."""
    hits = payload.get("hits")
    if not isinstance(hits, list):
        raise AgentError("unexpected response format: 'hits' is not a list")
    return [h for h in hits if isinstance(h, dict)][:top_k]


# ---------------------------------------------------------------------------
# Live agents (stdlib urllib only: no httpx/requests in operator tools)
# ---------------------------------------------------------------------------


class AgentError(Exception):
    """The agent answered, but not usably (HTTP error, bad JSON, no hits list)."""


class AgentDown(Exception):
    """The agent cannot be reached at all (connection refused or timeout)."""


def fetch_hits(text: str, *, endpoint: str, top_k: int, timeout: float) -> list[dict[str, Any]]:
    """Ask one live agent and return its ranked hits."""
    url = f"{endpoint.rstrip('/')}/v1/search"
    request = urllib.request.Request(
        url,
        data=json.dumps({"query": text, "top_k": top_k}).encode("utf-8"),
        headers={"Accept": "application/json", "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        raise AgentError(f"HTTP {exc.code} on {url}") from exc
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as exc:
        reason = getattr(exc, "reason", None) or exc
        raise AgentDown(f"{url}: {reason}") from exc
    try:
        parsed = json.loads(body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise AgentError(f"no valid JSON from {url}: {exc}") from exc
    if not isinstance(parsed, dict):
        raise AgentError(f"unexpected response format from {url}")
    return hits_from_payload(parsed, top_k)


def default_endpoint(root: Path, source: str) -> str:
    """Loopback endpoint of a source, from that agent's `server.host` and `server.port`."""
    server = load_agent_config(root, source).data.get("server")
    if not isinstance(server, dict) or not server.get("port"):
        return ""
    return f"http://{server.get('host') or '127.0.0.1'}:{server['port']}"


# ---------------------------------------------------------------------------
# Evaluation loop
# ---------------------------------------------------------------------------

# Result.status values.
STATUS_SCORED = "scored"
STATUS_SKIPPED = "skipped"
STATUS_UNREACHABLE = "unreachable"
STATUS_ERROR = "error"


@dataclass
class Result:
    """Outcome for one dataset entry."""

    question: Question
    status: str
    reason: str = ""
    score: Score | None = None

    @property
    def evaluated(self) -> bool:
        """Counts toward the totals (that is, not a skipped template)."""
        return self.status != STATUS_SKIPPED

    @property
    def r1_ok(self) -> bool:
        return self.score is not None and self.score.r1_ok

    @property
    def r2_ok(self) -> bool:
        return self.score is not None and self.score.r2_ok


def run_evaluation(
    questions: list[Question],
    fetch: Callable[[str, str], list[dict[str, Any]]],
    *,
    top_k: int,
    r3_threshold: int = R3_FLAG_THRESHOLD,
) -> tuple[list[Result], dict[str, str]]:
    """Evaluate all questions; returns (results, unreachable sources).

    `fetch(source, question_text)` must return the ranked hits (already cut to `top_k`) or raise
    AgentDown/AgentError. It is injected so tests never touch the network. Once a source raises
    AgentDown, its remaining questions are marked unreachable without further calls.
    """
    results: list[Result] = []
    down: dict[str, str] = {}
    for question in questions:
        if question.template:
            results.append(Result(question, STATUS_SKIPPED, reason="template (template: true)"))
            continue
        if question.source in down:
            results.append(Result(question, STATUS_UNREACHABLE, reason="agent not reachable"))
            continue
        try:
            hits = fetch(question.source, question.question)
        except AgentDown as exc:
            down[question.source] = str(exc)
            results.append(Result(question, STATUS_UNREACHABLE, reason="agent not reachable"))
            continue
        except AgentError as exc:
            results.append(Result(question, STATUS_ERROR, reason=f"agent error: {exc}"))
            continue
        score = score_question(question, hits, r3_threshold=r3_threshold)
        results.append(Result(question, STATUS_SCORED, score=score))
    return results, down


def all_passed(results: list[Result]) -> bool:
    """Exit code rule: every evaluated (non-template) question passes R1."""
    return all(r.r1_ok for r in results if r.evaluated)


def summarize(results: list[Result]) -> dict[str, Any]:
    """Aggregate counts and percentages, overall and per source."""

    def bucket(rs: list[Result]) -> dict[str, Any]:
        evaluated = [r for r in rs if r.evaluated]
        r1 = sum(1 for r in evaluated if r.r1_ok)
        r2 = sum(1 for r in evaluated if r.r2_ok)
        n = len(evaluated)
        return {
            "questions": n,
            "r1_ok": r1,
            "r1_pct": round(100.0 * r1 / n, 1) if n else None,
            "r2_ok": r2,
            "r2_pct": round(100.0 * r2 / n, 1) if n else None,
        }

    per_source = {
        source: bucket([r for r in results if r.question.source == source]) for source in SOURCES
    }
    summary = bucket(results)
    summary["per_source"] = per_source
    summary["skipped"] = sum(1 for r in results if not r.evaluated)
    return summary


# ---------------------------------------------------------------------------
# Reporting (console output plus optional JSON)
# ---------------------------------------------------------------------------


def _pct(value: float | None) -> str:
    return "-" if value is None else f"{value:.0f}%"


def print_report(
    results: list[Result], down: dict[str, str], endpoints: dict[str, str], top_k: int
) -> None:
    """Per-question verdicts plus the summary table."""
    for r in results:
        q = r.question
        print(f"[{q.source}] {q.id}")
        if r.status == STATUS_SKIPPED:
            print(f"  SKIPPED - {r.reason}")
            continue
        print(f"  question: {q.question}")
        if r.status in (STATUS_UNREACHABLE, STATUS_ERROR):
            print(f"  R1 findability : MISS - {r.reason}")
            print(f"  R2 image       : MISS - {r.reason}")
            continue
        s = r.score
        assert s is not None  # STATUS_SCORED always carries a score
        print(f"  R1 findability : {'OK' if s.r1_ok else 'MISS'} - {s.r1_detail}")
        print(f"  R2 image       : {'OK' if s.r2_ok else 'MISS'} - {s.r2_detail}")
        flag = (
            f" - SUSPICIOUSLY MANY, possible boilerplate leak (threshold {R3_FLAG_THRESHOLD})"
            if s.r3_flagged
            else ""
        )
        print(f"  R3 boilerplate : {s.r3_image_count} image(s) in the top {top_k}{flag}")

    summary = summarize(results)
    print()
    print("Summary (templates not counted):")
    print(f"  {'source':<12} {'questions':>9} {'R1 OK':>12} {'R2 OK':>12}")
    rows = [*summary["per_source"].items(), ("total", summary)]
    for name, b in rows:
        r1 = f"{b['r1_ok']} ({_pct(b['r1_pct'])})" if b["questions"] else "-"
        r2 = f"{b['r2_ok']} ({_pct(b['r2_pct'])})" if b["questions"] else "-"
        print(f"  {name:<12} {b['questions']:>9} {r1:>12} {r2:>12}")
    if summary["skipped"]:
        print(f"  Skipped templates: {summary['skipped']}; fill them in (see eval/README.md)")
    for source, reason in down.items():
        print(
            f"  NOT REACHABLE: {source}. Start the {source} agent at {endpoints[source]} and "
            f"run again. ({reason})"
        )


def to_json_payload(
    results: list[Result],
    down: dict[str, str],
    *,
    dataset: Path,
    top_k: int,
    timeout: float,
) -> dict[str, Any]:
    """Machine-readable run result, for trend comparison between runs."""
    entries = []
    for r in results:
        entry: dict[str, Any] = {
            "id": r.question.id,
            "source": r.question.source,
            "question": r.question.question,
            "status": r.status,
        }
        if r.reason:
            entry["reason"] = r.reason
        if r.score is not None:
            entry["r1"] = {
                "ok": r.score.r1_ok,
                "rank": r.score.r1_rank,
                "detail": r.score.r1_detail,
            }
            entry["r2"] = {"ok": r.score.r2_ok, "detail": r.score.r2_detail}
            entry["r3"] = {
                "image_count": r.score.r3_image_count,
                "suspicious": r.score.r3_flagged,
            }
        entries.append(entry)
    return {
        "timestamp": datetime.now(UTC).isoformat(timespec="seconds"),
        "dataset": str(dataset),
        "top_k": top_k,
        "timeout": timeout,
        "passed": all_passed(results),
        "unreachable": down,
        "results": entries,
        "summary": summarize(results),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main() -> int:
    root = default_root()
    parser = argparse.ArgumentParser(
        description=(
            "Score the media evaluation set against the live loopback agents: R1 findability, "
            "R2 image on the hit, R3 boilerplate leak."
        )
    )
    parser.add_argument(
        "--dataset",
        default=str(root / "eval" / DEFAULT_DATASET_NAME),
        help=f"Path to the question set (default: eval/{DEFAULT_DATASET_NAME}).",
    )
    parser.add_argument(
        "--source",
        default=",".join(SOURCES),
        help=f"Comma-separated subset of: {', '.join(SOURCES)}",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help=f"The document must appear among this many hits (1 to {TOP_K_MAX}, default: 5).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=120.0,
        help="Timeout in seconds per agent call (default: 120).",
    )
    parser.add_argument(
        "--json",
        metavar="PATH",
        default=None,
        help="Write the machine-readable result to this path (for trend comparison).",
    )
    for source in SOURCES:
        default_url = default_endpoint(root, source)
        parser.add_argument(
            f"--endpoint-{source}",
            metavar="URL",
            default=default_url,
            help=(
                f"Endpoint of the {source} agent "
                f"(default: server.host and server.port from its configuration"
                f"{f', now {default_url}' if default_url else ''})."
            ),
        )
    args = parser.parse_args()
    if not 1 <= args.top_k <= TOP_K_MAX:
        parser.error(f"--top-k must be between 1 and {TOP_K_MAX}")

    selected = [s.strip() for s in args.source.split(",") if s.strip()]
    unknown = [s for s in selected if s not in SOURCES]
    if unknown:
        parser.error(f"unknown source(s): {', '.join(unknown)} (choose from: {', '.join(SOURCES)})")

    endpoints = {source: getattr(args, f"endpoint_{source}") for source in SOURCES}
    missing = [s for s in selected if not endpoints[s]]
    if missing:
        parser.error(
            f"no endpoint known for: {', '.join(missing)}; "
            f"pass --endpoint-<source> or configure server.port for the agent"
        )

    dataset_path = Path(args.dataset)
    try:
        questions = load_dataset(dataset_path)
    except DatasetError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    questions = [q for q in questions if q.source in selected]
    if not questions:
        print(f"No questions for source(s) {', '.join(selected)} in {dataset_path}.")
        return 0

    print(
        f"Media evaluation - {dataset_path} - top-k {args.top_k} - source(s): {', '.join(selected)}"
    )
    print()

    def fetch(source: str, text: str) -> list[dict[str, Any]]:
        return fetch_hits(text, endpoint=endpoints[source], top_k=args.top_k, timeout=args.timeout)

    results, down = run_evaluation(questions, fetch, top_k=args.top_k)
    print_report(results, down, endpoints, args.top_k)

    if args.json:
        payload = to_json_payload(
            results, down, dataset=dataset_path, top_k=args.top_k, timeout=args.timeout
        )
        json_path = Path(args.json)
        json_path.parent.mkdir(parents=True, exist_ok=True)
        json_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\nJSON result written to {json_path}")

    evaluated = [r for r in results if r.evaluated]
    print()
    if not evaluated:
        print(
            "Only templates found, so nothing was scored. Fill in the dataset (see eval/README.md)."
        )
        return 0
    if all_passed(results):
        print("Every filled-in question passes R1: OCR retrieval is sufficient for this set.")
        return 0
    print("Not every filled-in question passes R1; see the MISS lines above.")
    return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        # Aborting is harmless: no agent state is touched, a partial run simply reports nothing.
        print("Interrupted.")
        sys.exit(130)
