#!/usr/bin/env python3
"""Operator tool: numeric parity check for a shared embedding server.

Before any agent may set `embeddings.service_url` (and before the shared embedding server in
tools/run-all.yaml is enabled), this script must PASS. It encodes about 20 sentences twice:

  1. locally via sentence-transformers (default BAAI/bge-m3, device=cpu,
     normalize_embeddings=True): the reference that built the FAISS indices;
  2. via the running llama.cpp embedding server (the GGUF conversion of the same model,
     OpenAI-compatible /v1/embeddings).

Short queries are only half the story. A query is far shorter than `max_seq_length`, so neither
engine truncates and they trivially agree. CORPUS chunks (up to `embeddings.chunk_max_chars`,
2000 by default) are longer than the window, and there the two engines disagree about *where to
cut*: sentence-transformers stops at `max_seq_length` tokens, while the llama.cpp server embeds
everything up to its `--ctx-size` (2048). This script therefore also checks long texts, twice:

  * RAW      - the whole chunk posted as-is. Expected to FAIL parity; it is printed to show
               how large the divergence really is.
  * CUT      - the chunk cut on the model's own token boundary first, which is what
               `embeddings.service_for_rebuild` does in the agents
               (polder_sdk.embedding_client.TokenWindowTruncator).

It reports the cosine similarity per text plus a dimension check (1024) and exits 0 on PASS
(minimum cosine >= 0.995 for the short queries AND for the token-truncated long texts) or 1 on
FAIL. A failing run means the GGUF conversion or the server flags do NOT reproduce the
sentence-transformers embeddings, and retrieval against the existing FAISS indices would
degrade: keep the service disabled in that case.

Run it from the project root, in an environment that has sentence-transformers (for example
`uv run --package polder-agent-confluence --extra local-models python ...`):

    uv run python tools/verify-embedding-parity.py --agent confluence

`--agent` reads `embeddings.service_url`, `model`, `max_seq_length`, and `chunk_max_chars` from
that agent's configuration. `--max-seq-length` MUST match the agent you are about to enable, and
agents can differ, so run the script once per distinct value before you turn
`service_for_rebuild` on. Explicit flags override the configuration.

The test sentences are hardcoded on purpose, and English only: this operator tool never reads
agent data or exports. If your corpus uses another language, add representative phrases with
`--sentences-file` (one sentence per line); a multilingual model should agree on those too.
"""

from __future__ import annotations

# === The environment block below MUST run before numpy, torch, or sentence-transformers load.
# Those heavy imports therefore happen inside main(), after argument parsing, which also keeps
# `--help` usable in an environment without them. ===
import argparse
import contextlib
import multiprocessing
import os
import platform
from pathlib import Path
from typing import TYPE_CHECKING, Any

if platform.system() == "Darwin":
    os.environ["OBJC_DISABLE_INITIALIZE_FORK_SAFETY"] = "YES"
    os.environ["no_proxy"] = "*"
    with contextlib.suppress(RuntimeError):
        multiprocessing.set_start_method("spawn")

