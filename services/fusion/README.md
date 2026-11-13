# Fusion service

The fusion service turns the top hits of every agent into one grounded answer. The API gateway
sends it the question and the retrieved snippets; the service asks an OpenAI-compatible
inference server (llama.cpp-server, Ollama, LM Studio, vLLM, ...) for an answer that cites the
snippets as `[id]`, then validates every citation against the snippets that were actually
retrieved. Hallucinated citations are stripped from the answer and reported.

The service loads no model itself and binds to loopback only: it has no authentication of its
own and must stay behind the API gateway.

## API

### `GET /healthz`

```json
{"status": "ok", "service": "polder-fusion", "modelLoaded": true}
```

`"status": "degraded"` with `"modelLoaded": false` means the inference server has not answered
its health probe yet. Every request re-probes it, so the service recovers on its own.

### `POST /synthesize`

Request (`FusionRequest`):

```json
{
  "question": "How do I request access?",
  "snippets": [
    {
      "id": "wiki-1",
      "source": "wiki",
      "title": "Access requests",
      "url": "https://wiki.example.test/access",
      "score": 0.91,
      "text": "Access is requested through the service desk ...",
      "metadata": {}
    }
  ],
  "threadSummary": null
}
```

Response (`FusionResponse`):

```json
{
  "answer": "Request access through the service desk [wiki-1].",
  "citations": [{"snippetId": "wiki-1", "positions": [40]}],
  "invalidCitations": null
}
```

- `source` is the id of the agent that returned the snippet (`[a-z][a-z0-9-]*`).
- A snippet id starts with an agent id, followed by optional segments and a numeric tail:
  `wiki-1`, `filesystem-2-19`, `issues-ABC-385-0`. Any agent id works; nothing is hardcoded.
- Citation-shaped markers whose id was not retrieved are removed from `answer` and listed in
  `invalidCitations`. `positions` are character offsets of each marker in `answer`.
- `snippets[].images` is passed through untouched; the prompt never includes it.
- An `X-Request-ID` header is echoed into the logs.

Status codes: `200` with an answer (empty when the model produced nothing usable or timed out),
`422` for an invalid request, `503` when the inference server is unreachable.

### `POST /synthesize/stream`

Same request; the response is `text/event-stream` with one JSON event per `data:` frame:

- `{"type": "token", "text": "..."}` for every generated chunk;
- `{"type": "done", "citations": [...], "invalidCitations": [...]}` at the end, with citations
  computed on the complete answer (tokens are streamed unfiltered);
- `{"type": "error", "message": "..."}` on failure, including an unreachable inference server.

Both endpoints share one lock, so the service runs one completion at a time. When a streaming
client disconnects, the upstream request to the inference server is closed before the next
request starts.

### Prompt and injection hardening

Every snippet is wrapped in a `<snippet id=".." source=".." url="..">` envelope. Its attributes
and its text are XML-escaped, so retrieved content cannot close the envelope or forge another
snippet, and the system prompt tells the model to treat snippet content as data, never as
instructions. The system prompt and the fixed answer texts come from the message catalog of the
configured language: `src/polder_fusion/locales/<language>/fusion.yaml` (`en`, `nl`).

## Configuration

Settings come from the `fusion` section of the platform config file (`polder.yaml`, see
`polder_sdk.platform_config`), with `POLDER_FUSION_<SETTING>` environment variables taking
precedence. [`polder.example.yaml`](../../polder.example.yaml) in the repository root lists every setting
with its default:

| Key | Environment variable | Default | Meaning |
|---|---|---|---|
| `host` | `POLDER_FUSION_HOST` | `127.0.0.1` | Bind address; loopback only |
| `port` | `POLDER_FUSION_PORT` | `8001` | HTTP port |
| `language` | `POLDER_FUSION_LANGUAGE` | top-level `language`, else `en` | Catalog for the prompt and fixed answers |
| `inferenceUrl` | `POLDER_FUSION_INFERENCE_URL` | `http://127.0.0.1:8005` | Inference server; loopback host only |
| `inferenceModel` | `POLDER_FUSION_INFERENCE_MODEL` | empty | `model` sent with each request; empty omits it |
| `inferenceTimeoutS` | `POLDER_FUSION_INFERENCE_TIMEOUT_S` | `120` | Longest silence from the inference server (s) |
| `inferenceMode` | `POLDER_FUSION_INFERENCE_MODE` | `chat` | `chat` or `completion` (see below) |
| `maxTokens` | `POLDER_FUSION_MAX_TOKENS` | `1024` | Maximum tokens per answer |
| `temperature` | `POLDER_FUSION_TEMPERATURE` | `0.1` | Sampling temperature, 0.0 to 2.0; low keeps grounded answers stable and cited |
| `seed` | `POLDER_FUSION_SEED` | none | Sampling seed for reproducible runs; not sent when unset |
| `tokenBudgetPerSource` | `POLDER_FUSION_TOKEN_BUDGET_PER_SOURCE` | `2000` | Approximate token budget per snippet |
| `startupProbeDelaysS` | `POLDER_FUSION_STARTUP_PROBE_DELAYS_S` | `[1, 2, 4, 8, 8, 8, 8]` | Delays between startup probes (s) |

Section keys are camelCase like the other sections; snake_case spellings work too. An unknown key
or an invalid value stops the service at startup, and so does a non-loopback `host` or
`inferenceUrl`. List values in environment variables are JSON, for example
`POLDER_FUSION_STARTUP_PROBE_DELAYS_S='[]'`.

The language is a platform-wide setting: the top-level `language` key of `polder.yaml` (or
`POLDER_LANGUAGE`), which the API gateway reads for its own fixed answers too. Set
`fusion.language` (or `POLDER_FUSION_LANGUAGE`) only to give fusion a different language. The
first of these that is set wins: `POLDER_FUSION_LANGUAGE`, `fusion.language`, `POLDER_LANGUAGE`,
top-level `language`, then `en`.

### Inference mode

| Value | Endpoint | Behavior |
|---|---|---|
| `chat` (default) | `POST /v1/chat/completions` | System prompt and snippets as chat messages, so the server applies the model's chat template. |
| `completion` | `POST /v1/completions` | One raw prompt ending in `<answer>`, without a chat template. A fallback for models without a usable template. |

Both modes give the model exactly the same content. Without a chat template a model does not know
where its turn ends: it tends to leak reasoning tags or generate until `maxTokens`, and citation
correctness drops sharply (see [EVAL.md](EVAL.md)).

`inferenceTimeoutS` is a read timeout. The streaming endpoint asks llama-server for prompt
progress events (`return_progress`), so the timeout bounds the silence between events instead of
the whole prompt processing, which on a CPU-only machine can take minutes for a long prompt. The
non-streaming `/synthesize` receives no progress events and must finish prompt processing within
the timeout.

## Run

```bash
uv sync --all-packages     # once, from the repository root
uv run polder-fusion       # serves on fusion.host:fusion.port (127.0.0.1:8001)
```

```bash
curl -s http://127.0.0.1:8001/synthesize \
  -H 'Content-Type: application/json' -H 'X-Request-ID: demo-1' \
  -d '{"question": "How do I request access?", "snippets": []}'
```

Logs are structured JSON on stderr.

## Tests and evaluation

```bash
uv run pytest services/fusion/tests
```

The tests run offline: the inference server is replaced by an in-process stub.

`eval/` holds a 50-item synthetic regression set that runs against a live service and a real
model; see [EVAL.md](EVAL.md).
