# Classifier eval

`classifier_eval.py` sends one labeled set of files through two (or more) classifier backends and
compares the results. Use it before you change `classifier.backend` or `classifier.model`: a
different domain for a file moves it to another index shard, and switching means re-classifying
the whole corpus. The default backend is `openai` (the inference server that already runs). The
eval is also how you compare it with Ollama on your own files
([ADR 0009](https://github.com/polder-ai/polder/blob/main/docs/adr/0009-one-inference-runtime.md)).

Each file is parsed with the agent's own parsers (redaction included) and classified through
`DomainClassifier.classify_file`, the same code path the pipeline uses. The confidence gate, key
repair, and fallback domain apply exactly as they do in a pipeline run.

## What it reports

| Measure | Meaning |
|---|---|
| Per file | Final domain and confidence per backend, marked `ok` (the expected domain), `acceptable`, or `miss` |
| Accuracy | Files whose final domain is `expected`; *acceptable* also counts the `acceptable` domains |
| Agreement | Per pair of backends: files with the same final domain, over the files both classified |
| Confusion | Per backend: expected domain against predicted domain (`(failed)` for a failure) |
| Latency p50/p95 | Wall time of the LLM calls that succeeded, retries included |
| Failures | Connection and server errors, answers that are not JSON, files that do not parse |
| `changed_after_model` (JSON) | Files whose final domain differs from the model's answer: the confidence gate, a repaired key, or an unknown key |
| `key_resolution` (JSON) | The classifier's key-repair tally (see `log_resolve_stats`) |

Agreement does not depend on the labels, but it measures distance to a classifier that is itself
imperfect, so it is reported and never a pass or fail criterion. Accuracy, failures, and latency
decide ([ADR 0009](https://github.com/polder-ai/polder/blob/main/docs/adr/0009-one-inference-runtime.md)).
Read the accuracy figures together with the per-file table. With eight files, one file is
12.5 points of accuracy: treat a run on the sample corpus as a smoke test, not as a statistical
test.

Compared with the pipeline, the eval differs on purpose in four ways:

- **No cache and no database.** Every file goes to every backend.
- **No keyword pre-pass.** It decides without an LLM and would hide the backends on the files
  it settles. Pass `--keyword-pre-pass` to measure the pipeline's end result instead.
- **No side effects.** Suggestions for new domains are not logged, and nothing is written
  outside `--output`.
- **No embedded images.** Their OCR text is not part of the excerpt, so a document whose text
  comes mostly from embedded images sees less text here than in the pipeline.

## Run it on the quickstart

You need llama-server on `127.0.0.1:8005`: the `inference` entry of `tools/run-all.yaml`, started
with `--jinja --reasoning off`, and the classifier also sends `enable_thinking: false` with every
request. Ollama is optional. To compare against it you
also need Ollama on `127.0.0.1:11434` with the model that backend uses (`classifier.model`, or `model=` in its `--backend` option). To run the `openai` backend alone, pass only that `--backend` and skip Ollama and the
extra below. The Ollama backend needs the `classifier` extra:

```bash
uv sync --all-packages --extra classifier
```

Then run the eval from the repository root. On macOS or Linux:

```bash
uv run python agents/filesystem/eval/classifier_eval.py \
  --backend ollama \
  --backend "openai,model=Qwen3.5-4B-Q4_K_M,openai_base_url=http://127.0.0.1:8005"
```

On Windows PowerShell:

```powershell
uv run python agents/filesystem/eval/classifier_eval.py `
  --backend ollama `
  --backend "openai,model=Qwen3.5-4B-Q4_K_M,openai_base_url=http://127.0.0.1:8005"
```

Without `--backend`, the eval compares `ollama` and `openai` with the values from the
configuration. llama-server ignores `model` and serves the model it was started with, so on the
OpenAI side the report's Model column shows the model the server names on `GET /v1/models`, and
`model` only when that route fails. llama-server names its model by the path it was started
with; the report shows only the file name. The configuration is found the way the agent finds
it: `--config`, then `POLDER_FILESYSTEM_CONFIG`, then `agents/filesystem/config.yaml`, then the
example. A system profile (`POLDER_PROFILE`) applies too. The report names the configuration and
the labeled set relative to the repository root, or by file name when they are outside it.

The report is printed and written to `agents/filesystem/eval/last-run.json` and `last-run.md`
(both gitignored; `--output PATH` puts them elsewhere). The exit code is 0 when every backend ran,
1 when a backend could not be used at all (not installed, not reachable, model missing), and 2
for an unusable labeled set or configuration.

### Backend options

`--backend TYPE[,label=NAME][,key=value...]` takes any `classifier.*` setting as an override.
Repeat it for every backend you want to compare, and give a `label` when two backends have the
same type:

```bash
uv run python agents/filesystem/eval/classifier_eval.py \
  --backend "ollama,label=qwen3-14b" \
  --backend "ollama,label=qwen3-8b,model=qwen3:8b" \
  --backend "openai,label=llama-4b,model=Qwen3.5-4B-Q4_K_M,structured_output=true"
```

Other flags: `--warmup N` (unmeasured calls per backend first, so loading the model does not
count as latency; default 1), `--keyword-pre-pass`, and `--show-model-text` (see below).

## Your own labeled set

The labeled set is a YAML file. `labels.example.yaml` labels the eight documents of
`examples/corpus` with the example taxonomy:

```yaml
root: /srv/shares/sample        # folder the paths are relative to; relative = to this file
files:
  - path: finance/2025/budget.xlsx
    expected: FINANCE
  - path: it/runbooks/backup.docx
    expected: IT_INFRASTRUCTURE
    acceptable: [OPERATIONS]    # optional: also defensible, scored separately
    note: optional, for yourself
```

Every label must be a key of the taxonomy in `--config`. Keep a private set out of the repository:
store it outside the checkout, or name it `*.local.yaml` in this folder (gitignored). Then run:

```bash
uv run python agents/filesystem/eval/classifier_eval.py \
  --config agents/filesystem/config.yaml --labels /path/to/private-labels.yaml
```

`--root PATH` overrides the set's `root:`, for example when the share is mounted elsewhere on
another machine.

## Privacy

The eval reads only the files the set lists and sends their excerpts to the configured backends,
just as the pipeline does. The OpenAI-compatible backend refuses a non-loopback URL unless
`openai_allow_remote=true`. The report holds file paths, domains, confidences, latencies, and
error types. Model rationales and the text of invalid answers can quote a document, so they are
left out unless you pass `--show-model-text`. Error texts show a path relative to the
repository, as `~`, `~/<file name>` or `~/…/<file name>` below your home folder, and as its file
name only anywhere else. Even without `--show-model-text`, the report names the files of the
set: do not commit a report of a private set.
