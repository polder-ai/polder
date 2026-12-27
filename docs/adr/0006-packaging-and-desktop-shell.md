# 0006. Packaging and desktop shell

- **Status:** Proposed
- **Date:** 2026-11-13

> **Update (2026-12-03):** 0.1.0-beta.2 shipped the Node.js 26 move instead. The Tauri shell and
> the tray icon described below move to a later beta, which has no version number yet. See the
> [roadmap](../roadmap.md).

## Context

Today a user needs uv, Node.js with Corepack, a C/C++ toolchain, Git, and Ollama before Polder
runs. They start the stack from a terminal with `tools/run-all.py`, which supervises up to nine
child processes, and keep that terminal open. That works for developers. The beta targets people
who have never opened a terminal: they should download one file per operating system, open it, and
reach a cited answer without installing anything else.

Facts that constrain the choice:

- The Python side has heavy native dependencies: torch and sentence-transformers for the reranker,
  faiss-cpu, numpy, lxml, and cryptography (`agents/filesystem/pyproject.toml`,
  `services/rerank/pyproject.toml`). The only native Node module at runtime is `better-sqlite3`
  (`apps/api/package.json`).
- `uv.lock` already pins every Python dependency, and `tools/llama.yaml` pins one llama.cpp build
  with a SHA-256 per platform asset.
- `tools/run-all.py` is a tested, cross-platform supervisor. On Windows it already keeps children
  in a kill-on-close job object (`tools/win_supervision.py`).
- The gateway does not serve the web UI yet. In development the UI runs under `ng serve`
  (`tools/run-all.yaml`, `apps/api/src/main.ts`).
