# System profiles

A system profile tunes Polder for one class of hardware. It is a small YAML overlay on the agents'
base configuration: the handful of values that differ between, say, a CPU-only serving box and a
GPU-equipped ingest machine. The base `config.example.yaml` of every agent stays complete and
runnable on its own; a profile changes only what it names.

| Profile | Role | Hardware class |
|---|---|---|
| [`cpu-16gb`](cpu-16gb.yaml) | serving | any x86-64 or ARM64 machine, 6 or more cores, 16 GB RAM, no GPU needed; verified on Apple Silicon. The fallback for every machine. |
| [`cpu-32gb`](cpu-32gb.yaml) | serving | any computer with 32 to 45 GB of memory and no Apple Silicon or Ryzen AI Max GPU path, Windows or Linux; llama.cpp on the CPU with Qwen3.5-9B. Measured on one fast machine. An Intel Mac needs a self-built llama-server (`llama.dir` or PATH, built from tag b13581 and not verified by Polder), because llama.cpp no longer publishes one. |
| [`cpu-48gb`](cpu-48gb.yaml) | serving | the same with 48 GB or more, with Qwen3.6-35B-A3B. Measured on one fast machine. |
| [`apple-silicon-16gb`](apple-silicon-16gb.yaml) | serving | Apple Silicon, 16 to 24 GB unified memory, Metal |
| [`amd-unified-64gb`](amd-unified-64gb.yaml) | serving | AMD Ryzen AI Max, 64-128 GB unified memory, Vulkan, Windows or Linux, with Qwen3.6-35B-A3B |
| [`apple-silicon-32gb`](apple-silicon-32gb.yaml) | serving | Apple Silicon, 32 to 36 GB unified memory, Metal |
| [`apple-silicon-48gb`](apple-silicon-48gb.yaml) | serving | Apple Silicon, 48 GB unified memory, Metal |
| [`apple-silicon-64gb`](apple-silicon-64gb.yaml) | serving | Apple Silicon, 64 GB unified memory or more, Metal |
| [`strix-halo-128gb`](strix-halo-128gb.yaml) | ingest | AMD Ryzen AI Max (Strix Halo), 128 GB unified memory, Vulkan |
| [`apple-silicon-36gb`](apple-silicon-36gb.yaml) | ingest | Apple Silicon, 36 GB unified memory, Metal |

