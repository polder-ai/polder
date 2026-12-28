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
{"status": "ok", "service": "polder-fusion", "modelLoaded": true, "seed": null, "temperature": 0.1}
```

`seed` and `temperature` are the service's `fusion.seed` and `fusion.temperature`; the evaluation
runner records them.

`"status": "degraded"` with `"modelLoaded": false` means that the inference server does not answer its
health probe now. `/healthz` asks it on every call, for at most a second, except while an answer is
being written. The service recovers on its own when the server comes back.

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
  "threadSummary": null,
  "persona": {"name": "Berta"},
  "language": "nl"
}
```

Response (`FusionResponse`):

```json
{
  "answer": "Request access through the service desk [wiki-1].",
  "citations": [{"snippetId": "wiki-1", "positions": [40]}],
  "invalidCitations": null,
  "uncited": false,
  "declined": false,
  "droppedSnippetIds": null,
  "finishReason": "stop"
}
```

- `source` is the id of the agent that returned the snippet (`[a-z][a-z0-9-]*`).
- A snippet id starts with an agent id, followed by optional segments and a numeric tail:
  `wiki-1`, `filesystem-2-19`, `issues-ABC-385-0`. Any agent id works; nothing is hardcoded.
- Citation-shaped markers whose id was not retrieved are removed from `answer` and listed in
  `invalidCitations`. `positions` are character offsets of each marker in `answer`.