os.environ["LOKY_MAX_CPU_COUNT"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"
os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
# Offline-first: without this the Hugging Face Hub is contacted to check the cached model for
# updates, which is harmless on a networked box but a hang on an air-gapped one. setdefault, so
# a one-time bootstrap can still pass HF_HUB_OFFLINE=0.
os.environ.setdefault("HF_HUB_OFFLINE", "1")

from agent_discovery import default_root, discover_agents, load_agent_config

if TYPE_CHECKING:
    import numpy as np
    from sentence_transformers import SentenceTransformer

    from polder_sdk.embedding_client import EmbeddingClient

# Fallbacks when neither a flag nor an agent configuration provides a value.
DEFAULT_URL = "http://127.0.0.1:8010"
DEFAULT_MODEL = "BAAI/bge-m3"
DEFAULT_THRESHOLD = 0.995
EXPECTED_DIM = 1024
DEFAULT_MAX_SEQ_LENGTH = 512
DEFAULT_CHUNK_MAX_CHARS = 2000

# About 20 sentences, hardcoded on purpose: this operator tool must never read agent data or
# exports. The mix covers the kinds of text the bundled sample corpus (examples/corpus) holds:
# HR and expense policy, onboarding, an on-call runbook, a product FAQ, IT phrasing, short
# keyword-style queries, and a few longer sentences.
SENTENCES: list[str] = [
    "How many vacation days does an employee accrue on a 32-hour work week?",
    "What is the daily meal allowance when travelling for work?",
    "Which expenses need written pre-approval from the department lead?",
    "How do I submit a receipt in the expense portal?",
    "Can you summarize the onboarding procedure for new employees?",
    "Where can I find the manual for requesting a VPN account?",
    "How do I reset the admin password of the staging environment?",
    "What should I do on my first day at the office?",
    "How long does the free trial last, and is a payment card needed?",
    "Can a schedule be exported as CSV or as a calendar file?",
    "How many requests per minute does the REST API allow for one workspace?",
    "The nightly pipeline fails with a timeout in the extraction step.",
    "What is the escalation path for a priority-one incident on the production platform?",
    "Who must acknowledge the pager within ten minutes, and who takes over after that?",
    "How do I report a suspected security incident?",
    "Please summarize the open tickets for the migration project.",
    "Which firewall rules must be requested for the new office scanners?",
    "The shared printer on the second floor prints misaligned pages since the update.",
    "Explain the difference between the acceptance and production deployment.",
    "user management authorization matrix",
    "on-call rotation handover checklist",
]


# Paragraph fragments used to synthesize long corpus-like chunks. Hardcoded for the same reason
# as SENTENCES. The register mirrors chunk text from the sample corpus: policy prose, procedure
# steps, and an IT paragraph.
_PARAGRAPH_POOL: list[str] = [
    "Every employee can claim travel expenses within the limits of this policy, and uploads a "
    "photo of each receipt to the expense portal within thirty days of the purchase.",
    "A single expense above the approval threshold needs written pre-approval from the "
    "department lead before anything is bought, and the approval is attached to the claim.",
    "A new colleague receives a laptop, an access badge, and an explanation of the "
    "authorization model on the first day; later changes go through a request to the IT desk.",
    "The on-call rotation is weekly. The primary engineer carries the pager, and a secondary "
    "takes over when the primary does not acknowledge a page within the agreed response time.",
    "A security incident is reported to the security mailbox as soon as it is noticed, with a "
    "short description, the affected systems, and the time it was first observed.",
    "The nightly extraction job writes its checkpoint to the staging database before the "
    "transformation step starts, so a restart never reprocesses a partition that already "
    "completed successfully.",
    "A workspace supports a fixed number of staff members; larger organizations get several "
    "workspaces that share one invoice, and schedules can be exported as CSV or iCal files.",
    "Vacation is requested in the HR portal at least two weeks in advance, and the number of "
    "days is calculated pro rata for part-time contracts.",
]


def _synthetic_chunk(title: str, target_chars: int) -> str:
    """Build one chunk-shaped text of roughly `target_chars` characters.

    Mirrors how the agents build a chunk: a '### title' header followed by paragraph prose.
    Only the length matters for the truncation question.
    """
    parts = [f"### {title}", ""]
    length = sum(len(p) + 2 for p in parts)
    i = 0
    while length < target_chars:
        para = _PARAGRAPH_POOL[i % len(_PARAGRAPH_POOL)]
        parts.append(f"{para} (paragraph {i + 1})")
        length += len(parts[-1]) + 2
        i += 1
    return "\n\n".join(parts)


def _long_texts(chunk_max_chars: int) -> list[tuple[str, str]]:
    """(label, text) pairs at and well beyond the agents' chunk size."""
    return [
        ("chunk at chunk_max_chars", _synthetic_chunk("Expense rules", chunk_max_chars)),
        (
            "chunk at 50% of chunk_max_chars",
            _synthetic_chunk("On-call rotation", chunk_max_chars // 2),
        ),
        (
            "chunk at 2x chunk_max_chars",
            _synthetic_chunk("Combustion plant emissions", chunk_max_chars * 2),
        ),
        (
            "chunk at 4x chunk_max_chars",
            _synthetic_chunk("Onboarding and authorizations", chunk_max_chars * 4),
        ),
    ]


def _cosine(a: np.ndarray, b: np.ndarray) -> float:
    """Cosine similarity of two 1-D vectors (safe against zero norms)."""
    import numpy as np

    denom = float(np.linalg.norm(a)) * float(np.linalg.norm(b))
    if denom == 0.0:
        return 0.0
    return float(np.dot(a, b) / denom)


def _agent_defaults(agent: str) -> dict[str, Any]:
    """The `embeddings` section of the chosen agent's configuration (empty without --agent)."""
    if not agent:
        return {}
    section = load_agent_config(default_root(), agent).data.get("embeddings")
    return section if isinstance(section, dict) else {}


def main() -> int:
    agents = discover_agents(default_root())
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--agent",
        default="",
        choices=["", *agents],
        help="Take the embedding settings from this agent's configuration.",
    )
    parser.add_argument("--url", default="", help="Base URL of the embedding server.")
    parser.add_argument("--model", default="", help="Reference sentence-transformers model.")
    parser.add_argument(
        "--threshold",
        type=float,
        default=DEFAULT_THRESHOLD,
        help=f"Minimum cosine for PASS (default: {DEFAULT_THRESHOLD}).",
    )
    parser.add_argument(
        "--max-seq-length",
        type=int,
        default=0,
        help=(
            "embeddings.max_seq_length of the agent you want to enable "
            f"(default: from --agent, else {DEFAULT_MAX_SEQ_LENGTH})."
        ),
    )
    parser.add_argument(
        "--chunk-max-chars",
        type=int,
        default=0,
        help=(
            "embeddings.chunk_max_chars of the agent "
            f"(default: from --agent, else {DEFAULT_CHUNK_MAX_CHARS})."
        ),
    )
    parser.add_argument(
        "--sentences-file",
        default="",
        help="Extra test sentences, one per line, added to the built-in set.",
    )
    args = parser.parse_args()

    import numpy as np
    import torch
    from sentence_transformers import SentenceTransformer

    from polder_sdk.embedding_client import EmbeddingClient, EmbeddingServiceError

    torch.set_num_threads(1)  # prevents torch from forking internally

    defaults = _agent_defaults(args.agent)
    args.url = args.url or str(defaults.get("service_url") or DEFAULT_URL)
    args.model = args.model or str(defaults.get("model") or DEFAULT_MODEL)
    args.max_seq_length = args.max_seq_length or int(
        defaults.get("max_seq_length") or DEFAULT_MAX_SEQ_LENGTH
    )
    args.chunk_max_chars = args.chunk_max_chars or int(
        defaults.get("chunk_max_chars") or DEFAULT_CHUNK_MAX_CHARS
    )

    sentences = list(SENTENCES)
    if args.sentences_file:
        extra = Path(args.sentences_file).read_text(encoding="utf-8").splitlines()
        sentences.extend(line.strip() for line in extra if line.strip())

    print(f"[parity] Embedding server: {args.url}")
    client = EmbeddingClient(args.url, timeout_s=120.0)
    if not client.is_healthy():
        print(f"[parity] ERROR: the embedding server at {args.url} is not healthy or not running.")
        print("[parity] Start it first (see tools/run-all.yaml), for example:")
        print(
            "[parity]   llama-server --model <bge-m3 GGUF> --host 127.0.0.1 --port <port> "
            "--embedding --pooling cls --ctx-size 2048 --batch-size 2048 --ubatch-size 2048"
        )
        return 1

    print(f"[parity] Fetching server embeddings for {len(sentences)} sentences...")
    try:
        remote_raw = client.encode(sentences)
    except EmbeddingServiceError as exc:
        print(f"[parity] ERROR: server encode failed: {exc}")
        return 1
    remote = np.asarray(remote_raw, dtype="float32")

    print(f"[parity] Loading the reference model: {args.model} (device=cpu, offline)...")
    # local_files_only mirrors what the agents do: the reference model must come from the local
    # Hugging Face cache, never from a download. Otherwise this tool could silently validate
    # against a different revision than the agents embed with.
    model = SentenceTransformer(args.model, device="cpu", local_files_only=True)
    # Exactly the same window the agent uses: this decides the comparison for long texts.
    model.max_seq_length = args.max_seq_length
    print(f"[parity] max_seq_length={model.max_seq_length}, chunk_max_chars={args.chunk_max_chars}")
    local = model.encode(
        sentences,
        normalize_embeddings=True,
        batch_size=8,
        convert_to_numpy=True,
        show_progress_bar=False,
    ).astype("float32")

    print()
    print("=== 1. SHORT TEXTS (query encoding) " + "=" * 64)
    print(f"{'#':>3}  {'cosine':>8}  {'dim(st)':>7}  {'dim(gguf)':>9}  sentence")
    print("-" * 100)
    cosines: list[float] = []
    dim_ok = True
    for i, sentence in enumerate(sentences):
        cos = _cosine(local[i], remote[i])
        cosines.append(cos)
        d_local, d_remote = int(local[i].shape[0]), int(remote[i].shape[0])
        if d_local != EXPECTED_DIM or d_remote != EXPECTED_DIM:
            dim_ok = False
        preview = sentence if len(sentence) <= 60 else sentence[:57] + "..."
        print(f"{i + 1:>3}  {cos:>8.5f}  {d_local:>7}  {d_remote:>9}  {preview}")

    min_cos = min(cosines)
    mean_cos = float(np.mean(cosines))
    print("-" * 100)
    print(f"[parity] dimension check (expected {EXPECTED_DIM}): {'OK' if dim_ok else 'FAIL'}")
    print(
        f"[parity] short: cosine  min={min_cos:.5f}  mean={mean_cos:.5f}  "
        f"threshold={args.threshold}"
    )

    long_min_raw, long_min_cut = _check_long_texts(client=client, model=model, args=args)
    if long_min_cut is None:
        return 1

    print()
    print("=== VERDICT " + "=" * 88)
    short_ok = dim_ok and min_cos >= args.threshold
    long_ok = long_min_cut >= args.threshold
    print(
        f"[parity] short texts       : min cosine {min_cos:.5f}  {'PASS' if short_ok else 'FAIL'}"
    )
    print(
        f"[parity] long texts, RAW   : min cosine {long_min_raw:.5f}  "
        "(informational: this is why the rebuild must NOT send text raw)"
    )
    print(
        f"[parity] long texts, CUT   : min cosine {long_min_cut:.5f}  "
        f"{'PASS' if long_ok else 'FAIL'}"
    )

    if short_ok and long_ok:
        print(
            "[parity] RESULT: PASS. The GGUF embeddings match sentence-transformers numerically, "
            "also for chunks longer than the model window (provided they are cut on the "
            "tokenizer boundary)."
        )
        print(
            "[parity] You may now enable the shared embedding server in tools/run-all.yaml, "
            "set embeddings.service_url per agent, and on the ingest machine set "
            "embeddings.service_for_rebuild: true."
        )
        return 0
    if short_ok and not long_ok:
        print(
            "[parity] RESULT: FAIL on the long texts. Leave embeddings.service_for_rebuild on "
            "false. Query encoding through service_url may stay, but corpus vectors produced by "
            "the server would deviate from what is in the shards now."
        )
        return 1
    print(
        "[parity] RESULT: FAIL. Keep the shared embedding server OFF and leave "
        "embeddings.service_url empty; retrieval would degrade against the existing FAISS "
        "indices."
    )
    return 1


def _check_long_texts(
    *, client: EmbeddingClient, model: SentenceTransformer, args: argparse.Namespace
) -> tuple[float, float | None]:
    """Compare long, chunk-shaped texts raw and token-truncated.

    Returns ``(min_cosine_raw, min_cosine_truncated)``; the second value is None when the
    server could not encode the texts, which the caller treats as a hard failure.
    """
    import numpy as np

    from polder_sdk.embedding_client import EmbeddingServiceError, TokenWindowTruncator

    truncate = TokenWindowTruncator(model.tokenizer, args.max_seq_length)
    cases = _long_texts(args.chunk_max_chars)

    raw_texts = [text for _label, text in cases]
    cut_texts = [truncate(text) for text in raw_texts]

    print()
    print("=== 2. LONG TEXTS (corpus chunks) " + "=" * 66)
    print(
        "[parity] sentence-transformers cuts at max_seq_length TOKENS; the llama server only "
        "cuts at --ctx-size."
    )
    print(
        "[parity] 'RAW' = the whole chunk sent, 'CUT' = first cut on the tokenizer boundary "
        "(what service_for_rebuild does)."
    )

    try:
        remote_raw = np.asarray(client.encode(raw_texts), dtype="float32")
        remote_cut = np.asarray(client.encode(cut_texts), dtype="float32")
    except EmbeddingServiceError as exc:
        print(f"[parity] ERROR: server encode of the long texts failed: {exc}")
        print(
            "[parity] A 500 here usually means the chunk does not fit in --ctx-size; that is "
            "exactly why the rebuild cuts first."
        )
        return 0.0, None

    local = model.encode(
        raw_texts,
        normalize_embeddings=True,
        batch_size=4,
        convert_to_numpy=True,
        show_progress_bar=False,
    ).astype("float32")

    print()
    print(f"{'#':>3}  {'chars':>6}  {'tokens':>7}  {'cos RAW':>8}  {'cos CUT':>8}  text")
    print("-" * 100)
    raw_cosines: list[float] = []
    cut_cosines: list[float] = []
    for i, (label, text) in enumerate(cases):
        cos_raw = _cosine(local[i], remote_raw[i])
        cos_cut = _cosine(local[i], remote_cut[i])
        raw_cosines.append(cos_raw)
        cut_cosines.append(cos_cut)
        n_tokens = len(model.tokenizer.encode(text, add_special_tokens=True))
        print(
            f"{i + 1:>3}  {len(text):>6}  {n_tokens:>7}  {cos_raw:>8.5f}  {cos_cut:>8.5f}  {label}"
        )
    print("-" * 100)
    return min(raw_cosines), min(cut_cosines)


if __name__ == "__main__":
    raise SystemExit(main())
