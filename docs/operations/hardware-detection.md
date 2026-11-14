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
| `gpus[]` | One entry per GPU: `source`, `name`, `vendor`, PCI `vendor_id` and `device_id`, `dedicated_memory_bytes`, `shared_memory_bytes`, `unified_memory`, and where known `driver`, `pci_slot`, and `cores` |
| `llama` | With `--with-llama`: the devices llama.cpp sees, with total and free memory |
| `errors` | Probes that failed, as `probe: reason` |
| `schema_version` | Raised when a field changes meaning or disappears |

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

## Privacy

The report holds hardware facts only: no host name, user name, serial numbers, or attached displays.
It is printed locally and never sent anywhere.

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
