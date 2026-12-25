# Hardware detection

`polder_sdk.hardware` reports what a machine has: operating system and CPU architecture, memory,
CPU features, and GPUs with their memory. It is the input for choosing a system profile
automatically, so that nobody has to pick one by hand. The report only states facts; it does not
choose a profile.

```bash
uv run python -m polder_sdk.hardware
uv run python -m polder_sdk.hardware --with-llama runtime/llama.cpp/<build>/llama-server
```

The command prints a JSON report on stdout and always exits with 0. A probe that fails or times
out does not stop the report: it adds a line to `errors`, and the fields it would have filled stay
`null`. Add `--compact` to print the JSON on one line.

## What it reports

| Field | Meaning |
|---|---|
| `os`, `arch` | `windows`, `macos`, or `linux`; `x86_64` or `arm64`, the same names `tools/llama.yaml` uses. `arch` is the machine's native architecture. |
| `platform` | `Windows`, `Darwin`, or `Linux`, the values of a profile's `match.platform` |
| `python_arch`, `translated` | The interpreter's architecture, and whether it runs under emulation (x64 Python on Windows on ARM, Rosetta on a Mac) |
| `cpu` | Name, logical and physical cores, and `avx2`, `avx512f`, `neon` (`null` when unknown) |
| `memory.visible_bytes` | Memory the operating system can use |
| `memory.installed_bytes` | Physical memory, where it is cheaply known (Windows and macOS). On a machine with a firmware GPU carve-out it is larger than `visible_bytes`. |
| `gpus[]` | One entry per GPU: `source`, `name`, `vendor`, PCI `vendor_id` and `device_id`, `dedicated_memory_bytes`, `shared_memory_bytes`, `unified_memory` with `unified_memory_source` (see [unified memory](#unified-memory)), and where known `driver`, `pci_slot`, and `cores` |
| `llama` | With `--with-llama`: the devices llama.cpp sees, with total and free memory |
| `errors` | Probes that failed, as `probe: reason` |
| `schema_version` | Raised when a field changes meaning or disappears. `select --report` reads every version up to the one it knows, ignores fields it does not know, and refuses a newer version. |

Memory values are in bytes. What `dedicated_memory_bytes` and `shared_memory_bytes` mean depends on
the source:

| `source` | Dedicated | Shared |
|---|---|---|
| `dxgi` (Windows) | `DedicatedVideoMemory`. On an APU this is the firmware carve-out. | `SharedSystemMemory`: system RAM the GPU may borrow |
| `drm` (Linux, amdgpu) | `mem_info_vram_total`: VRAM or the carve-out | `mem_info_gtt_total`: system RAM the GPU can map |
| `system_profiler` (macOS) | VRAM of a discrete GPU on an Intel Mac | Apple Silicon: the unified memory (`unified_memory: true`) |
| `nvidia-smi` | `memory.total` | not reported |

## Where the facts come from

| | Windows | macOS | Linux |
|---|---|---|---|
| Architecture | `IsWow64Process2`, else `PROCESSOR_ARCHITEW6432` / `PROCESSOR_ARCHITECTURE` | `uname`, corrected by `sysctl.proc_translated` | `uname` |
| Memory | `GlobalMemoryStatusEx`, `GetPhysicallyInstalledSystemMemory` | `sysctl hw.memsize` | `/proc/meminfo` |
| CPU | Registry brand string, `GetLogicalProcessorInformationEx`, `IsProcessorFeaturePresent` | `sysctl` | `/proc/cpuinfo` |
| GPUs | DXGI `EnumAdapters1` | `system_profiler SPDisplaysDataType -json` | `/sys/class/drm/card*/device`, plus `nvidia-smi` when it is on PATH |

On Windows the module never calls WMI. On Python 3.12 and later `platform.machine()` goes through
WMI, which can hang indefinitely when the WMI service is stuck, and `Win32_VideoController.AdapterRAM`
wraps at 4 GB. The Microsoft Basic Render Driver and other software adapters are left out. If DXGI
fails, `nvidia-smi` is used instead when it is installed. Older Windows builds can report `avx2:
false` on a CPU that supports it, because they predate the feature flag.

Every external command runs without a shell and with a short timeout: 5 seconds for `sysctl`, 10
for `nvidia-smi` and DXGI, 15 for `system_profiler`, and 30 for `llama-server --list-devices`,
because backend start-up can take a few seconds.

## llama.cpp devices

`--with-llama <path>` runs `llama-server --list-devices` and parses lines such as:

```text
Vulkan0: AMD Radeon(TM) 8060S Graphics (111227 MiB, 105666 MiB free)
```

Each device gets an `id` (`Vulkan0`, `MTL0`, `CUDA0`), a `backend` (`vulkan`, `metal`, `cuda`,
`rocm`, ...), and its total and free memory. Vulkan devices that report `uma: 1` share system
memory and get `unified_memory: true`. A CPU-only build lists no devices, so its `devices` list is
empty. This is not an error. This stage shows what the installed llama.cpp build can actually use,
which the system probes alone cannot.

## Unified memory

`unified_memory` is `true` for a GPU that uses system memory as its own, as an Apple Silicon GPU
or an AMD Ryzen AI Max (Radeon 8060S) does. `null` means unknown: no source says so either way.
That is not the same as `false`, and a discrete card normally stays `null`.
`unified_memory_source` says how the value is known:

| `unified_memory_source` | Meaning |
|---|---|
| `reported` | A source states it: the Vulkan backend's `uma: 1` (or `uma: 0`) log flag, or an Apple Silicon GPU in `system_profiler` |
| `inferred` | Derived from memory figures on Windows, by the rules below |
| `null` | `unified_memory` is unknown |

On Windows, `llama-server --list-devices` from the pinned llama.cpp builds prints no `uma` flag,
and DXGI has no field for it, so the value is inferred for the DXGI entries in `gpus[]` and the
llama.cpp devices with the same name. An AMD or Intel adapter with shared system memory counts as
unified when either of these holds:

- **The firmware carve-out is its dedicated memory.** On an integrated GPU, `DedicatedVideoMemory`
  is system RAM that the firmware sets aside, so installed RAM minus visible RAM is about that
  amount (at least 90% of it, at most 2 GB more). A discrete card's memory is its own and leaves
  the visible RAM alone.
- **llama.cpp sees more than the dedicated memory.** A llama.cpp device with the adapter's name
  has a total memory more than 1.1 times the adapter's dedicated memory. A discrete card's device
  memory is its VRAM, about the dedicated memory.

A llama.cpp device then gets `true` as well, and an adapter gets `true` when its device reports
`uma: 1`. A reported value always wins over an inference. A larger `SharedSystemMemory` than
dedicated memory alone proves nothing: Windows lets every adapter, discrete cards included, borrow
a share of the RAM, often half. NVIDIA cards stay `null`, and a llama.cpp device whose name
matches more than one adapter is left as it is.

## From report to profile

The report is the input of automatic profile selection
([ADR 0010](../adr/0010-hardware-detection-and-profile-contract-v2.md)). The rules live in the
profiles, in `match` (see [System profiles](https://github.com/polder-ai/polder/blob/main/profiles/README.md#automatic-selection)),
and `polder_sdk.profile` applies them:

```bash
uv run python -m polder_sdk.profile select                       # recommendation, in a sentence
uv run python -m polder_sdk.profile select --json --with-llama runtime/llama.cpp/<build>/llama-server
python3 tools/setup.py --profile auto                            # detect, choose, record
```

The setup wizard's hardware job (run-all's `/jobs`) asks the first installed GPU build in the
order of `tools/llama.yaml`, not the build `active.json` names, so a bundle that activates its
CPU build still reports the Vulkan devices; it skips a build without `setup-llama.py`'s marker or
installed with `--allow-unpinned`, and with only a CPU build it asks none.

`setup --profile auto` adds `--with-llama` itself when a GPU build of llama.cpp is installed. It
reads the active build from `runtime/llama.cpp/active.json` through
`uv run python tools/setup-llama.py --active-server`, which only reads and never downloads. A
CPU-only build is not asked, and when nothing is installed, the backends are inferred as described
below. If the record cannot be read, setup warns once and infers them too.

```text
Recommended: amd-unified-64gb. This computer has 96 GB of memory and a graphics processor that shares that memory (AMD Radeon(TM) 8060S Graphics), so it runs the language model and the embeddings on the graphics processor through Vulkan, which answers about two to three times faster than the processor alone.
```

`select --json` also gives the sentence as data, for a page in another language (#391):
`reason_code` (`recommended` or `no_match`) with `reason_params` (`memory_gb`, `gpu` as `none`,
`unified`, `dedicated`, or `other`, `gpu_name`, `gpu_memory_gb`, and for a recommendation the
`profile` and its own English ending, `because`), and `warning_details`, one
`{"code", "params", "text"}` per entry of `warnings`, in the same order. The setup wizard words
these itself; it shows the English text for a code it does not know. `notice_details` does the
same for `notices` (the hardware changed, but the recorded profile still fits and stays).

How the report becomes the facts the rules check:

| Rule | Comes from |
|---|---|
| `os`, `arch`, `platform` | the same fields of the report |
| `cpu_contains` | `cpu.name` |
| `memory_gb` | `memory.visible_bytes`, in GB (1024³ bytes), with 2 GB of slack below a minimum |
| `gpu_vendor` | `gpus[].vendor`; only `apple`, `amd`, `nvidia`, and `intel` count, so a VM's virtual adapter means `none` |
| `unified_memory` | `gpus[].unified_memory` as described under [Unified memory](#unified-memory), else that of the GPU's llama.cpp device. `null` (unknown) does not satisfy `unified_memory: true` or `false`. |
| `gpu_memory_gb_min` | the llama.cpp device's total memory; else dedicated memory, plus shared memory for a unified GPU |
| `backends` | with `--with-llama`: `cpu` plus the backends of the listed devices. Without it, inferred: `metal` for an Apple GPU on macOS, `vulkan` for an AMD, NVIDIA, or Intel GPU on Windows and Linux, `cuda` for NVIDIA as well. |

Selection applies the [Unified memory](#unified-memory) rules itself to a report that lacks them,
such as a JSON report saved by an older version; it is the same code, not a second rule. For
`unified_memory` and `gpu_memory_gb_min`, a llama.cpp device belongs to the GPU with the same name
or, when there is one GPU and one llama.cpp GPU device, to that GPU: Linux often reports no name
for an integrated GPU.

The hardware fingerprint in `state.json` hashes `os`, `arch`, the CPU name, the visible memory in
whole GB, and each GPU's vendor, name, and dedicated memory in whole GB. A memory upgrade, a new
GPU, or a different firmware carve-out changes it; noise of a few hundred MB does not. When it
changes and the recommendation differs from the recorded profile, Polder proposes a profile and
keeps the current one until the user confirms. When the recommendation is the recorded profile,
`setup --profile auto` records the new fingerprint, names the change once, and continues;
`select` stays read-only and exits 0. run-all and `polder doctor` keep warning about the changed
fingerprint until setup runs.

### Saving a report and selecting from it

A saved report lets someone else see what Polder would recommend for your computer, without
access to it. Save the report on the computer in question:

```bash
uv run python -m polder_sdk.hardware --with-llama runtime/llama.cpp/<build>/llama-server > hardware-report.json
```

Leave out `--with-llama` when llama.cpp is not installed. Before `uv sync` has run,
`python3 packages/sdk/src/polder_sdk/hardware.py > hardware-report.json` does the same (`py -3` on
Windows). Give `--with-llama` a path relative to the checkout: `llama.server_path` in the report
holds the path exactly as you typed it.

Then select from the file, on any computer that has the repository:

```bash
uv run python -m polder_sdk.profile select --report hardware-report.json
```

The output is the same as for `select` without the option, with a `Report: <file>` line in front.
`--json` and `--role ingest` work as well; the JSON names the file in `report_file` and has no
`state_file`. With `--report`, `select`:

- reads the file and nothing else: it does not probe this computer, and it ignores `state.json`
  and the profile recorded there, so there is no comparison and no hardware change to report;
- never writes anything;
- cannot be combined with `--with-llama` (a usage error, exit 2). A `llama` block saved in the
  report is used as it is; without one, the backends are inferred as described above;
- exits with 1 and a message, naming the field, when it cannot read the file, when the file is not
  a hardware report, or when its `schema_version` is newer than this version of Polder reads. Make
  the report with this version of Polder, or update Polder.

A report from someone else is untrusted input, so the reader also refuses one that is larger than
1 MiB, has more than 64 GPUs or llama.cpp devices or more than 256 error lines, holds a size or count
outside 0 to 2^63, a string longer than 1,024 characters (4,096 for an error line), or a control
character in any field other than the error lines.

Windows PowerShell 5.1 writes a `>` redirect as UTF-16. `--report` reads that, plain UTF-8, and
UTF-8 with a byte order mark.

Check the report before you attach it to an issue, see [Privacy](#privacy).

#### Turning a report into a test fixture

Maintainers use a report from an issue to reproduce a selection and to extend the tests:

1. Run `uv run python -m polder_sdk.profile select --report hardware-report.json` and compare the
   recommendation with what the reporter expected.
2. Translate the report by hand into a builder function in
   `packages/sdk/tests/test_profile_selection.py`, next to the existing ones. Round the sizes with
   `_gb()`, set `server_path="llama-server"`, and leave out `pci_slot`, so that the fixture holds
   no data that identifies the machine. Never paste `errors` into a fixture: it holds operating
   system error text that can include full file paths with a user name. Keep only the probe label
   (for example `gpu.dxgi: ...`) or leave `errors` empty.
3. Add the function to `FIXTURES` and its expected profile to the parametrized
   `test_the_shipped_profiles_pick_the_expected_class`. The JSON round-trip and tie tests that
   run over `FIXTURES` then cover it as well.

### Measured: UMA frame buffer size on an AMD Ryzen AI Max

Measured on one machine: an AMD Ryzen AI Max+ PRO 395 with a Radeon 8060S and 128 GB, on
Windows 11 with the Vulkan build of llama.cpp b11803. Sizes are in GB of 1024³ bytes.

| UMA frame buffer | Visible memory | DXGI dedicated | DXGI shared | llama.cpp `Vulkan0` | `unified_memory` | `--profile auto` |
|---|---|---|---|---|---|---|
| 32 GB | 95.8 GB | 31.8 GB | 76.6 GB | 111227 MiB | `true`, inferred | `amd-unified-64gb` |
| 64 GB | 63.8 GB | 63.8 GB | 47.8 GB | 114458 MiB | `true`, inferred | `amd-unified-64gb` |

At both sizes, installed memory minus visible memory is 0.4 GB more than the dedicated memory,
so the carve-out rule under [Unified memory](#unified-memory) recognizes the GPU. The llama.cpp
rule holds as well: the device's total is 3.4 and 1.75 times the dedicated memory. At 64 GB the
visible memory is just under the 64 GB that `amd-unified-64gb` asks for, and the profile matches
through the 2 GB of slack of `memory_gb`. After the frame buffer changes, selection reports a
hardware change and keeps the recorded profile, because the recommendation is the same.

Still to be measured on real machines: other frame buffer sizes (a few hundred MB, 16 GB,
96 GB, and the firmware's automatic setting), the same figures on Linux, and whether
`--list-devices` reports `uma: 1` there on Linux.

## Checking whether a profile's models fit

A profile can be right for a machine's hardware class and still be too big for the memory it has.
`polder_sdk.model_fit` compares what a profile's language models need with the memory in the
report. `tools/setup.py` runs it before the download and `polder doctor` shows it under the
profile check. Both only warn. The rule and the allowances are in [System
profiles](https://github.com/polder-ai/polder/blob/main/profiles/README.md#memory-the-models-must-fit).

```bash
uv run python -m polder_sdk.profile fit cpu-16gb                                      # this computer
uv run python -m polder_sdk.profile fit amd-unified-64gb --with-llama runtime/llama.cpp/<build>/llama-server
uv run python -m polder_sdk.profile fit amd-unified-64gb --report hardware-report.json  # a saved report
```

Without an option the command detects this computer. `--with-llama` adds llama.cpp's figures for
the graphics memory, which are better than the ones of the system probes. `--report FILE` reads a
report saved as described under [Saving a report and selecting from it](#saving-a-report-and-selecting-from-it),
so you can check a profile against another computer. It probes nothing and cannot be combined with
`--with-llama`. `--json` prints the result as one JSON object.

The exit code is 0 when the check ran, whether the profile fits or not, and 1 on an error, such
as an unknown profile or a report that cannot be read. When the memory or the graphics memory is
unknown, the check is skipped and says which figure is missing; that is not an error either. A
profile that uses no llama.cpp models is skipped too, and the message says so.

Known limits: the allowances are estimates until they are measured. On macOS, `doctor` compares
with the total memory, not with the working-set limit that Metal enforces on the graphics
processor, so it is optimistic there. Only GGUF models count; the embedding model and the
cross-encoder that run inside Python services, and Ollama models, are not counted yet. For
`cpu-16gb` the check also leaves out the weights that llama.cpp repacks on the processor, because
nobody has measured them for its model ([#429](https://github.com/polder-ai/polder/issues/429)).

## Privacy

The report holds hardware facts: no host name, serial numbers, or attached displays. Two fields can
hold a path, and a path can contain a user name:

- `llama.server_path` stores the path given to `--with-llama` exactly as typed. Pass a path
  relative to the checkout, such as `runtime/llama.cpp/<build>/llama-server`, not an absolute one.
- `errors` holds the reason a probe failed, and that text can name a path.

The report is printed locally and never sent anywhere. It leaves the computer only when you attach
it to an issue or pull request. Open the file and check these two fields first, and replace
anything personal. `os_version`, `gpus[].driver`, and `pci_slot` together are a weak fingerprint of
one machine, not personal data; blank `pci_slot` before you attach the report if you prefer.
`state.json` keeps the same hardware facts (CPU and GPU names, memory) next to the chosen profile,
in the user's own data directory.

## Using it before the environment exists

The module imports the Python standard library only and nothing else from `polder_sdk`, so a
bootstrap script can load it by path before `uv sync` has run:

```python
import importlib.util
import sys

spec = importlib.util.spec_from_file_location(
    "polder_hardware", "packages/sdk/src/polder_sdk/hardware.py"
)
module = importlib.util.module_from_spec(spec)
sys.modules["polder_hardware"] = module
spec.loader.exec_module(module)
print(module.detect_hardware().to_json())
```

`python3 packages/sdk/src/polder_sdk/hardware.py` works as well.