- Comparable local AI desktop apps (Jan, Ollama, LM Studio) bundle their inference engine and run
  it as a child process of a small shell. Jan uses a Tauri shell with sidecars
  ([Tauri sidecars](https://v2.tauri.app/develop/sidecar/)).

The beta ships in two steps, called beta.1 and beta.2 below, before the first stable release
("launch").

## Decision

We ship **bundled runtimes, not a frozen application**:

- **Python:** a relocatable CPython from
  [python-build-standalone](https://gregoryszorc.com/docs/python-build-standalone/main/running.html)
  with a virtual environment built from `uv.lock` at build time (`uv sync --locked --no-dev
  --no-editable`). The bundle runs the same packages that CI tests.
- **Node:** the official `node` binary with the built gateway and its production dependencies,
  including a prebuilt `better-sqlite3`.
- **Inference:** the llama.cpp build pinned in `tools/llama.yaml`.
- **Supervisor:** the existing `tools/run-all.py`, started by the bundled CPython. It stays the
  single parent of every service (see [ADR 0015](0015-process-model-and-stop-protocol.md)).
- **Web UI:** the gateway serves the built web UI on the same origin, so the app is one address
  on `127.0.0.1`.

The shell in front of the bundle grows in two steps:

- **beta.1: a launcher without a native window.** It sets up the per-user data directory
  ([ADR 0007](0007-per-user-data-directory.md)), starts the supervisor, waits until the gateway
  answers, and opens the default browser. It offers start, stop, and status.
- **beta.2: a [Tauri v2](https://v2.tauri.app/distribute/) shell.** A tray or menu-bar app that
  owns the supervisor as a sidecar and shows the gateway URL in a window. The bundle under it does
  not change.

We do **not** freeze Python with PyInstaller or Nuitka, and we do not ship Docker in the desktop
path. Docker compose may come later as a separate channel for Linux servers.

## Consequences

- Users install nothing else: no Python, Node.js, compiler, Ollama, or terminal.
- One build per operating system and architecture, driven by the lockfiles. A dependency bump
  needs no packaging-specific fixes, because nothing is frozen.
- The installer is large. torch dominates the payload, and the Linux torch wheels pull in the CUDA
  stack (`uv.lock`). A CPU-only torch index for the bundle, and a reranker without torch, are
  follow-up work. The payload size is not measured yet.
- Models are not in the installer. The setup phase fetches them, or the user imports a model pack
  ([ADR 0008](0008-network-policy-and-model-provisioning.md)).
- The gateway must serve static files with a strict content security policy and `nosniff`. That is
  a new attack surface and gets a security review.
- beta.1 has no window of its own. A user who closes the browser tab must use the launcher to stop
  Polder. beta.2 fixes that with a tray icon.
- The Tauri shell adds a Rust toolchain to the release build, and depends on the system webview
  (WebView2 on Windows, WebKitGTK on Linux).
- Every nested binary must be signed once signing starts
  ([ADR 0014](0014-signing-and-distribution.md)). A bundle with many native libraries makes macOS
  notarization harder; that is tested before launch.
- The developer path does not change: a git checkout still uses `tools/setup.py` and
  `tools/run-all.py`.

## Alternatives considered

- **Freeze each service with PyInstaller or Nuitka.** Six Python entry points would each embed
  torch and faiss. Users report multi-gigabyte outputs and slowdowns when freezing torch
  ([PyInstaller issue 8211](https://github.com/pyinstaller/pyinstaller/issues/8211)), and every
  dependency bump can break hidden imports. Rejected: the frozen bits are not what CI tests.
- **A Node single executable for the gateway.** Single executable applications are still under
  active development, and native addons such as `better-sqlite3` must be extracted and loaded by
  hand ([Node.js docs](https://nodejs.org/api/single-executable-applications.html)). Rejected:
  shipping the `node` binary is simpler and gives the same result.
- **An Electron shell.** It works, but adds about 85 to 250 MB on top of the same payload (third
  party estimates, not measured) and a Chromium security-update cadence. Tauri uses the system
  webview. Rejected for the shell; the bundle under it would be the same.
- **Docker compose as the desktop path.** Docker Desktop passes GPUs through only for NVIDIA on
  Windows with WSL 2, and not Metal on macOS
  ([Docker GPU support](https://docs.docker.com/desktop/features/gpu/)). Its license limits
  free use by larger organizations
  ([Docker Desktop license](https://docs.docker.com/subscription/desktop-license/)), and the
  install is a developer task. Rejected for the desktop; kept as a possible Linux-server channel.
- **An installer that runs today's setup on first start.** It would download Python packages and
  Node modules after installation. Rejected: it needs a network connection and a toolchain at
  first run, and conflicts with [ADR 0008](0008-network-policy-and-model-provisioning.md).
- **A Tauri shell from beta.1.** Rejected for beta.1 only: a launcher without a window proves the
  bundle with less work, and the shell can follow without changing the bundle.

## Implementation note (2026-11)

The beta.1 bundle (`tools/build-bundle.py`, `tools/bundle.yaml`) differs from the decision above in
these points. The decision stays: the runtimes are bundled and nothing is frozen.

- **No virtual environment.** The Python packages from `uv.lock` are installed into the
  python-build-standalone interpreter itself. A virtual environment records the absolute path of
  its base interpreter, and a bundle must run from any folder. Console-script launchers record that
  path too, so the build removes them. Services run through
  `python -I -m polder_sdk.bundle run <console-script>`, which looks the command up in the
  installed entry points. The `Polder.cmd` and `Polder.command` entries start the launcher the same
  way, with `-I`.
- **Node.js runtime with the deployed gateway.** The bundle carries the official `node` binary and
  the gateway as built by `pnpm deploy --prod`, with its production dependencies. The web app is
  built into the bundle, and the gateway serves it.
- **No top folder in the ZIP.** The files sit at the root of the archive, so the person who
  extracts it chooses the install folder. The installation guide asks for a short path.
- **llama.cpp backend.** The build ships the backends named per target in `tools/bundle.yaml`. The
  default build follows the backend of the recorded profile (#78); the first backend listed for the
  target is the fallback that `runtime/llama.cpp/active.json` names.
- **Unsigned.** The beta.1 bundles are not signed or notarized, as
  [ADR 0014](0014-signing-and-distribution.md) decides. The installation guide
  ([Install Polder](../install.md)) shows the Windows and macOS warnings.

## Amendment (2026-12): a Python tray icon on Windows first

The tray or menu-bar icon from the decision ships before the Tauri shell, on Windows only (#236).
It is a small Python process in the bundle, `polder_launcher.tray_win32`, that draws the icon with
`Shell_NotifyIconW` through `ctypes` and a hidden window: no new dependency and no new runtime. It
reads the supervisor's control channel the way `polder status` does, runs the `polder` commands for
its menu, and opens no port. `polder tray` starts it outside the console and the job of run-all, so
it outlives both, and one named mutex keeps it to one icon per user and installation. Starting it
with Windows is opt-in, per user, and reversible (a value under the user's `Run` key).

The Tauri shell stays the decision for the desktop app. It replaces this tray when it lands; the
state mapping in `polder_launcher.tray` has no Win32 in it, so the shell can reuse the same rules.
macOS gets its menu-bar icon in the next amendment.

## Amendment (2026-12): the macOS menu bar icon

The macOS bundle gets its icon the same way, as a Python process (#236). `polder_launcher.tray_macos`
draws a status item in the menu bar with AppKit, which it reaches from the bundled Python through
`ctypes` and the Objective-C runtime. It adds no dependency and no native binary, loads only
frameworks that macOS ships, reuses the state mapping and the actions of `polder_launcher.tray`,
reads the supervisor's control channel as the Windows icon does, and opens no port. The rejected
options:

- **PyObjC.** It works, but it adds large native libraries to the bundle for one menu.
- **A Swift helper.** It needs a Swift toolchain in the build, and a second program that has to
  exchange messages with the launcher (IPC).
- **JXA (JavaScript for Automation).** It can build the same menu, but there is no practical way
  to test that code.

The icon is a monochrome template glyph, drawn by `polder_launcher.glyph` with the standard
library. macOS tints a template for a light or dark menu bar. We chose it over a colored badge, and
the uploaded logo is not used on macOS (it is on Windows). The state shows by shape (a hollow ring for
starting and stopping, a disc with an exclamation mark for a problem, a faded glyph for stopped),
never by color alone. The menu's first line and the tooltip say it in words.

Notifications are left out, on macOS and on Windows. An unsigned process outside an app bundle
cannot post them under Polder's name.

Every `polder start` of a bundle that leaves Polder running starts the icon, also a slow or partly
failed one, with `--no-tray` to skip it; a source checkout starts it only through `polder tray`. One exclusive lock on `tray.lock` next to `run.json`
keeps it to one icon per user and installation. "Open at Login" is opt-in and reversible: one
LaunchAgent in the user's `~/Library/LaunchAgents`, active at the next login, never loaded with
`launchctl` by Polder.

The Tauri shell stays the decision for the desktop app. It replaces this icon when it lands, as it
replaces the Windows tray, and the shared state mapping carries over.

## Amendment (2026-12): notifications on Windows, macOS waits

This replaces "Notifications are left out" in the amendment above, for Windows (#412). The Windows
icon shows a notification when Polder stopped unexpectedly and when indexing finished with errors:
the two events a user must act on. It uses `NIF_INFO` on the icon that is already there, which works
for unsigned builds and adds no dependency. Each event shows once, names no document, and the menu
item "Show notifications" switches both off.

macOS shows none until Polder has a signed app bundle
([ADR 0014](0014-signing-and-distribution.md)) or the desktop shell. `UNUserNotificationCenter`
needs a signed bundle, and `osascript -e 'display notification'` works without one but shows Script
Editor as the sender, which a user cannot recognize as Polder or switch off under its name. The rules
for both events are in `polder_launcher.tray` without any Win32, so either one can reuse them.
