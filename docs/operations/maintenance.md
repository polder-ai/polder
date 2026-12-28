# Maintenance tools

The scripts in `tools/` keep an installation healthy after the first setup: they record the
effective configuration, validate embedding servers, make databases safe to copy, reclaim disk
space, measure retrieval quality, and re-run ingest pipelines. Run them from the project root
with `uv run python tools/<script>.py`; every script supports `--help`.

## How the tools find agents

The tools discover agents instead of listing them: an agent is any directory under `agents/` that
holds an `agent.yaml` manifest. Pass `--agents a,b` to restrict a run to a subset.

For each agent, the tools resolve the configuration with the same load order the agents use, and
the first match wins:

1. the file named by the agent's environment variable (for example `POLDER_FILESYSTEM_CONFIG`;
   the name is the `config_env` entry in `agent.yaml`)
2. `agents/<id>/config.yaml`
3. `agents/<id>/config.example.yaml`

Relative paths in a configuration resolve against the directory of that file, so a tool finds the
same database, shards, and media store as the running agent. When `POLDER_PROFILE` is set, the
profile's overlay for the agent is applied first.

The project root comes from `POLDER_ROOT`, or from the nearest directory above the working
directory that contains a `profiles/` directory or a `polder.yaml`. Tools that read local data
accept `--root` to point at another installation.

## Overview

| Tool | Purpose | Writes |
|---|---|---|
| `config-snapshot.py` | Record the effective configuration of a machine | A YAML file |
| `verify-embedding-parity.py` | Check a shared embedding server against the reference model | Nothing |
| `bench-embedding.py` | Find the best thread count and batch size | Nothing |
| `bench-inference.py` | Measure the inference server at RAG prompt sizes, or answers and rewrites through fusion | Nothing; the numbers of a run with `--json` |
| `checkpoint-dbs.py` | Fold the SQLite WAL back so the `.db` files are safe to copy | Databases |
| `prune-media.py` | Delete orphaned images from the media stores | Media files (dry run by default) |
| `media-stats.py` | Report image size and pixel distributions | Nothing |
| `eval-media.py` | Score whether images are found through the live agents | Nothing |
| `eval_retrieval.py` | Score the retrieval of the live agents on the synthetic evaluation sets | Reports you ask for; a baseline with `--write-baseline` |
| `eval_build_exports.py` | Write Jira and Confluence export ZIPs of the evaluation corpus | The ZIP files |
| `run-pipelines.py` | Run the ingest pipelines one after another | What the pipelines write |

## Configuration snapshots

Profiles in `profiles/` are sparse overlays, so they do not show what a machine really runs. A
snapshot captures the result: the base configuration plus the overlay, for every agent.

```bash
uv run python tools/config-snapshot.py --profile <profile-id>      # profiles/snapshots/<id>-<date>.yaml
uv run python tools/config-snapshot.py --profile <profile-id> --stdout > machine-a.yaml
```

Commit a snapshot next to an `EXTRACTION_VERSION` or `EMBEDDING_VERSION` bump to keep a record of
the model and settings that produced that version, or diff two snapshots to compare machines.

Secrets never appear: the snapshot reads the files before `${ENV_VAR}` resolution, and keys with
names such as `password`, `token`, `secret`, or `api_key` are redacted anyway.

## Embedding parity check

Before an agent sends embeddings to a shared embedding server, prove that the server's vectors
match the local reference model. Query encoding through the server must agree with the vectors
already stored in the shards.

```bash
uv run --package polder-agent-confluence --extra local-models \
    uv run python tools/verify-embedding-parity.py --agent confluence
```

The check encodes built-in synthetic sentences on both sides and compares them by cosine
similarity. It also tests long, chunk-sized texts, because the two engines cut over-long input at
different points: only text that is cut on the model's token boundary first can match. The script
exits 0 on PASS (minimum cosine of 0.995 for short texts and for token-cut long texts) and 1 on
FAIL.

- `--agent <id>` takes `service_url`, `model`, `max_seq_length`, and `chunk_max_chars` from that
  agent's configuration. Agents can use different `max_seq_length` values, so run the check once
  per distinct value.
