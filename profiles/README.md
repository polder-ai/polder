# System profiles

A system profile tunes Polder for one class of hardware. It is a small YAML overlay on the agents'
base configuration: the handful of values that differ between, say, a CPU-only serving box and a
GPU-equipped ingest machine. The base `config.example.yaml` of every agent stays complete and
runnable on its own; a profile changes only what it names.

| Profile | Role | Hardware class |
|---|---|---|
| [`cpu-16gb`](cpu-16gb.yaml) | serving | any x86-64 or ARM64 machine, 6 or more cores, 16 GB RAM, no GPU needed; verified on Apple Silicon |
| [`strix-halo-128gb`](strix-halo-128gb.yaml) | ingest | AMD Ryzen AI Max (Strix Halo), 128 GB unified memory, Vulkan |
| [`apple-silicon-36gb`](apple-silicon-36gb.yaml) | ingest | Apple Silicon, 36 GB unified memory, Metal |

**Which one?** One laptop, any platform: `cpu-16gb`. The other two are ingest machines for larger
corpora.

Community-contributed profiles live in [`community/`](community/), for example
`strix-halo-serving`, which runs the whole serving stack on a Strix Halo machine.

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

```yaml
profile:
  id: strix-halo-128gb        # must equal the file name
  role: ingest                # serving | ingest
  description: "..."          # shown in the startup banner
  match:                      # optional fingerprint, see below
    platform: Linux           # Linux | Darwin | Windows
    cpu_contains: "AMD"
  expect:
    unified_memory_gb_min: 96
  # Runtime blocks, read by tools/ rather than merged into a component:
  llama:
    backend: vulkan           # selects the llama.cpp release asset (tools/llama.yaml)
    gpu_layers: 99            # run-all adds --n-gpu-layers 99 to every llama-server
  ollama:
    host: "http://127.0.0.1:11434"
    num_parallel_hint: 6      # what OLLAMA_NUM_PARALLEL should be at least
  setup:
    extras: [classifier]      # optional Python extras tools/setup.py adds

components:                   # sparse overlays, keyed by agent plugin id
  filesystem:
    classifier:
      max_concurrent_classify: 6

measured:                     # observations, kept apart from the settings
  date: "2026-08"
  tools: { ollama: "..." }
```

Everything under `profile:` other than `id`, `role`, `description`, `match`, and `expect`, plus
every top-level key other than `profile` and `components`, is a runtime block. The loader keeps
those blocks as they are in `Profile.runtime`, for tools such as `tools/setup-llama.py`.

`llama.gpu_layers` (a whole number, 0 or more) is the number of model layers llama.cpp offloads to
the GPU. `tools/run-all.py` passes it as `--n-gpu-layers <value>` to every `llama-server` service it
starts, unless that service's `extra_args` in `tools/run-all.yaml` already pass `-ngl`,
`--gpu-layers`, or `--n-gpu-layers`. Without the key the command line is unchanged, and `--list`
shows the flag where it applies.

## Fingerprints: `match` and `expect`

`match` and `expect` describe the machine a profile is meant for. They never block anything,
because running a profile elsewhere is sometimes legitimate (rebuilding a shard on a spare
machine, for example). A mismatch is logged as a warning at startup:

```
profile 'strix-halo-128gb': CPU 'Apple M3 Max' does not contain 'AMD'
profile 'strix-halo-128gb': profile expects >= 96 GB of memory, measured 36 GB; models from this profile may not fit
```

| Key | Checked against |
|---|---|
| `match.platform` | `Linux`, `Darwin`, or `Windows` |
| `match.cpu_contains` | case-insensitive substring of the CPU name (`/proc/cpuinfo`, `sysctl`, or `PROCESSOR_IDENTIFIER` on Windows) |
| `expect.unified_memory_gb_min` | total physical memory visible to the OS, with 2 GB of slack. On machines with a firmware GPU carve-out, that is what remains after it. |

## Measurements

Numbers belong in the top-level `measured:` block, not in comments next to the settings: what you
observed (throughput, latency, parity), when, and with which tool versions. Settings stay readable,
and readers can tell a measured fact from a recommendation. An empty `measured: {}` says that no
one has published numbers for the class yet.

## Contributing a profile

New hardware classes start as community profiles in [`community/`](community/). A good pull
request:

1. Adds `profiles/community/<id>.yaml`. Name it after the hardware class, not after a machine:
   vendor or platform, then the memory size (`intel-arc-32gb`, `rtx4090-64gb`).
2. Sets `role`, a `description` with CPU, memory, GPU or accelerator, and OS, and `match` /
   `expect` so a mismatch is noticed.
3. Overrides only keys that exist in the agents' `config.example.yaml`, each with a one-line
   reason in a comment.
4. Puts measurements in `measured:` with the date, the tool versions, and the method.
5. Uses only models whose license allows the intended use, and adds any new model to
   `tools/models.yaml` with its `license` (and a `license_warning` for restricted terms).
6. Passes the profile tests, which merge every committed profile (including `community/`)
   against the agents' base configs and fail on unknown components or keys:

   ```bash
   uv run pytest packages/sdk/tests/test_profile.py -q
   ```

Open the [new system profile](https://github.com/polder-ai/polder/issues/new?template=new_profile.yml)
issue first if you are unsure whether a class deserves its own profile. Profiles that prove
themselves on several machines can move from `community/` to `profiles/`.
