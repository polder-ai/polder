# 0010. Hardware detection and profile contract v2

- **Status:** Proposed
- **Date:** 2026-11-13

## Context

A system profile tunes Polder for a hardware class ([profiles/README.md](https://github.com/polder-ai/polder/blob/main/profiles/README.md)).
Today the user picks one by id with `POLDER_PROFILE` or `--profile`. The profile header has
`match` (`platform`, `cpu_contains`) and `expect` (`unified_memory_gb_min`), and both only warn
(`packages/sdk/src/polder_sdk/profile.py`). The rule "code never checks a profile id" holds.

A user who does not know what a profile is cannot choose one. Gaps:

- Detection reads only the platform, the CPU name, and total memory. It knows nothing about GPUs or
  what llama.cpp can use.
- The inference model and its context size are hardcoded in `tools/run-all.yaml`, not taken from
  the profile.
- On Windows, WMI queries can hang with Python 3.12 and later (`packages/sdk/src/polder_sdk/device.py`),
  and `Win32_VideoController.AdapterRAM` caps at 4 GiB. Setup tools may use only the standard
  library and PyYAML, because they run before the virtual environment exists.
- On machines with unified memory, such as an AMD Ryzen AI Max laptop, the memory the OS reports
  depends on a firmware setting that reserves part of it for graphics.
- Changing the embedding engine changes the vectors (`profiles/strix-halo-128gb.yaml`), so a profile
  switch can force a re-index.

## Decision

**Detection lives in a new module `polder_sdk.hardware`, standard library only, in two stages:**

1. **Hardware signals, before any download.** OS and architecture, visible and installed memory,
   CPU name and features, and GPU vendor, name, and memory. Sources per OS: DXGI through `ctypes`
   on Windows, `sysctl` and `system_profiler SPDisplaysDataType -json` on macOS, and
   `/sys/class/drm` on Linux, plus `nvidia-smi` when it exists. Every subprocess has a timeout.
   Detection never uses WMI.
2. **What the runtime can use, after llama.cpp is installed.** `llama-server --list-devices`. Its
   output format is not documented, so the parser is defensive, and an empty or unreadable result
   means CPU.

The result is a `HardwareReport`, a new additive contract in `packages/shared-types` and the SDK.
The gateway exposes it to the setup wizard and the settings page.

**Selection rules are data in the profiles (profile contract v2):**

- `match` gains `gpu_vendor`, `backends` (what stage 2 reported), and memory ranges with a minimum
  and a maximum. Existing keys keep their meaning.
- The **most specific match wins**: the profile whose constraints all hold and that has the most
  constraints. CI checks that no two profiles tie for the same synthetic report.
- `cpu-16gb` stays the fallback that matches every machine.
- A new `inference` block sets the inference model and context size (`inference: {model,
  ctx_size}`). `tools/run-all.yaml` reads them from the profile instead of hardcoding them.
- Code still never checks a profile id.

**Never switch silently:**

- The chosen profile and a fingerprint of the hardware are stored in `state.json` in the data
  directory ([ADR 0007](0007-per-user-data-directory.md)).
- When the fingerprint changes, Polder detects again and asks the user. It says when the change
  requires re-indexing.
- The user can override the recommendation. If the chosen profile needs more memory than detected,
  Polder warns before it continues.
- An explicit `POLDER_PROFILE` or `--profile` still wins over detection.

## Consequences

- A user who never heard of profiles gets a working one, with a sentence that explains the choice
  in terms of memory and graphics hardware.
- New profiles can target real hardware classes, for example a serving profile for AMD unified
  memory with 64 GB or more and one for Apple Silicon with 32 GB or more. Each is a YAML file,
  not code.
- The DXGI code through `ctypes` is new, Windows-specific code that needs tests on real machines.
  The memory reported on unified-memory machines must be measured per firmware setting.
- Whether the pinned llama.cpp build reports device memory in `--list-devices`, and whether it
  accepts `--device none` to fall back to the CPU, is not verified yet. A driver update can make
  llama.cpp fall back to the CPU without an error, so the launcher checks after loading that the
  model runs on the expected device and tells the user if it does not.
- The profile schema changes. `profiles/README.md`, the profile validation in CI, and the
  contributed profiles are updated together. A v1 profile without the new keys still loads.

## Alternatives considered

- **Use psutil and NVIDIA's management library.** Better coverage, but not available before the
  virtual environment exists, and they add dependencies. Rejected.
- **Detect in a native shell (Rust).** Good for a desktop app, but a second implementation of the
  same rules, and absent in a checkout or on a server. Rejected; a later shell may call the Python
  module or emit the same `HardwareReport`.
- **Selection rules in code.** Shorter to write, but breaks the rule that code never checks a
  profile id, and contributors could no longer add a hardware class with a YAML file. Rejected.
- **Re-detect on every start and switch automatically.** Rejected: a switch can change the
  embedding engine and silently invalidate the index.

## Amendments

**Amendment (2026-11, issue #60).** A changed fingerprint asks the user only when it would change
the profile. When the recommendation for the new hardware is the recorded profile, every rule of
that profile still holds, so nothing the user agreed to changes: no other model, embedding engine,
or index. `tools/setup.py --profile auto` then records the new fingerprint, names the change once,
and continues; warnings that apply are still shown. When the recommendation differs, including
when the recorded profile no longer fits, Polder keeps the recorded profile and asks, as before.
`select` stays read-only; only a successful setup run or `record` writes `state.json`. run-all and
`polder doctor` keep warning about the changed fingerprint until setup runs. Startup fingerprint
checks use the CPU name from `polder_sdk.hardware`, the same source selection and the fingerprint
use.