- On FAIL, leave `embeddings.service_url` empty and `embeddings.service_for_rebuild` at `false`.
- The reference model must already be in the local Hugging Face cache; the script never downloads.
- `--sentences-file` adds phrases in your corpus language; the built-in set is English.

## Embedding benchmark

`bench-embedding.py` measures chunks per second for a range of thread counts (and optionally
batch sizes) on synthetic text, in one subprocess per measurement.

```bash
uv run --package polder-agent-confluence --extra local-models \
    uv run python tools/bench-embedding.py --agent confluence --threads 8,16,24 --quick
```

The output ends with the setting to apply, for example
`export POLDER_CONFLUENCE_EMBED_THREADS=16`. No code change is needed. Do not run it while a
pipeline is running. The model, sequence length, and default batch size come from the chosen
agent's `embeddings` section.

## Inference benchmark

`bench-inference.py` measures the running inference server (llama-server) at the prompt sizes a
RAG answer uses, and prints a block you can paste into a profile's `measured:` section. It sends
synthetic text to `POST /v1/chat/completions` and reads the numbers from the server's own
timings. No document is read.

Start Polder first, so the inference server runs:

```bash
uv run polder start
uv run polder status
```

Then run the benchmark. The commands are the same on Windows, Linux, and macOS.

```bash
uv run python tools/bench-inference.py                                 # 100, 1000, 4000, 7000 tokens, 3 repeats
uv run python tools/bench-inference.py --sizes 500,2000,6000           # other prompt sizes
uv run python tools/bench-inference.py --repeats 5                     # more repeats, steadier medians
uv run python tools/bench-inference.py --output-tokens 512             # closer to real answers
uv run python tools/bench-inference.py --url http://127.0.0.1:8005     # another server
```

The default is 128 output tokens, which keeps a run short. Use `--output-tokens 512` when you
want generation speed over a length closer to a real answer.

The run starts with one small warm-up request that does not count, then sends the repeats for each
size, smallest first. Every request has a unique first line and the server's prompt cache is off,
so each request processes the whole prompt. The table has one row per size:

| Column | Meaning |
|---|---|
| `target` | The prompt size you asked for, in tokens |
| `prompt_n` | The prompt size the server counted. This is the number that goes into the block, not the target. |
| `prompt tok/s` | Prompt processing speed |
| `gen tok/s` | Generation speed |
| `TTFT s` | Time to first token: the server's prompt time plus one generated token |
| `note` | `short generation` when the server stopped before the output length, `prompt cache used` when it reused part of the prompt |

Every number is the median of the repeats, taken from the `timings` the server returns, not from
a stopwatch around the request.

### Access and limits