**Which one?** Let Polder choose: `python3 tools/setup.py --profile auto` detects the hardware and
picks the serving profile that fits (see [Automatic selection](#automatic-selection)). By hand:
one laptop, any platform: `cpu-16gb`, or `cpu-32gb` and `cpu-48gb` with 32 GB or 48 GB and more
of memory (see [CPU-only computers with more memory](#cpu-only-computers-with-more-memory)); an
AMD Ryzen AI Max or an Apple Silicon Mac with enough memory: the serving profile for that class (an
Apple Silicon Mac with 8 GB has none, see
[Apple Silicon: model and memory budget per class](#apple-silicon-model-and-memory-budget-per-class)).
The two ingest profiles build indexes for larger corpora.

Community-contributed profiles live in [`community/`](community/), for example
`strix-halo-serving`, which runs the whole serving stack on a Strix Halo machine.

## Apple Silicon: model and memory budget per class

The four Apple Silicon serving profiles split the Macs by unified memory. Each class runs the
language model that fits its memory budget, with Metal and all layers on the GPU. Speed and answer
quality are measured on one 64 GB Mac only (see
[Measured on a 64 GB Mac](#measured-on-a-64-gb-mac)). On a Mac with 16, 32, or 48 GB, speed is
unverified: expect it to be lower, because those Macs often have fewer GPU cores.

| Memory | Profile | Language model | Context | Budget |
|---|---|---|---|---|
| 8 GB | none (falls back to `cpu-16gb`) | not suitable | | |
| 16 to 24 GB | `apple-silicon-16gb` | Qwen3.5-4B Q4_K_M | 8192 tokens | up to 10 GiB |
| 32 to 36 GB | `apple-silicon-32gb` | Qwen3.5-9B Q4_K_M | 16384 tokens | up to 20 GiB |
| 48 GB | `apple-silicon-48gb` | Qwen3.6-35B-A3B UD-Q4_K_M | 16384 tokens | up to 36 GiB |
| 64 GB or more | `apple-silicon-64gb` | Qwen3.6-35B-A3B UD-Q4_K_M (same file as 48 GB) | 16384 tokens | up to 48 GiB |

- **Budget** is what Polder itself needs on the machine, by the allowances in
  [Memory: the models must fit](#memory-the-models-must-fit): the model files, the context,
  `server_overhead_gb`, and `stack_gb`, without `system_reserve_gb`. The rest of the memory stays
  free for macOS and your other apps. The 64 GB class keeps about 16 GB free for other apps.
- **The inference server's prompt cache is capped.** `tools/run-all.yaml` starts it with
  `--cache-ram 1024`. The llama.cpp default of 8192 MiB let the server grow by 3.5 to 5.6 GB after
  a benchmark, outside the budget, with no gain in speed.
- **The 64 GB class uses the same model file as 48 GB.** A comparison on a 64 GB Mac of the
  UD-Q6_K file against UD-Q4_K_M showed the same answer quality. Q6_K was about 5% slower and took
  7 GB more memory, so it left `tools/models.yaml`. The two profiles differ in the Macs they match
  and in their budget. Macs with 96 GB or more also get `apple-silicon-64gb`.
- **An 8 GB Mac has no serving profile.** The fixed allowances (`stack_gb` 4 and
  `system_reserve_gb` 3) already take 7 of its 8 GB before any model is loaded, and the smallest
  serving model file alone is about 2.7 GB. The Mac falls back to `cpu-16gb`, with a warning. Use
  it as a client: open Polder in the browser against a machine that serves.
- **The ranges do not overlap.** Selection allows 2 GB of slack below each minimum, so the
  classes are 14 to 28 GB, 30 to 42 GB, 46 to 56 GB, and 62 GB or more, and no two profiles tie.
- **A Mac that already recorded a profile keeps it** until you choose again. See
  [Never switching silently](#never-switching-silently).

### Measured on a 64 GB Mac

All numbers come from one Apple M5 Pro Mac with 64 GB, macOS 27.2, and llama.cpp b11803 on Metal
(December 2026). Time to first token (TTFT) is for a prompt of about 7.4k tokens. The evaluation
is the fusion eval on 50 Dutch questions, three runs each. With llama.cpp b13581,
`apple-silicon-64gb` generates about 10% faster (72 tok/s at this prompt size) and TTFT is the same
(4.4 s); the profile file has the numbers. The other profiles were not measured again.

| Profile | Model | TTFT | Generation | Inference server memory | Evaluation |
|---|---|---|---|---|---|
| `apple-silicon-16gb` | Qwen3.5-4B Q4_K_M | 3.6 s | 72 tok/s | 3.2 GB idle, 5 GB after use | citations 95-100%, hallucination 4-6%, multi-source 33%, 2 of 50 answers in English |
| `apple-silicon-32gb` | Qwen3.5-9B Q4_K_M | 6.3 s | 45 tok/s | 6.2 GB idle, 9 GB after use | citations 100%, hallucination 2-4%, multi-source 67-75%, 0 of 50 in English |
| `apple-silicon-48gb`, `apple-silicon-64gb` | Qwen3.6-35B-A3B UD-Q4_K_M | 4.5 s | 65 tok/s | 22 GB idle, 23 GB after use | citations 100%, hallucination 2-4%, multi-source 58%, 0 to 1 of 50 in English |

- The 35B model generates faster than the 9B model although it is larger: only about 3 billion of
  its 35 billion parameters are active per token. It still needs the whole 22.1 GB file in memory.
- The rest of the stack took about 1.3 GB for the embedding server and 1.7 GB for rerank. Fusion
  and document tools took less than 0.1 GB each. Agents and the gateway were not measured.
- These runs report no abstain rate: it read 0% for every model, because the evaluation then accepted
  only the exact catalog phrase, although all models declined the unanswerable questions
  ([#310](https://github.com/polder-ai/polder/issues/310)).
- Mistral 5 Nano and Qwen4-35B-A3B were tried on the 64 GB Mac on 2026-12-22 and not adopted: their
  answers were not clearly better, and both were slower. The numbers are under `model_candidates` in
  [`apple-silicon-64gb`](apple-silicon-64gb.yaml).
- On a 16 GB Mac the measured stack comes close to the 10 GiB budget, so little room is left for
  other large apps.

## CPU-only computers with more memory

A Windows or Linux computer without an Apple Silicon or Ryzen AI Max GPU path ran `cpu-16gb`
however much memory it had. Two more CPU profiles use that memory. They run llama.cpp on the CPU
(`llama.backend: cpu`, no layers offloaded): a small integrated GPU (a Ryzen with a Radeon 780M, an
Intel Arc or Iris Xe) runs llama.cpp no faster than the CPU cores, and no profile uses a discrete
NVIDIA card yet.

| Visible memory | Profile | Language model | Context | Budget |
|---|---|---|---|---|
| under 30 GB | `cpu-16gb` | Qwen3.5-4B Q4_K_M | 8192 tokens | up to 9 GiB |
| 30 to 46 GB | `cpu-32gb` | Qwen3.5-9B Q4_K_M | 16384 tokens | up to 16 GiB |
| 46 GB or more | `cpu-48gb` | Qwen3.6-35B-A3B UD-Q4_K_M | 16384 tokens | up to 40 GiB |

- **They are measured on one machine**, a Ryzen AI Max+ PRO 395 with the CPU build (issue #429). It
  has more memory bandwidth than a typical computer of this class, so expect lower speeds. A
  prompt of about 1000 tokens took 6 to 7 seconds to the first token, 4100 tokens 23 to 27
  seconds, and 14,200 tokens 92 seconds (`cpu-32gb`) and 108 seconds (`cpu-48gb`); answers came at
  10 to 17 tokens per second. Both pass the fusion evaluation with the default English prompt;
  `cpu-32gb` does not yet with Polder set to Dutch (#493).
- **The budgets count what the CPU build of llama.cpp takes.** It repacks part of the weights into
  memory of its own, next to the memory-mapped model file. The inference server used 9.1 GB
  (`cpu-32gb`) and 32.7 GB (`cpu-48gb`). The system can drop pages of the mapped file and read them
  again, but not the repacked weights; the budget counts both in full, to err on the safe side (#496).
  For `cpu-16gb` the repacked weights are not measured, so its budget leaves them out (#429).
- **The wizard's speed test still offers the smaller profile.** If the answers on `cpu-48gb` are too
  slow, the test advises `cpu-32gb`, and from there `cpu-16gb`: the profiles that run on this
  computer are ordered by memory floor, one per language model.
- **Why 48 GB for the 35B model.** The model file is 20.6 GiB and has to sit in memory next to the
  repacked weights and the rest of the stack: the check needs 43 GB for it, of which 3 GB is for the
  operating system (see [Memory: the models must fit](#memory-the-models-must-fit)). A 48 GB
  computer has little left for other large apps, and the profile has not been run on one. A 64 GB
  computer with 4 GB reserved for its iGPU shows about 60 GB and gets `cpu-48gb`.
- **Which computers match.** `match.gpu_vendor: [none, amd, intel, nvidia]` holds for every
  computer except an Apple Silicon Mac, which keeps its own profiles. The Ryzen AI Max profile and
  the Apple Silicon profiles have more rules, so they win on their hardware; the CPU profiles
  apply where those do not match, for example a Ryzen AI Max with so large a firmware carve-out
  that it shows less than 62 GB. Visible memory counts, as for the other profiles, with 2 GB of
  slack below each minimum. A 32 GB computer that reserves more than 2 GB for its iGPU shows less
  than 30 GB and still gets `cpu-16gb`, with a warning that names `cpu-32gb`.
- **The ranges meet without a gap.** `cpu-32gb` stops at 46 GB, where the slack of `cpu-48gb` starts,
  so no computer falls back to `cpu-16gb` between them.

## Roles

- **serving** machines answer questions: agent APIs, fusion, rerank, the API gateway, the shared
  embedding server, and the inference tiers.
- **ingest** machines build indexes: pipelines, classification, and shard rebuilds. They serve
  no questions, and you copy the finished shards to a serving machine.

Code branches on `role`, never on a profile id. `tools/run-all.py` starts only the services whose
`roles:` in `tools/run-all.yaml` include the active profile's role: on an ingest profile it skips
inference, fusion, rerank, document-tools, the API gateway, the web app, and the proxy, with one
notice each, and `--list` marks them. Without a profile it starts everything that is enabled.

## Using a profile

Set `POLDER_PROFILE` for every Polder process on the machine, or pass `--profile` to a tool for a
single run:

```bash
python3 tools/setup.py --profile auto                           # detect, choose, and record
python3 tools/run-all.py --profile auto                         # the profile setup recorded
python3 tools/setup.py --profile strix-halo-128gb               # bootstrap for this profile
uv run python tools/download-models.py download --profile cpu-16gb
POLDER_PROFILE=apple-silicon-36gb uv run polder-filesystem-pipeline
```

Each component applies its overlay when it loads its configuration and logs the active profile
and every path it overrode. **Without a profile nothing changes:** with `POLDER_PROFILE` unset,
the base configuration is used exactly as written.

To use a community profile, point `POLDER_PROFILES_DIR` at `profiles/community` (or copy the file
into `profiles/` on your machine).

### Setting the profile permanently

`--profile` applies to one run only. A service, a scheduled task, or a CLI started without it
uses the base configuration. Set the variable machine-wide instead:

| Platform | Command |
|---|---|
| Linux (systemd) | `Environment=POLDER_PROFILE=<id>` in the unit, or a drop-in |
| Linux (shell) | `echo 'export POLDER_PROFILE=<id>' >> ~/.profile` |
| macOS | `echo 'export POLDER_PROFILE=<id>' >> ~/.zprofile`, and `launchctl setenv POLDER_PROFILE <id>` for launchd and GUI processes |
| Windows | `setx POLDER_PROFILE <id> /M` in an elevated PowerShell, then open a new shell |

Rule of thumb: **secrets in the environment, machine settings in the profile.** Passwords, tokens,
and API keys never go into a profile; everything that is not secret but differs per machine
(models, concurrency, devices, batch sizes) goes into the profile, where it is visible and
reviewable.

## Overlay rules

The rules keep the effective configuration explicit:

1. **Only existing keys.** An overlay may only override keys that already exist in the agent's
   base configuration. An unknown key, or a mapping where the base has a scalar, is a hard error
   at load time, never a silent no-op: otherwise a typo means a machine runs for months with a
   setting everyone believes is on. `POLDER_PROFILE_STRICT=0` downgrades it to a warning, as an
   escape hatch, not a way of working.
2. **Only known components.** Component keys are agent plugin ids (`filesystem`, `confluence`,
   `jira`, ...), and each must have an `agents/<id>/config.example.yaml`.
3. **Lists are replaced, not merged.** A list in an overlay replaces the base list wholesale.
4. **No new behavior.** A profile selects values; it never introduces keys, and code never
   checks for a profile id.
5. **Settings, not identity.** No hostnames, IP addresses other than loopback, user names,
   personal paths, or machine names. A profile describes a hardware class anyone can own.

## Schema

[`schema.json`](schema.json) is the JSON Schema of a profile (contract v2), and the profile tests
validate every file here and in `community/` against it. A profile without the v2 keys still
loads.

```yaml
profile:
  id: amd-unified-64gb        # must equal the file name
  role: serving               # serving | ingest
  description: "..."          # shown in the startup banner
  reason: "it runs the language model ... through Vulkan."   # ends the recommendation sentence
  match:                      # selection rules, see "Automatic selection"
    os: [windows, linux]
    cpu_contains: "Ryzen AI Max"
    gpu_vendor: amd
    unified_memory: true
    backends: [vulkan]
    memory_gb: { min: 64, max: 128 }
  expect:
    unified_memory_gb_min: 64
  # Runtime blocks, read by tools/ rather than merged into a component:
  inference:
    model: qwen3.5-4b-q4_k_m  # a tools/models.yaml name (a GGUF)
    ctx_size: 8192            # context size in tokens
  fusion:                     # optional, read by the fusion service
    context_budget_tokens: 6000  # prompt budget that fits ctx_size (see below)
    max_tokens: 1024             # answer length limit (see below)
    max_concurrent_answers: 1    # answers at the same time, within llama.parallel (see below)
  llama:
    backend: vulkan           # selects the llama.cpp release asset (tools/llama.yaml)
    gpu_layers: 99            # run-all adds --n-gpu-layers 99 to every llama-server
    parallel: 1               # optional: slots of the inference server (see below)
  ollama:                     # optional: only with classifier.backend ollama
    host: "http://127.0.0.1:11434"
    num_parallel_hint: 6      # what OLLAMA_NUM_PARALLEL should be at least
  setup:
    extras: [classifier]      # optional Python extras tools/setup.py adds

components:                   # sparse overlays, keyed by agent plugin id
  filesystem:
    classifier:
      max_concurrent_classify: 2

measured:                     # observations, kept apart from the settings
  date: "2026-08"
  tools: { ollama: "..." }
```

Everything under `profile:` other than `id`, `role`, `description`, `reason`, `match`, and
`expect`, plus every top-level key other than `profile` and `components`, is a runtime block. The loader keeps
those blocks as they are in `Profile.runtime`, for tools such as `tools/setup-llama.py`.

`inference` sets the model and context size of the inference server (`llama-server` on
127.0.0.1:8005). `model` is the `name` of a GGUF entry in [`tools/models.yaml`](../tools/models.yaml),
whose `profiles:` must list the profile so the model download fetches it; `ctx_size` is passed as
`--ctx-size`. `tools/run-all.py` reads both for the services marked `from_profile: inference` in
`tools/run-all.yaml`. Without the block (or one of its keys) the values there apply: Qwen3.5-4B
Q4_K_M with 8192 tokens, the same as `cpu-16gb`.

`fusion` holds the fusion settings that follow the hardware, all whole numbers above 0:
`context_budget_tokens`, the estimated token budget of one answer's prompt
(`fusion.contextBudgetTokens` in `polder.yaml`), `max_tokens`, the answer's length limit
(`fusion.maxTokens`), and `max_concurrent_answers`, how many answers may run at the same time
(`fusion.maxConcurrentAnswers`, see [Answers at the same time](#answers-at-the-same-time)). The
fusion service reads them from the active profile and applies them over the `fusion` section of
`polder.yaml`; the matching environment variable, such as `POLDER_FUSION_CONTEXT_BUDGET_TOKENS`,
wins over both, and a profile value that replaces a different value in `polder.yaml` is logged once
at startup.

Fusion's default budget of 6000 fits 8192 tokens, with an answer limit of 1024. A profile with
another `ctx_size` sets the same share of its own room for the prompt: (`ctx_size` - 1024) x 6000
/ (8192 - 1024), rounded down to a hundred, which is 12800 for 16384 tokens. Recompute it when you
change `ctx_size`. A profile with a larger context can also raise `max_tokens`, so a list answer
runs longer before the note that it was cut off: the Macs with 32 GB or more set 1536. The budget
and the limit together must leave at least an eighth of `ctx_size` free, for the token estimate
(12800 + 1536 = 14336 of 16384 leaves 2048), so raise `max_tokens` only together with a lower
budget. The profile tests check both rules for every profile. A profile without `max_tokens` keeps
the default of 1024.

`llama.gpu_layers` (a whole number, 0 or more) is the number of model layers llama.cpp offloads to
the GPU. `tools/run-all.py` passes it as `--n-gpu-layers <value>` to every `llama-server` service it
starts, unless that service's `extra_args` in `tools/run-all.yaml` already pass `-ngl`,
`--gpu-layers`, or `--n-gpu-layers`. Without the key the command line is unchanged, and `--list`
shows the flag where it applies.

`llama.parallel` (a whole number, 1 or more) is the number of slots of the inference server:
how many answers it computes at the same time. `tools/run-all.py` passes it as
`--parallel <value>` to the services marked `from_profile: inference` only (the embedding server
keeps llama.cpp's own slots), unless their `extra_args` already pass `-np` or `--parallel`. The
trade-off, for the pinned llama.cpp build (b13581):

| Setting | Slots | Context of one answer | What happens with two long answers at once |
|---|---|---|---|
| unset (shipped) | 4, one shared cache | all of `ctx_size` | They share `ctx_size`; when it runs full, llama.cpp pauses the newest answer and recomputes it later |
| `parallel: 1` | 1 | all of `ctx_size` | The second waits in llama-server's queue until the first is done |
| `parallel: N` | N, split cache | `ctx_size` / N, rounded up to 256 | Each runs in its own part; one part must hold a whole answer |

One slot must hold fusion's prompt budget plus the answer (`context_budget_tokens` +
`max_tokens`); with `parallel: N`, raise `ctx_size` N times (and check the memory budget) or the
answers fail. run-all logs the slots and the context per slot of the inference server at every
start, `--list` shows them, and it warns when one slot is smaller than the budget. The profile
tests check fusion's budget against one slot. `apple-silicon-64gb` sets `parallel: 2` with
`ctx_size: 32768`, after the measurement of
[#464](https://github.com/polder-ai/polder/issues/464), and `amd-unified-64gb` sets it with
`ctx_size: 16384`; the other profiles leave the key unset until they are measured. See
[Inference benchmark](../docs/operations/maintenance.md#inference-benchmark).

### Answers at the same time

More slots do not make fusion send more answers at once. It writes one answer at a time and lets
the other questions wait, unless `max_concurrent_answers` in the profile, or
`fusion.maxConcurrentAnswers`, allows more ([#529](https://github.com/polder-ai/polder/issues/529)).
The limit is the lower of that setting and `llama.parallel`, or 1 when the profile leaves
`parallel` unset; fusion logs it at startup, with a warning when the slots lower it.

No shipped profile sets the key, because two answers at once are not a plain win. In the
measurement of #464 on `apple-silicon-64gb`, sent straight to the inference server, the second
answer no longer waited about 33 s for its turn, but both were written at 44 and 39 tokens per
second instead of 62. Measure it through fusion before you set it:
`tools/bench-inference.py --fusion-url http://127.0.0.1:8001 --parallel 2`, once with 1 and once
with 2.

Fusion keeps no slot free. The document classifier uses the same slots without fusion, and rewriting
a follow-up question takes a free place or is skipped. If either needs room next to the answers, set
`max_concurrent_answers` below `parallel`.

### Ollama

`ollama` is optional. Only a profile whose filesystem classifier runs on Ollama
(`components.filesystem.classifier.backend: "ollama"`, as on the ingest profiles) needs it:
`host` is the address `tools/run-pipelines.py` checks before a run, and `num_parallel_hint` the
`OLLAMA_NUM_PARALLEL` to set. The serving profiles leave it out, because their classifier uses the
inference server.

## Automatic selection

`python -m polder_sdk.profile select` detects the hardware with
[`polder_sdk.hardware`](../docs/operations/hardware-detection.md) and recommends a profile:

```text
$ uv run python -m polder_sdk.profile select
Recommended: apple-silicon-32gb. This computer has 36 GB of memory and a graphics processor that shares that memory (Apple M3 Pro), so it runs the language model and the embeddings on the graphics processor through Metal.
Matching profiles: apple-silicon-32gb (7 rules), cpu-16gb (0 rules)
```

When a machine misses a profile only on memory, `select` warns about the nearest larger profile
it misses, not about every larger one. An 8 GB Mac hears about `apple-silicon-16gb`; a Mac that
matches one of the four Apple Silicon profiles gets no such warning.

`--with-llama <path to llama-server>` also asks the installed llama.cpp which devices it can use;
without it, the backends are inferred from the GPUs. `--json` prints the result as one JSON
object, and `--role ingest` chooses among the ingest profiles. The exit code is 0 when a profile
can be used, 2 when the user must choose (see below), and 1 on an error.

`--report FILE` selects for the hardware in a saved report instead of this computer. The file is
the JSON that `python -m polder_sdk.hardware` prints; see
[Saving a report and selecting from it](../docs/operations/hardware-detection.md#saving-a-report-and-selecting-from-it).
It probes nothing, reads and writes no `state.json`, and cannot be combined with `--with-llama`: a
`llama` block saved in the report is used as it is. A file that is unreadable, is not a hardware
report, or has a newer `schema_version` than Polder reads exits with 1.

The rules are data in the profiles, never code:

1. Only profiles of the requested role (default `serving`) take part.
2. A profile matches when every rule in its `match` holds. The **most specific match wins**: the
   one with the most rules (`memory_gb.min` and `memory_gb.max` count as two).
3. Two profiles that match equally well are a tie. The tests run every shipped profile (and the
   community ones) against a set of synthetic hardware reports and fail on a tie, so a new
   profile must be more or less specific than the ones it overlaps.
4. `cpu-16gb` has no rules, so it matches every machine. If it is the best match, or nothing
   matches, it is recommended; below its 16 GB the recommendation carries a warning. It is the
   only profile id code refers to (`FALLBACK_PROFILE_ID`).
5. The GPU rules (`gpu_vendor`, `gpu_memory_gb_min`, `unified_memory`) must all hold for one and
   the same GPU.

| `match` key | Holds when |
|---|---|
| `platform` | `Linux`, `Darwin`, or `Windows` equals the platform |
| `cpu_contains` | the CPU name contains the text (case-insensitive) |
| `os` | the OS is `macos`, `windows`, or `linux`; one name or a list |
| `arch` | the architecture is `x86_64` or `arm64`; one name or a list |
| `gpu_vendor` | a GPU is from `apple`, `amd`, `nvidia`, or `intel`; `none` holds when there is no such GPU. One name or a list. |
| `backends` | llama.cpp offers every listed backend: `metal`, `vulkan`, `cuda`, `cpu` (from `--list-devices`, else inferred from the GPUs) |
| `memory_gb` | `min` and/or `max`: the memory the OS shows, in GB, with 2 GB of slack below `min`. On a machine with a firmware GPU carve-out, that is what remains after it. `max` means "a larger sibling is preferred above this": it is never a hard limit (the setup wizard still offers the profile on a bigger computer, marked "not recommended") and not a proxy for GPU memory. |
| `gpu_memory_gb_min` | the GPU can use at least this much memory: llama.cpp's figure, else dedicated memory (plus shared memory with unified memory) |
| `unified_memory` | the GPU shares system memory (`true`) or not (`false`), as the hardware report says: reported on Apple Silicon and by llama.cpp's Vulkan backend, inferred on Windows (see [Unified memory](../docs/operations/hardware-detection.md#unified-memory)). Unknown satisfies neither, and a discrete card is usually unknown, so do not rely on `false`. |

### Never switching silently

The choice is recorded in `state.json`: in the data directory (`<data>/state.json`) when
`POLDER_DATA_DIR` is set, else in `data/state.json` of the checkout. Next to the profile id it
holds a fingerprint of the hardware (OS, architecture, CPU name, memory in whole GB, and the GPUs)
and those facts themselves, so a change can be named:

```json
{
  "profile": {
    "id": "amd-unified-64gb",
    "chosen": "auto",
    "recorded_at": "2026-11-14T09:30:00+00:00",
    "hardware_fingerprint": "sha256:0123456789abcdef",
    "hardware": { "os": "windows", "arch": "x86_64", "cpu": "...", "memory_gb": 96, "gpus": ["amd: ..."] }
  }
}
```

- `tools/setup.py --profile auto` detects the hardware after the python phase and uses the
  recommendation. A successful setup run records the profile it used, from `auto`, `--profile`,
  or `POLDER_PROFILE` (`python -m polder_sdk.profile record <id>` does the same by hand).
- On the same hardware, a recorded profile stays, even when the recommendation differs; `select`
  says so in a warning.
- When the fingerprint changed and the recommendation differs from the recorded profile, `select`
  proposes a profile but does not switch (exit code 2), and `setup --profile auto` stops before it
  installs anything and asks for an explicit `--profile <id>`: the recommendation, or the recorded
  one to keep it.
- When the fingerprint changed but the recommendation is the recorded profile, nothing the profile
  decides changes, so nothing needs confirming. `select` names the change in a notice and exits 0.
  `setup --profile auto` records the new fingerprint, names the change once, and continues. Only
  `setup` or `record` writes `state.json`; `select` stays read-only.
- `select --report FILE` does not read `state.json` either: it compares nothing with the recorded
  profile and reports no hardware change.
- `tools/run-all.py --profile auto` starts the recorded profile. When the hardware changed since,
  it warns and keeps that profile.
- An explicit `--profile <id>` or `POLDER_PROFILE` always wins over detection.

## Fingerprints: `match` and `expect`

`match` and `expect` describe the machine a profile is meant for. Outside automatic selection they
never block anything, because running a profile elsewhere is sometimes legitimate (rebuilding a
shard on a spare machine, for example). A mismatch of `platform`, `cpu_contains`, or `expect` is
logged as a warning at startup:

```
profile 'strix-halo-128gb': CPU 'Apple M3 Max' does not contain 'AMD'
profile 'strix-halo-128gb': profile expects >= 96 GB of memory, measured 36 GB; models from this profile may not fit
```

| Key | Checked at startup against |
|---|---|
| `match.platform` | `Linux`, `Darwin`, or `Windows` |
| `match.cpu_contains` | case-insensitive substring of the CPU brand name (`/proc/cpuinfo`, `sysctl`, or the registry's processor name on Windows, such as `AMD RYZEN AI MAX+ PRO 395 w/ Radeon 8060S`, not `PROCESSOR_IDENTIFIER`) |
| `expect.unified_memory_gb_min` | total physical memory visible to the OS, with 2 GB of slack. On machines with a firmware GPU carve-out, that is what remains after it. |

## Memory: the models must fit

A profile's models have to fit in the memory of the machine it selects. `polder_sdk.model_fit`
compares the two. The check never blocks: `tools/setup.py` and `polder doctor` warn when a profile
does not fit, and setup goes on with the download (see
[Troubleshooting](../docs/troubleshooting.md#doctor-or-setup-says-the-models-do-not-fit)).

**What the profile needs**, in GB (2^30 bytes), is the sum of:

- the `size` of every GGUF model the profile uses: the `kind: gguf` entries in
  [`tools/models.yaml`](../tools/models.yaml) whose `profiles:` list names the profile or is
  empty, the same set setup downloads;
- a context allowance for each of those models: `inference.ctx_size` of the profile (else
  `memory_fit.default_ctx_size`) times the model's `context_bytes_per_token`;
- `server_overhead_gb` for each llama-server;
- `cpu_extra_gb` of each of those models, only with `llama.backend: cpu`: what llama.cpp's CPU
  build takes on top (see [Extra memory on the processor](#extra-memory-on-the-processor));
- `stack_gb`: the agents, fusion, rerank, document tools, the gateway, and run-all;
- `system_reserve_gb`: the operating system and desktop, plus headroom.

Only GGUF models count. Ollama models, and the models that run inside a Python service (the
`bge-m3` embedding model and the cross-encoder of the rerank service), are not counted yet.

**What the machine has** depends on `llama.backend`. With `cpu` there is one pool, the system
memory. With a GPU backend there are two: graphics memory must hold the GGUF part (models and
context), and system memory holds the rest, and the GGUF part as well when the GPU shares system
memory. The graphics memory is llama.cpp's figure for the device when it is known (`--with-llama`),
else the one in the hardware report. When a figure is unknown, the check is skipped and says so.
A profile that uses no llama.cpp models (its language model runs on Ollama) is skipped as well,
because the check counts only GGUF models; the profile test accepts that skip.

The allowances are the `memory_fit:` block of `tools/models.yaml`:

| Key | Default | Meaning |
|---|---|---|
| `default_ctx_size` | 8192 | context size, in tokens, for a profile without `inference.ctx_size` |
| `server_overhead_gb` | 0.5 | memory each llama-server needs besides the model and its context |
| `stack_gb` | 4.0 | the rest of the Polder stack |
| `system_reserve_gb` | 3.0 | what the operating system and desktop keep |

These are estimates, until someone measures them. Change a number only with a measurement behind
it, and put the measurement in the pull request.

### Context bytes per token

Every GGUF model that an `inference.model` can name must have `context_bytes_per_token` in
`tools/models.yaml`: the memory the context (the KV cache) takes for one token. It depends on the
model, so a profile that brings a new inference model brings this number too. To measure it, start
`llama-server` with the model and an explicit context size, and read the KV buffer line of its
startup log. llama.cpp b11803 prints it as:

```text
llama_kv_cache:       MTL0 KV buffer size =   256.00 MiB
```

Divide the size in bytes by the context size you passed: with `--ctx-size 8192`,
`256 * 1048576 / 8192 = 32768` bytes per token (Qwen3.5-4B, measured on Metal). The wording of the
line differs a little between llama.cpp versions and backends; use the size and the context size.

Start the server by hand. `tools/run-all.py` starts the inference server with `--log-disable`
(see `tools/run-all.yaml`), so `uv run polder logs` does not show the line. Find the installed
`llama-server`, check the model file against its pin, and start the server on a port no Polder
service uses, with a throwaway key and the same hardening flags run-all passes:

```bash
uv run python tools/setup-llama.py --active-server    # prints JSON; "server" is the path
uv run python tools/download-models.py verify --only <model name>
export LLAMA_API_KEY="$(openssl rand -hex 16)"
<path to llama-server> --model models/<model file>.gguf --ctx-size 16384 \
  --n-gpu-layers 99 --host 127.0.0.1 --port 8099 --no-ui --no-slots \
  --no-cors-credentials --verbose
```

On Windows the binary is `llama-server.exe`, the command goes on one line without the `\`, and you
set the key with `$env:LLAMA_API_KEY = "<random value>"`. Read the KV buffer line from the
server's own output, then stop it with Ctrl+C. A model with linear-attention layers (Qwen3.5 and
3.6) also logs a `llama_memory_recurrent: ... RS buffer size` line: a fixed per-sequence state
that does not grow with the context, so leave it out of the division. A
`context_bytes_per_token` in `tools/models.yaml` whose comment says "derived from config.json, not
measured" waits for this measurement.

### Extra memory on the processor

`cpu_extra_gb` is the private memory of the inference server on llama.cpp's CPU build, less the
context and `server_overhead_gb`. Start Polder with the profile, run
`uv run python tools/bench-inference.py`, and then read the larger of the two `llama-server`
processes: `PrivateMemorySize64` from `Get-Process llama-server` on Windows, or `RssAnon` plus
`VmSwap` in `/proc/<pid>/status` on Linux. For Qwen3.6-35B-A3B that was 13.5 GB, so
`13.5 - 0.3 - 0.5 = 12.7`. Leave the field out for a model nobody measured, such as Qwen3.5-4B
(`cpu-16gb`): never guess it.

### Checking a profile

```bash
uv run python -m polder_sdk.profile fit cpu-16gb
uv run python -m polder_sdk.profile fit amd-unified-64gb --report hardware-report.json
```

The command checks the profile against this computer; `--with-llama <path to llama-server>` adds
llama.cpp's device figures, and `--json` prints the result as one JSON object. `--report FILE`
checks it against the hardware in a saved report instead, so you can check a profile for a
computer you do not have (see
[Saving a report and selecting from it](../docs/operations/hardware-detection.md#saving-a-report-and-selecting-from-it)).
`--with-llama` and `--report` exclude each other. The exit code is 0 when the check ran, whether
the profile fits or not, and 1 on an error.

### The profile test

The profile tests check every profile in `profiles/` and `profiles/community/`: it must fit the
smallest machine its own `match` rules select. That machine has the higher of `match.memory_gb.min`
and `expect.unified_memory_gb_min` as its memory, minus the 2 GB of slack that selection allows. Its
graphics memory is `match.gpu_memory_gb_min` minus the same slack, or, for a profile for unified
memory (`match.unified_memory: true` or an `expect.unified_memory_gb_min`), the same figure as its
memory. When the rules give no memory figure, the test fails and asks you to state
`match.memory_gb.min`, `match.gpu_memory_gb_min`, or `match.unified_memory`. A profile whose models
cannot fit its own minimum needs a smaller model, a smaller `ctx_size`, or a higher minimum.

## Measurements

Numbers belong in the top-level `measured:` block, not in comments next to the settings: what you
observed (throughput, latency, parity), when, and with which tool versions. Settings stay readable,
and readers can tell a measured fact from a recommendation. An empty `measured: {}` says that no
one has published numbers for the class yet.

For the inference server, `tools/bench-inference.py` prints a ready-made block with the key
`inference_by_prompt_size`: prompt and generation speed and time to first token at several prompt
sizes, with the date, the llama.cpp build, and the method. Paste it under `measured:`. See
[Inference benchmark](../docs/operations/maintenance.md#inference-benchmark).

## Contributing a profile

New hardware classes start as community profiles in [`community/`](community/). A good pull
request:

1. Adds `profiles/community/<id>.yaml`. Name it after the hardware class, not after a machine:
   vendor or platform, then the memory size (`intel-arc-32gb`, `rtx4090-64gb`).
2. Sets `role`, a `description` with CPU, memory, GPU or accelerator, and OS, a `reason`, and
   `match` / `expect` rules that select the class without tying with an existing profile.
3. Overrides only keys that exist in the agents' `config.example.yaml`, each with a one-line
   reason in a comment.
4. Puts measurements in `measured:` with the date, the tool versions, and the method.
5. Uses only models whose license allows the intended use, and adds any new model to
   `tools/models.yaml` with its `license` (and a `license_warning` for restricted terms). The
   profile's id goes into the `profiles:` of every model it needs, its `inference.model` included.
6. Passes the profile tests, which validate every committed profile (including `community/`)
   against `schema.json`, merge it against the agents' base configs, fail on unknown components
   or keys, and fail when two profiles tie on a synthetic hardware report:

   ```bash
   uv run pytest packages/sdk/tests/test_profile.py packages/sdk/tests/test_profile_schema.py \
     packages/sdk/tests/test_profile_selection.py -q
   ```

Open the [new system profile](https://github.com/polder-ai/polder/issues/new?template=new_profile.yml)
issue first if you are unsure whether a class deserves its own profile. Profiles that prove
themselves on several machines can move from `community/` to `profiles/`.
