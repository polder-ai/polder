# Rerank service

`polder-rerank` is a small local FastAPI service that scores candidate snippets from several
agents against the user's question with a **cross-encoder**. Scores from different agents are not
comparable on their own; the reranker puts all hits on one scale, and the gateway forwards only the
top-K to the fusion service.

It runs fully offline once the model is in the local Hugging Face cache and binds to loopback only
(`127.0.0.1:8004` by default).

## Install and run

From the repository root:

```bash
uv sync --all-packages --extra model   # `model` adds torch and sentence-transformers (large)
uv run polder-rerank
```

Without the `model` extra the service still starts, but reports `status: "degraded"` and answers
`POST /rerank` with 503. The gateway then falls back to the unranked order.

The service never downloads models at runtime: it sets `HF_HUB_OFFLINE=1` unless you set it
yourself. Fetch the model once, explicitly, into the Hugging Face cache (`~/.cache/huggingface/`);
the default is named under [Model and licenses](#model-and-licenses):

```bash
uv run hf download <modelName>
```

## Endpoints

### `GET /healthz`

```json
{ "status": "ok", "service": "polder-rerank", "modelLoaded": true }
```

`"status": "degraded"` with `"modelLoaded": false` means the model could not be loaded. The log
line `rerank_model_missing` carries the reason.

### `POST /rerank`

```json
{
  "query": "What is the retention policy?",
  "documents": [
    { "id": "doc-1", "text": "The policy states that ..." },
    { "id": "doc-2", "text": "Release note 12 describes ..." }
  ],
  "topK": 5
}
```

`topK` is optional; without it the service returns `topKAfterRerank` documents. The response lists
the documents sorted by score, highest first:

```json
{ "ranked": [{ "id": "doc-1", "score": 7.42 }, { "id": "doc-2", "score": 2.10 }] }
```

Returns 503 while the model is not loaded. Requests are scored one at a time.

## Configuration

The service reads the `rerank` section of the platform config file (`polder.yaml` in the project
root, or the path in `POLDER_CONFIG`). Environment variables with the prefix `POLDER_RERANK_` win
over the file. See [`polder.example.yaml`](../../polder.example.yaml) in the repository root.

| YAML key | Environment variable | Default | Purpose |
|---|---|---|---|
| `host` | `POLDER_RERANK_HOST` | `127.0.0.1` | Bind address; must be a loopback address |
| `port` | `POLDER_RERANK_PORT` | `8004` | Bind port |
| `modelName` | `POLDER_RERANK_MODEL_NAME` | see [Model and licenses](#model-and-licenses) | Cross-encoder on the Hugging Face hub |
| `topKAfterRerank` | `POLDER_RERANK_TOP_K_AFTER_RERANK` | `5` | Documents returned when the request has no `topK` |
| `maxLength` | `POLDER_RERANK_MAX_LENGTH` | `512` | Maximum tokens per (query, document) pair |
| `torchNumThreads` | `POLDER_RERANK_TORCH_NUM_THREADS` | `0` | Torch threads; 0 = auto (1 on macOS, half the logical cores elsewhere) |

`rerank.enabled` is read by the API gateway: `false` skips the rerank step, so the unranked
fan-out order goes straight to fusion. It is useful for debugging and when you do not want every
request to try an unreachable service.

The gateway also reads the score cut after rerank (#449). The service itself returns the top
`topKAfterRerank` by score; the gateway then drops the snippets that score far below the best one,
before fusion:

| YAML key | Environment variable | Default | Purpose |
|---|---|---|---|
| `maxScoreGap` | `POLDER_RERANK_MAX_SCORE_GAP` | none (off) | Drop a snippet more than this below the best score of the question (a number >= 0) |
| `minSnippetScore` | `POLDER_RERANK_MIN_SNIPPET_SCORE` | none (off) | Drop a snippet scoring below this |
| `minSnippetsKept` | `POLDER_RERANK_MIN_SNIPPETS_KEPT` | `1` | The best this many snippets always stay |

The cut is a score difference, not a ratio: the default cross-encoder returns raw logits, which
can be negative, and a fixed logit difference means the same odds ratio anywhere on the scale.
The best snippet always stays, so the relevance gate of fusion (`fusion.minRerankScore`) sees the
same best score. The snippets of a project question and the chat's own files are never cut, and
nothing is cut when rerank fell back to the fan-out order (no scores). When the cut drops
snippets, the gateway logs their number and scores, never their text or the question. Both
thresholds ship off until a value is measured on hardware: see
[Evaluation](../../docs/operations/evaluation.md#score-cut-after-rerank).

The gateway reads one more key here, for repeated snippets (#531):

| YAML key | Environment variable | Default | Purpose |
|---|---|---|---|
| `dropRepeatedSnippets` | `POLDER_RERANK_DROP_REPEATED_SNIPPETS` | `false` | Drop a snippet that repeats a better-ranked one, so the next best takes its place; see [Evaluation](../../docs/operations/evaluation.md#repeated-snippets) |

On a memory-constrained host, switch to a smaller cross-encoder with `modelName`.

## Model and licenses

The default model is `cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`
(about 470 MB, multilingual), licensed **Apache-2.0** according to its
[model card](https://huggingface.co/cross-encoder/mmarco-mMiniLMv2-L12-H384-v1).

| Component | License |
|---|---|
| Default cross-encoder model | Apache-2.0 |
| sentence-transformers | Apache-2.0 |
| torch | BSD-3-Clause |

Polder does not ship model weights. The default model was trained on mMARCO,
a machine-translated version of a public passage-ranking dataset that has its own terms; check
them if your use case is sensitive to training-data licensing. If you change `modelName`, check the
license of the model you pick.

## Benchmark

With the service running, measure latency against a budget (exit code 0 when within budget):

```bash
uv run python -m polder_rerank.bench --passages 30 --rounds 5 --budget 3
```

If the budget is exceeded, raise `torchNumThreads` or lower `maxLength`.

## Tests

```bash
uv run pytest services/rerank/tests
```

The tests need neither torch nor model weights; they use a stub cross-encoder.

## Troubleshooting

- **`status: "degraded"`, "torch and sentence-transformers are not installed":** install the
  `model` extra (see above).
- **"failed to load cross-encoder":** the model is not in the local Hugging Face cache. Download
  it with `hf download <modelName>`, or start once with `HF_HUB_OFFLINE=0` to let the service
  fetch it.
- **High latency on the first request:** the model loads at startup. Wait for the
  `rerank_model_ready` log line before sending traffic.