- **The key.** llama-server answers 401 without its API key. The tool reads the key from the key
  file of the [installed inference tiers](../deployment.md#5-inference-tiers) when there is one, else
  from the run file that [run-all](run-all.md#the-llama-server-api-key) writes, so run it with the
  same `POLDER_DATA_DIR` as run-all, or set `POLDER_LLAMA_API_KEY`.
- **Remote servers.** The tool refuses a URL that is not loopback unless you add
  `--allow-remote`. It never sends the key to such a server, so that server must answer without
  one, and it connects directly, never through a proxy. Prefer running the benchmark on the
  machine that runs the server over exposing a llama-server without a key to the network.
- **Context size.** A size that does not fit the server's context window is skipped with a
  note, and the run still succeeds. When no size fits, nothing is measured and the run fails.
- **Slow machines.** `--timeout` (default 900 seconds) is the most one request may take. A
  7,000-token prompt on the processor alone can take minutes.
- **Profile id.** The block names the profile run-all started with, else `POLDER_PROFILE`, else
  the recorded choice. Use `--profile <id>` to name another.
- **Exit codes.** `0` done; `1` a request failed, timed out, or the server's answer had no
  timings, or no size fit (no block is printed); `2` usage error, or a non-loopback URL without
  `--allow-remote`; `3` the server is unreachable, still loading, or wants a key it did not get;
  `130` you pressed Ctrl+C.
- **Quiet machine.** Do not run it while indexing or while the server answers other requests:
  the numbers would measure the load, not the hardware. An abandoned request (a timeout or
  Ctrl+C) keeps running on the server until it ends, so wait before you run it again.

### Publishing the numbers

The tool ends with a comment line that names the profile file, followed by a block that starts
with `inference_by_prompt_size:`. A size that was skipped is listed under `skipped:`, and a row
with a `note` in the table gets the same `note:` in the block. The numbers below are illustrative
only:

```yaml
  inference_by_prompt_size:
    date: "2026-12-07"
    tool: "tools/bench-inference.py"
    profile: "amd-unified-64gb"
    os: "windows 10.0.26100"
    hardware: "AMD RYZEN AI MAX+ PRO 395 w/ Radeon 8060S"
    llama_cpp: "b11803-0a1b2c3"
    model: "Qwen3.5-4B-Q4_K_M.gguf"
    ctx_size: 8192
    method: "/v1/chat/completions, temperature 0, cache_prompt false, ignore_eos, 128 output tokens, median of 3 after 1 warm-up, server timings"
    results:
      - { prompt_tokens: 104, prompt_tokens_per_s: 612.3, generation_tokens_per_s: 48.1, time_to_first_token_s: 0.19 }
    skipped: []
```

To publish it, paste the block under `measured:` in `profiles/<profile>.yaml` and replace
`measured: {}` with `measured:` when the profile had no numbers yet. The schema accepts any
object there, and the profile tests validate the file against it. See
[Measurements](https://github.com/polder-ai/polder/blob/main/profiles/README.md#measurements)
for what belongs in the block.

Review the block before you commit it. It contains the CPU name, the OS version, and the model
file name (the file name only, never a path). Remove anything you do not want in a public
repository.

On Windows PowerShell 5.1, `>` writes UTF-16, which YAML tools and editors may misread. Copy the
block from the console, or pipe the output with `| Out-File -Encoding ascii <file>` (the output
is ASCII only, and `utf8` would add a byte order mark).


### Concurrent answers, prefix reuse, and server variants

More modes each answer one question with one command. They use the first `--sizes` value as the
prompt size (`--alternate` all of them, in turn) and print a block for `measured:` or the issue.

| Mode | Question | Issue |
|---|---|---|
| `--parallel N` | Do N long answers at the same time all finish? Per answer: time to first token (from the server and on the clock of the tool), total time, generation speed, and `ok`, `cut short`, or `failed` with the server's error. Exits 1 when one failed | [#464](https://github.com/polder-ai/polder/issues/464) |
| `--prefix-reuse` | Does llama.cpp reuse the system prompt? Per repeat two questions behind the same system prompt with the prompt cache on: time to first token cold and warm, and the tokens the warm one reused | [#434](https://github.com/polder-ai/polder/issues/434) |
| `--alternate` | Does the memory for old prompts (`--cache-ram`) help conversations that take turns? One conversation more than the server has slots. Per turn: time to first token, and the tokens reused | [#512](https://github.com/polder-ai/polder/issues/512) |
| `--label NAME` | Names the server variant you started (for example `spec-ngram-mod`) in the output and every block, so two runs can be told apart | [#468](https://github.com/polder-ai/polder/issues/468) |

`--parallel` also names the longest wait for a slot, and with `--repeats N` it runs N rounds.

**Compare two settings.** Store the first run with `--json FILE`, change the setting, restart Polder,
and run the same command with `--compare FILE`. The second run prints each time in both runs and a
verdict on its own setting. It refuses a file of another mode, size, number of rounds, or model, and
with `--fusion-url` also of another profile. Fusion does not name its model, so the tool then asks the
local inference server; without a name it measures nothing. A difference below 10% (`--margin`) or 0.1 second counts as none.

| Mode | Verdict |
|---|---|
| `--parallel`, also with `--fusion-url` | `BETTER` when the longest wait for the first text got shorter, and neither the last answer nor an answer on average took longer. Else `NOT BETTER` |
| `--alternate` | `AS FAST` when the later turns did not get slower, so the setting that takes less memory wins. Else `NOT BETTER`. `NONE` when there are not more conversations than slots |

A verdict does not change the exit code.

The tool measures the server that runs; it does not start one. To compare a variant, add its flags
to `extra_args` of `inference` in `tools/run-all.<profile>.yaml` (a copy of `tools/run-all.yaml`),
restart Polder, and run the same command with `--label`.

Run them on a profile with 16384 tokens of context (`apple-silicon-64gb`, or
`amd-unified-64gb` with `ctx_size: 32768`, as it has two slots) with Polder started and idle. In a source checkout, on macOS, Linux, and Windows:

```bash
# 464: two answers of the size fusion budgets for, at the same time, on the shipped settings
uv run python tools/bench-inference.py --parallel 2 --sizes 12000 --output-tokens 1536
# 434: cold and warm time to first token behind a fixed system prompt of about 1000 tokens
uv run python tools/bench-inference.py --prefix-reuse --sizes 1000 --repeats 5 --output-tokens 32
# 468: baseline, then again after adding "--spec-type", "ngram-mod" to extra_args and a restart
uv run python tools/bench-inference.py --sizes 1000,4000,12000 --output-tokens 512 --label baseline
uv run python tools/bench-inference.py --sizes 1000,4000,12000 --output-tokens 512 --label spec-ngram-mod
uv run python tools/bench-inference.py --parallel 2 --sizes 12000 --output-tokens 1536 --label spec-ngram-mod
```

**Which number to compare for #464.** `--parallel` prints two times to the first token. `TTFT s`
(`time_to_first_token_s`) comes from the server and starts when a slot takes the request, so it does
not show that a request had to wait. `wall TTFT s` (`wall_time_to_first_token_s`) starts when the
tool sends the request and includes that wait: compare this one, and `wall total s`, between one slot
and two. Use `TTFT s` to compare with measurements from before the wall-clock columns
([#482](https://github.com/polder-ai/polder/issues/482)).

For #464, repeat the `--parallel 2` run after setting `llama.parallel: 1` in the profile (the
second answer then waits, which only the wall-clock columns show), and after `llama.parallel: 2` with `inference.ctx_size: 32768` (two
slots of 16384; check that the memory fits first with `python -m polder_sdk.profile fit
<profile>`). For #468 on the MoE model, add `--spec-ngram-mod-n-min` and `--spec-ngram-mod-n-max`
values to `extra_args` and use one `--label` per setting; llama-server logs the draft acceptance
rate per answer. The synthetic text repeats itself, so confirm a gain with the fusion evaluation
(see [Evaluation](evaluation.md)) before a profile enables speculation.

**Prompt cache in memory.** `--cache-ram` lets the inference server keep prompts outside its slots,
in up to that many MiB. To see whether that pays on a machine
([#512](https://github.com/polder-ai/polder/issues/512)), run this once with the shipped value, then
set `"--cache-ram", "0"` in `extra_args` in the per-profile copy, restart Polder, and run it again:

```bash
uv run python tools/bench-inference.py --alternate --sizes 1800,4800 --repeats 6 \
    --label cache-ram-1024 --json cache-ram-1024.json
uv run python tools/bench-inference.py --alternate --sizes 1800,4800 --repeats 6 \
    --label cache-ram-0 --compare cache-ram-1024.json
```

Conversations take turns, and each turn sends its whole conversation again. This cache is only read
for a prompt that is no longer in a slot. A server with a slot per conversation keeps every prompt in
its slot, and then both runs measure the same. The tool therefore asks the server how many slots it
has, takes one conversation more, and says so in the output: three conversations on the two slots of
`apple-silicon-64gb` and `amd-unified-64gb`. Every turn then finds its slot taken by another
conversation. With `--conversations N` you choose the number yourself; when it is not more than the
number of slots, there is no verdict. Compare `later_turns`: more `cached_tokens` and a
shorter `wall_time_to_first_token_s` mean that it does. The wall-clock time also holds the time to
load a prompt back from the cache.

Read the memory of the inference server after each run, before you restart it. Port 8005 is
`services.inference.port`; the embedding server is a `llama-server` too.

```bash
# Linux: RssAnon leaves out the model file that is mapped into memory
grep -E 'VmRSS|RssAnon' /proc/$(pgrep -f 'llama-server.*--port 8005')/status
# macOS: kilobytes, with the part of the model file that is in memory
ps -o rss= -p $(pgrep -f 'llama-server.*--port 8005')
```

```powershell
# Windows: bytes; PrivateMemorySize64 leaves out the mapped model file
Get-Process -Id (Get-NetTCPConnection -LocalPort 8005 -State Listen).OwningProcess |
    Select-Object WorkingSet64, PrivateMemorySize64
```

Compare numbers from one system only, each time from a freshly started server after the same command.

**Less memory on the processor (experiment).** The CPU build of llama.cpp repacks weights at load and
keeps them next to the model file. To try without, add `"--no-repack"` to `extra_args` of
`inference` in the same per-profile copy and restart Polder. In one run on one computer with AVX-512
(prompt of 1000 tokens, `cpu-48gb`) this saved about 12.5 GB at about the same speed
([#496](https://github.com/polder-ai/polder/issues/496)). On another processor it can be slower, so
measure both with `--label`. The memory check does not see the flag and keeps counting the repacked
weights, so it can warn although the models fit. The copy does not follow updates: after an update,
copy `tools/run-all.yaml` again and add the flag again, or delete the copy to go back to the default.

### Measuring fusion

With `--fusion-url` the tool measures the fusion service (default port 8001) instead of the
inference server. Fusion reports no timings, so every time is taken by the tool, from sending the
request. It sends synthetic text and no key. `--sizes` is an estimate here (four characters per
token), fusion itself decides how much of the snippets fits its budget, and the length of an answer
follows from the model and `fusion.maxTokens`, not from `--output-tokens`.

```bash
# 529: two questions at the same time through fusion
uv run python tools/bench-inference.py --fusion-url http://127.0.0.1:8001 --parallel 2 \
    --sizes 4000 --repeats 5 --label one-answer --json one-answer.json
# again after a restart with POLDER_FUSION_MAX_CONCURRENT_ANSWERS=2
uv run python tools/bench-inference.py --fusion-url http://127.0.0.1:8001 --parallel 2 \
    --sizes 4000 --repeats 5 --label two-answers --compare one-answer.json
# 433: how long a follow-up waits for its rewrite, with the shipped timeout and with a long one
uv run python tools/bench-inference.py --fusion-url http://127.0.0.1:8001 --rewrite
uv run python tools/bench-inference.py --fusion-url http://127.0.0.1:8001 --rewrite --rewrite-timeout-ms 10000
```

- **`--parallel N`** ([#529](https://github.com/polder-ai/polder/issues/529)) sends N questions, each
  with five snippets, to `POST /synthesize/stream`. Per question: the wall-clock time to the first
  text and to the end, the characters, and the characters per second after the first text. While
  fusion writes one answer at a time, the second question waits for the first. Answers differ in
  length, so use `--repeats 5` or more, and start Polder with a fixed `POLDER_FUSION_SEED`.
- **`--rewrite`** ([#433](https://github.com/polder-ai/polder/issues/433)) sends `--repeats` follow-up
  questions (default 20) to `POST /rewrite`, one after the other, and reports the wait at p50 and p95.
  `timeouts` counts the ones that took longer than `--rewrite-timeout-ms` (default 1000, as
  `threads.followupRewrite.timeoutMs`); the web app would then search the question as typed. A
  timeout counts in the wait; a request that fusion refused as busy does not. Timeouts are a result: only
  another failure, or a run in which every request was refused as busy, exits 1. The verdict is
  `PASS` when the p95 wait is at most 1 second (`--max-wait-s`) and at least half of the questions were
  rewritten: an empty answer is fast too. It is `NONE` when a request failed or was refused, because
  then something else used the model, and with fewer than 20 requests, which have no p95.

## Database checkpointing

The agents keep SQLite in WAL mode, so recent writes sit in a `<db>-wal` file. Copying only the
`.db` file (a backup, a move to another machine) then captures an incomplete state.

```bash
uv run python tools/checkpoint-dbs.py --report   # look only
uv run python tools/checkpoint-dbs.py --check    # checkpoint + PRAGMA quick_check
uv run python tools/checkpoint-dbs.py --deep     # checkpoint + full integrity_check (slow)
```

Stop the agent servers and any ingest run first. If another process still has a database open,
the checkpoint reports `busy` and the script exits 1, which makes it a safe gate in a backup
script. It reads PRAGMA results only, never row content.

## Media pruning and statistics

Harvested images live in a content-addressed store (`media.dir`). When a page, issue, or file
leaves the corpus, its references go away but the image bytes stay. `prune-media.py` finds the
orphans and removes them together with their OCR sidecars and thumbnails.

```bash
uv run python tools/prune-media.py           # dry run: report only
uv run python tools/prune-media.py --apply   # delete
```

Safeguards: databases open read-only and are never modified; temporary `.part` files are never
touched; and `--apply` refuses to delete a store where every file is an orphan (usually an empty
or restored database) unless you add `--force`. If the read-only open fails because of a leftover
WAL, run `checkpoint-dbs.py` first.

`media-stats.py` reports the byte and pixel distribution per agent, how many images have no
recorded dimensions, and which `media.max_pixels` value would reject nothing today. Use it to
choose a threshold; a stricter value changes what gets indexed and needs an
`EXTRACTION_VERSION` bump and a re-ingest. `--json` gives machine-readable output.

## Media evaluation

`eval-media.py` asks a small question set to the live agents and scores findability (R1), image
attachment (R2), and boilerplate leakage (R3). The dataset format, scoring rules, and a synthetic
example are documented in `eval/README.md` and `eval/media-questions.example.yaml`.

```bash
cp eval/media-questions.example.yaml eval/media-questions.yaml   # then edit
uv run python tools/eval-media.py --json eval-run.json
```

Run it after changing OCR, harvest filters, retrieval weights, or embeddings, and compare the JSON
outputs between runs.

## Retrieval evaluation

`eval_retrieval.py` measures Recall@5, Recall@10, MRR and nDCG@10 per agent and per question kind
on a synthetic corpus, against a baseline per profile. [Evaluation](evaluation.md) describes the
sets, the measures, and the commands, including the pre-release citation check.

To measure follow-up rewriting ([#433](https://github.com/polder-ai/polder/issues/433)), let the local
model write the search queries of the follow-up questions:

```bash
uv run python tools/eval_retrieval.py --set large --agent filesystem --profile <profile-id> \
    --endpoint filesystem=http://127.0.0.1:<port> \
    --follow-up-mode rewritten --fusion-url http://127.0.0.1:8001
```

The mode sends the last two earlier questions to fusion's `POST /rewrite`, with empty answers because
the sets hold none. When the model gives no usable query within `--rewrite-timeout-ms` (default
1000), the question is searched as typed, as the gateway does. The report says how many questions
were rewritten and how long that took. Compare the `follow-up` row with a run with
`--follow-up-mode as-asked` (nothing rewritten) and one with `standalone` (the upper bound). The run
exits 1 when not one question was rewritten.

## Running pipelines

`run-pipelines.py` runs each agent's console script (`uv run polder-<id>-pipeline`) in sequence.
Pipelines run one at a time on purpose, because embedding is memory-intensive.

```bash
uv run python tools/run-pipelines.py                      # every agent
uv run python tools/run-pipelines.py --agents jira        # one agent
uv run python tools/run-pipelines.py --rebuild-only       # rebuild FAISS shards, no ingest
uv run python tools/run-pipelines.py --dry-run            # partition report only
uv run python tools/run-pipelines.py --profile <profile-id>
```

`--profile` sets `POLDER_PROFILE` for the agent subprocesses and first prints which of the
profile's endpoints answer. `--force-full` is only passed to agents whose pipeline supports it.

Exit codes per agent: `0` success, `2` warning (no source material found while the database
already holds content, which usually means the exports were not copied onto this machine), anything
else is a failure. The script exits 1 if any agent failed and 0 otherwise, so a warning does not
block a scheduled run but is listed in the summary.