- A retrieved id in parentheses, `(wiki-1)`, is rewritten as the marker `[wiki-1]`. So is a
  labeled id (see [Labeled ids](#labeled-ids)), `[Cite: wiki-1]` or `[handbook.html:wiki-1]`. A
  bracketed slug made from a title, `[access-request-form]` (lowercase letters and digits, three or more
  hyphen-separated parts), that is not a retrieved id becomes the citation of the one snippet it
  names (see [Title slugs](#title-slugs)); otherwise it is removed and listed in
  `invalidCitations`. Other bracketed text, such as `[see appendix]` or `[1]`, is left alone.
- Fenced code blocks (three or more backticks or tildes), Mermaid diagrams among them, are not
  repaired: nothing in them is repaired, removed, or counted as a citation. An answer whose only
  `[id]` is inside one is `uncited`.
- In fenced code and inline code, `&amp;`, `&lt;`, `&gt;`, and `&quot;` are turned back into `&`,
  `<`, `>`, and `"` when the prompt that was sent held that entity (see
  [Prompt and injection hardening](#prompt-and-injection-hardening)). Prose is left as written,
  except on a line with an unclosed backtick. `positions` are read after this.
- `uncited` is `true` when the answer, after all repairs, has no valid citation left, is not
  empty, is not a short identity answer (see [Assistant persona](#assistant-persona)), and is not
  `declined`. The web app then shows a note that the answer could not be linked to a source.
- `declined` is `true` when the whole answer says only that the sources do not hold what was asked
  (see [Declines](#declines)). The API gateway then adds no note about the documents the answer
  used. The relevance-gate answer is always `declined`, and never `uncited`.
- `droppedSnippetIds` lists the snippets left out of the prompt, or is `null` when the model read
  every snippet. Fusion treats `snippets` as ranked, best first. When `contextBudgetTokens` cannot
  give each snippet at least `minTokenBudgetPerSource` tokens, the snippets at the end of the list
  are left out instead of cutting every excerpt shorter. The model never reads them, so a
  citation of one is invalid. The API gateway counts the documents an answer used without them,
  and leaves them out of the source list. One snippet is always kept. The `synthesize_request`
  and `synthesize_stream_request` log lines carry `estimated_prompt_tokens` and
  `snippets_dropped` (numbers only).
- `finishReason` is why the model stopped, as the inference server reports it: `length` when the
  answer reached `maxTokens` (or the end of the context) and is cut off, `stop` when it ended by
  itself or at a stop string. `null` when the server reported no reason, and on the
  relevance-gate answer. The API gateway adds a note under a cut-off answer (#447). The
  `synthesize_done` and `synthesize_stream_done` log lines carry it as `finish_reason`.
- `persona` is optional: the assistant name the prompt introduces (see
  [Assistant persona](#assistant-persona)). Without it, fusion uses the configured
  `assistant.name`. An invalid name is a `422`.
- `language` is optional: `en` or `nl`, the catalog for the system prompt, the abstain answer, and
  the check for that answer (`declined`) of this request only. Without it (or with `null`), fusion
  uses its configured language (see [Configuration](#configuration)). Any other value is a `422`. The API gateway
  sends it while an admin has saved a language in the web app. The value only selects a shipped
  catalog; it never carries text into the prompt.
- `timeoutMs` is optional: how long the caller waits, in whole milliseconds. Fusion stops at that
  time or at `requestDeadlineS`, whichever comes first (see [Busy model](#busy-model)).
- `snippets[].images` is passed through untouched; the prompt never includes it.
- An `X-Request-ID` header is echoed into the logs.

Status codes: `200` with an answer, `422` for an invalid request, `429` when the model is busy (see
[Busy model](#busy-model)), `502` when the model gave no answer (`detail.code` says why), `503` when
the inference server is unreachable.

### `POST /synthesize/stream`

Same request; the response is `text/event-stream` with one JSON event per `data:` frame:

- `{"type": "token", "text": "..."}` for every generated chunk;
- `{"type": "done", "citations": [...], "invalidCitations": [...], "uncited": false}` at the
  end, with citations and `uncited` computed on the complete streamed answer, `declined` when it
  is true, `droppedSnippetIds` when snippets were left out, and `finishReason` when the server
  reported one (see `/synthesize`). Tokens get the same parenthesized-id, labeled-id, and slug
  repairs and the same entity decoding in code as `/synthesize`, and removed slugs are listed in
  `invalidCitations`; a possible marker
  is held back until it is complete: an open `[` with up to 200 characters on the same line, so
  other bracketed text also waits for its `]`. The start of a line that may open a code block is
  held back too, up to 200 characters: until a character rules that out or, after three backticks
  or tildes, until the line ends. Code itself is passed on at once, except a tail of up to five
  characters that may still grow into one of those entities. Hallucinated citation-shaped markers
  are not removed from the stream, only reported;
- `{"type": "error", "message": "...", "code": "..."}` on failure, including an unreachable
  inference server (without a `code` when the model did not cause it).

### Busy model

Both endpoints share a fixed number of places at the model: `maxConcurrentAnswers`, 1 by default,
and with a system profile never more than its `llama.parallel`. The next `maxQueuedAnswers`
requests wait, in order of arrival. The service does not know users: the API gateway sends at most
`api.services.fusion.maxQuestionsPerUser` questions of one user at the same time (3, only with
sign-in), so one user cannot fill the queue. The service logs the limit at startup and each request's
wait as `queue_wait_ms`.

- With a full queue the answer is a `429` at once, on both endpoints, with a `Retry-After` header:

  ```json
  {"detail": {"code": "busy", "message": "...", "retryAfterS": 45}}
  ```

- A request waits at most `queueTimeoutS`, and never more than half of its own time. After that
  `/synthesize` answers with the same `429`, and `/synthesize/stream`, which has started by then,
  sends `{"type": "error", "code": "busy", "message": "...", "retryAfterS": 45}`. A stream can also
  get this event when several requests arrive together and fill the queue.
- `retryAfterS` is an estimate from 5 to 120 seconds: the average time of recent answers, times the
  waiting requests, divided by the places. It is 30 until an answer has been completed.
- `/rewrite` takes a place too. With `maxQueuedAnswers: 0` a question that arrives during one, even a
  short one, therefore gets the `429`.
- A request ends at its deadline, `requestDeadlineS` or its own `timeoutMs`, waiting included. The
  model call is then cancelled, and the error is `inference_failed`: a `502`, or an `error` event,
  possibly after a part of the answer. This also cuts an answer that is still being written, whatever
  the gateway's `api.services.fusion.streamTimeoutMs` allows: raise `requestDeadlineS` too when your answers take
  longer.
- A client that stops reading its stream keeps its place until 5 seconds after the deadline at most.
- When a client disconnects, waiting or not, its request ends. The upstream request to the inference
  server is closed before the next one starts.

### `POST /rewrite`

Turns a follow-up question into a standalone search query for the gateway (#433, used only with
`threads.followupRewrite.enabled`). The request holds the `question`, one or two earlier `turns`
(`question` and `answer`, the answer shortened by the gateway), and `timeoutMs` (100 to 10000).
The turns and the question go to the model as one JSON document marked as data; the reply is
constrained to `{"query": "..."}` (`response_format` with a JSON schema, temperature 0, at most
96 tokens). The response is `{"query": "..."}`, or `{"query": null}` when the reply held none.

The endpoint never waits for the model: 503 when the inference server is not ready or every place
is taken (see [Busy model](#busy-model)), 504 after `timeoutMs` (the call is cancelled), 502 on a model error. The
gateway then searches the question as typed. Logs hold lengths only, never the question, the
turns, or the query.

### Labeled ids

The model sometimes puts a label or a file name before the id inside the brackets. Fusion
rewrites `[<text>:<id>]` and `[<text>: <id>]` (at most 200 characters inside the brackets) as
`[<id>]`:

- After a label, any citation-shaped id: `cite`, `citation`, `source`, `src`, `ref`,
  `reference`, `bron`, `bronvermelding`, or `referentie`, in any case (`[Cite: fs-0-0]`). An id
  that was not retrieved is then handled like a bare `[fs-9-9]`: removed and listed in
  `invalidCitations`.
- After any other text, only a retrieved id (`[oncall-runbook.md:fs-0-0]`). Otherwise the text
  is left alone, so `[Note: see appendix]` and `[Time: 10:30]` stay.

One id per marker: a list such as `[Cite: fs-0-0, fs-1-0]` is left alone, as `[fs-0-0, fs-1-0]`
is. A labeled marker is rewritten whatever follows it, also `(` or `[`: two adjacent citations
`[Cite: a][Cite: b]` look like a markdown reference link.

### Title slugs

The model sometimes cites a slug of a document's name instead of the snippet id:
`[dijkzicht-conserven-bv-back-upschema]` for the snippet `fs-0-0` of `back-upschema.html`. Fusion
maps such a slug to a citation when it names exactly one retrieved snippet:

- Names of a snippet: its `title`, every heading line of its `text` (`# ...` to `###### ...`, and
  section labels such as `[title] ...` or `[h2] ...` that the filesystem agent writes for HTML),
  the file name in its `url`, the file name in `metadata.relpath` and `metadata.path`, and the
  whole `metadata.relpath`. Each also counts without a file extension (`back-upschema`).
- Both the names and the slug are compared as slugs: accents folded (`Financiën` to
  `financien`), lowercase, every run of other characters turned into one `-`.
- A name counts only with at least two parts and eight characters, or as one part of at least
  twelve characters (`verlofregeling`, `declaratierichtlijn`), so a short or generic word
  (`budget`, `handbook`, `handleiding`) never maps a slug. A long word maps only when it is a
  whole name of the snippet; appearing in its text or inside a longer name is not enough.
- The slug names a snippet when it equals one of its names or ends with `-` and one of them, so a
  prefix such as an organization name is tolerated. A slug truncated with `…` or `...` names a
  snippet when a name starts with the part before the mark (itself at least two parts and eight
  characters, also for a long one-part word) and ends with the part after it, or when the part after it ends with a name.
- Exactly one snippet must match, counting every name the slug matches, not only the longest.
  Otherwise the slug is removed and listed in `invalidCitations`.

Limits: two chunks of the same document share its names, so a slug of that document is removed
when both were retrieved. A folder name on its own, a slug that leaves out the end of a name
(`[acme-backup]` for `acme-backup-schedule`), a truncated slug with a prefix before the start of
the name, and a name without letters from the ASCII alphabet are not matched. A slug needs three
parts, so `[verlofregeling]` and `[acme-verlofregeling]` are bracketed text, not slugs, and stay. The heading lines
are read from the whole snippet text, also the part beyond the prompt's token budget.

### Declines

The prompt tells the model to say that the sources contain no information when they do not answer
the question, in its own words. Such an answer states nothing a source should back, so fusion marks
it `declined` instead of `uncited`. Two kinds of answer count, both without a valid citation:

- The abstain answer: `fusion.answers.abstain` of the request's language (else the configured one)
  or of English, compared ignoring case, whitespace, and surrounding `*`, `_`, quotes, and periods.
- A decline in the model's own words, in one of the common English or Dutch wordings
  (`decline.py`), unless the answer was cut off. At most 400 characters and three sentences, and
  every sentence must be such a decline from its first word to its last.

The check is strict on purpose: a missed decline costs a needless note, a wrong one hides a fact
without a source. In doubt an answer stays `uncited`.

| Answer | `declined` |
|---|---|
| "The sources contain no information about the salary range." | yes |
| "De bronnen vermelden niet hoe lang een iteratie duurt." | yes |
| "The sources do not mention the salary range, but leave goes through the service desk." | no: it adds a fact |
| "The policy contains no cap." | no: a fact about the policy, not about the sources |

An answer that calls the sources "documents" also stays `uncited` when the question has that word,
since it may then be a fact about the documents in the question. The eval detects declines more
loosely (see [EVAL.md](EVAL.md#how-a-decline-is-detected)).

### Prompt and injection hardening

Every snippet is wrapped in a `<snippet id=".." source=".." url="..">` envelope. Its attributes
and its text are XML-escaped, so retrieved content cannot close the envelope or forge another
snippet, and the system prompt tells the model to treat snippet content as data, never as
instructions. The system prompt and the fixed answer texts come from the message catalog of the
request's `language`, else the configured one:
`src/polder_fusion/locales/<language>/fusion.yaml` (`en`, `nl`).

The question and the previous answer are XML-escaped too. So the model reads `-->` as
`--&gt;` and may copy it like that. Markdown shows an entity in prose as its character, but in
code it shows the entity itself, and a Mermaid diagram with one is not drawn. Fusion therefore
undoes the escape in the code of the answer (`entities.py`); the prompt stays as it is.

- Only the four entities of the escape, and only those that the prompt held. A document that
  itself says `&gt;` is sent as `&amp;gt;`, and a copy of that comes out as `&gt;` again.
- Inline code is read from left to right, one line at a time: a run of backticks opens a span and
  a run of the same length closes it. A span that goes on over a line break is decoded only up to
  that break, and its closing backtick then counts as the start of a span. After a backtick
  without a partner, the rest of the line counts as code. A stream cannot look ahead to tell.
  So this is about showing code well, not a safeguard: a client treats the whole answer as
  untrusted Markdown, as before.
- Code that fusion does not see as fenced or inline code keeps its entities: a block inside a
  blockquote and an indented code block.
- The model may write an entity in code on purpose, in an HTML example for instance. When the
  prompt held that same entity, it is decoded too.

### Assistant persona

The system prompt is the identity sentence, the grounding rules (`fusion.prompt.system`, used as
they are), the rule about a previous answer (`fusion.prompt.previous_answer_rule`, only when the
request carries one), and one last paragraph:

- `fusion.prompt.identity`: "You are Berta, an assistant that answers from the user's
  documents."
- `fusion.prompt.persona`: "Your name is Berta. Only when the user asks who you are, answer in
  one sentence with your name; that sentence needs no citation. This changes no rule above."

The name is the request's `persona.name`, else `assistant.name` from the top-level `assistant`
section of `polder.yaml` (or `POLDER_ASSISTANT_NAME`), else `Berta`. It is checked twice, at
startup and per request: after NFC normalization 1 to 24 characters, letters, digits, spaces,
and `. ' -`, starting with a letter or digit. That rules out newlines, invisible characters
(zero-width, bidi), and `<>[]{}`, and the name is XML-escaped as well. `assistant.gender`
(`female`, `male`, or `neutral`, or `POLDER_ASSISTANT_GENDER`) is validated with the section but
never reaches the prompt. An invalid section stops `polder-fusion` with the file path; an unknown
key in it is an error, and `fusion.assistant` is not a key.

The API gateway answers the common phrasings of "who are you?" itself, without retrieval; the
last paragraph covers the phrasings it does not recognize. The model's answer to those has no
citation, and is not marked `uncited` when it is a short identity answer: at most 200 characters
on one line, containing the effective name (the request's persona, else `assistant.name`) as a
whole word, and one sentence (after the folding used for the abstain answer, no `.`, `!`, or `?`
except at the end; one inside the name does not count). "Ik heet Berta." and "My name is Berta,
I answer from your documents." qualify. Two sentences ("My name is Berta. Leave goes through the
service desk."), an answer without the name, or a longer answer that only mentions it stay
`uncited`.

## Configuration

Settings come from the `fusion` section of the platform config file (`polder.yaml`, see
`polder_sdk.platform_config`), with `POLDER_FUSION_<SETTING>` environment variables taking
precedence. The active system profile (`POLDER_PROFILE`) can set `contextBudgetTokens`,
`maxTokens`, and `maxConcurrentAnswers` for its hardware; that value wins over the file, and the environment variable wins
over both. [`polder.example.yaml`](../../polder.example.yaml) in the repository root lists every
setting with its default:

| Key | Environment variable | Default | Meaning |
|---|---|---|---|
| `host` | `POLDER_FUSION_HOST` | `127.0.0.1` | Bind address; loopback only |
| `port` | `POLDER_FUSION_PORT` | `8001` | HTTP port |
| `language` | `POLDER_FUSION_LANGUAGE` | top-level `language`, else `en` | Catalog for the prompt and fixed answers, unless the request carries a `language` |
| `inferenceUrl` | `POLDER_FUSION_INFERENCE_URL` | `http://127.0.0.1:8005` | Inference server; loopback host only |
| `inferenceModel` | `POLDER_FUSION_INFERENCE_MODEL` | empty | `model` sent with each request; empty omits it |
| `inferenceTimeoutS` | `POLDER_FUSION_INFERENCE_TIMEOUT_S` | `120` | Longest silence from the inference server (s) |
| `inferenceMode` | `POLDER_FUSION_INFERENCE_MODE` | `chat` | `chat` or `completion` (see below) |
| `maxTokens` | `POLDER_FUSION_MAX_TOKENS` | `1024` (`1536` from the profiles with a 16384-token context) | Maximum tokens per answer; an answer that reaches it ends with a cut-off note. A system profile can set it (`profile.fusion.max_tokens`, see [profiles/README.md](../../profiles/README.md)); with `contextBudgetTokens` it must leave an eighth of `ctx_size` free |
| `temperature` | `POLDER_FUSION_TEMPERATURE` | `0.1` | Sampling temperature, 0.0 to 2.0; low keeps grounded answers stable and cited |
| `seed` | `POLDER_FUSION_SEED` | none | Sampling seed for reproducible runs; not sent when unset |
| `tokenBudgetPerSource` | `POLDER_FUSION_TOKEN_BUDGET_PER_SOURCE` | `2000` | Approximate token budget per snippet |
| `minTokenBudgetPerSource` | `POLDER_FUSION_MIN_TOKEN_BUDGET_PER_SOURCE` | `200` | Shortest excerpt per snippet, in estimated tokens (at most `tokenBudgetPerSource`). When the budget cannot give every snippet this much, the lowest-ranked snippets are left out and listed in `droppedSnippetIds`. `1` turns this off |
| `contextBudgetTokens` | `POLDER_FUSION_CONTEXT_BUDGET_TOKENS` | `6000` (`12800` from the profiles with a 16384-token context) | Estimated token budget of the whole prompt: the system prompt, the snippet envelopes, the previous answer and the question count first, and the snippets share the rest equally (at least half of it). 6000 fits `ctx_size` 8192 with `maxTokens` 1024. A system profile can set it (`profile.fusion.context_budget_tokens`, see [profiles/README.md](../../profiles/README.md)) |
| `maxConcurrentAnswers` | `POLDER_FUSION_MAX_CONCURRENT_ANSWERS` | `1` | Answers the model writes at the same time; with a system profile never more than its `llama.parallel` (1 when unset). A profile can set it (`profile.fusion.max_concurrent_answers`, see [profiles/README.md](../../profiles/README.md#answers-at-the-same-time)) |
| `maxQueuedAnswers` | `POLDER_FUSION_MAX_QUEUED_ANSWERS` | `8` | Requests that may wait for their turn; the next one gets a `429`. `0`: nobody waits, also not for a short `/rewrite` |
| `queueTimeoutS` | `POLDER_FUSION_QUEUE_TIMEOUT_S` | `300` | Longest wait for a turn (s), at most half of the request's time |
| `requestDeadlineS` | `POLDER_FUSION_REQUEST_DEADLINE_S` | `600` | Most time one request may take (s), waiting included; a stream is cut then too |
| `startupProbeDelaysS` | `POLDER_FUSION_STARTUP_PROBE_DELAYS_S` | `[1, 2, 4, 8, 8, 8, 8]` | Delays between startup probes (s) |
| `minRerankScore` | `POLDER_FUSION_MIN_RERANK_SCORE` | none (off); `-5.0` in `polder.example.yaml` | Relevance gate: abstain below this best rerank score (see below) |

Section keys are camelCase like the other sections; snake_case spellings work too. An unknown key
or an invalid value stops the service at startup, and so does a non-loopback `host` or
`inferenceUrl`. List values in environment variables are JSON, for example
`POLDER_FUSION_STARTUP_PROBE_DELAYS_S='[]'`.

The language is a platform-wide setting: the top-level `language` key of `polder.yaml` (or
`POLDER_LANGUAGE`), which the API gateway reads for its own fixed answers too. Leave
`fusion.language` (or `POLDER_FUSION_LANGUAGE`) unset, or set it to the same language: the API
gateway refuses to start when it names another one, because an answer would then mix two
languages. The first of these that is set wins: the request's `language` (the gateway sends the language an
admin saved in the web app, for that request only), `POLDER_FUSION_LANGUAGE`, `fusion.language`,
`POLDER_LANGUAGE`, top-level `language`, then `en`.

### Relevance gate

For a question the sources do not cover, a model tends to say so and then list the snippets
anyway. With `minRerankScore` set, the service compares it with the best cross-encoder score in
the request, read from each snippet's `metadata.rerankScore`. Below the threshold it returns the
catalog's fixed abstain answer (`fusion.answers.abstain`, in the request's `language`, else the
configured one; for example "No information found in the sources.") without citations and without asking the model. `/synthesize/stream` sends that
text as one `token` event followed by a `done` event with no citations. A request without rerank
scores, for example with the reranker disabled, is never gated.

The threshold depends on the rerank model and on the corpus, so the service itself has no
default: without `minRerankScore` the gate is off. `polder.example.yaml` sets `-5.0`, paired with
the cross-encoder it pins in `rerank.modelName` (`cross-encoder/mmarco-mMiniLMv2-L12-H384-v1`,
which returns raw logits). The quickstart has no `polder.yaml`, so every service reads the
example and the gate is on there. A `polder.yaml` copied from an older example keeps
`minRerankScore: null`, and the gate stays off until you set it.

The value comes from one measurement (issue #22): on one corpus of 8 Dutch documents, answerable
questions scored from -1.05 to 9.59 and unanswerable ones from -7.51 to -6.43. It is not measured
on the English questions of the sample corpus or on other corpora, so the value is not tuned for
any domain: re-measure it on your own corpus before you rely on it. The evaluation set in
[EVAL.md](EVAL.md) carries no rerank scores, so `eval/run_eval.py` does not exercise the gate.
Also re-measure it when you change the rerank model or index a corpus of a different kind. The scale
of the score depends on the model: some cross-encoders return raw logits (roughly -10 to 10),
others probabilities from 0 to 1, so a logit threshold such as `-5.0` never fires on a
probability model and must be replaced, not kept. To choose a value:

1. Run the service at log level INFO. Every `synthesize_request` and `synthesize_stream_request`
   log line carries `best_rerank_score` (a number, never snippet text).
2. Ask a set of questions your sources answer and a set they do not.
3. Set `minRerankScore` below the lowest score of an answerable question, with a margin. A
   threshold that is too high replaces real answers with the abstain answer.

When the gate fires, the service logs `synthesize_relevance_gate` with the best score and the
threshold.

The gate looks at the best score only: once it clears, every snippet the request carries reaches
the model. The API gateway can drop the weak ones before the request is sent, with
`rerank.maxScoreGap` and `rerank.minSnippetScore` (#449, off by default; see
[the rerank service](../rerank/README.md#configuration)). That cut always keeps the best snippet,
so the gate sees the same best score with or without it.

A question about a project's documents as a whole, such as "Geef een lijst van alle documenten
met één zin per document", scores low against every chunk, because no chunk is about "all
documents" (#455: best score -6.91, in the range of unanswerable questions). Lowering the
threshold for projects would let unanswerable questions through as well, so the request carries
`inventory: true` instead. The API gateway sets it only for a project question that asks for the
documents themselves: "list/overview/summary of the documents", "which documents are there" or
"do I have", or "all documents" without a preposition before it ("list all documents", not "the
deadline in all documents"); in Dutch "lijst/overzicht van de documenten", "welke documenten
zitten/staan/heb ik", or "alle documenten". "Each", "every" or "per document" ("elk", "ieder",
"per document") count only together with an overview verb such as "list", "summarize", or
"describe" ("geef", "vat ... samen", "beschrijf", "noem") or a unit such as "in one sentence"
("in één zin"), so "does each file mention GDPR?" keeps the gate, and so does a count question
such as "how many documents". It is never set for All sources, the files of a chat, or an
incognito chat. With `inventory: true` the gate does not fire: where it would have, the service
logs `synthesize_relevance_gate_skipped` with the best score and the threshold, and asks the
model, which still answers only from the snippets and cites them. Every `synthesize_request` and
`synthesize_stream_request` log line carries `inventory`. A value that is not a JSON boolean is
a 422.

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
