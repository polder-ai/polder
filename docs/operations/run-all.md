# Process supervisor (run-all)

`tools/run-all.py` starts every service of a native Polder installation in parallel, prefixes
each line of their output with `[<service>]`, restarts a service that crashes, can write a daily
log file, and stops everything cleanly on Ctrl+C or through its control channel. It runs on
Linux, macOS, and Windows and needs only the uv workspace (PyYAML and `polder-sdk`).

Most people never call it directly: the `polder` command starts it in the background and talks
to it (see [The `polder` command](#the-polder-command)). Developers who want the output in their
terminal run it as shown below.

## The `polder` command

`polder` (the `polder-launcher` package in `packages/launcher`) starts one run-all in the
background, without a console, and drives it through run-all's control channel. It never starts
a service itself ([ADR 0015](../adr/0015-process-model-and-stop-protocol.md)). Run it from the
Polder folder:

| Command | What it does |
|---|---|
| `uv run polder start` | checks the ports, starts `tools/run-all.py --detached`, waits until the gateway answers, and opens <http://127.0.0.1:3000/> |
| `uv run polder status` | the supervisor, each service's state and whether its port answers, skipped services, index runs |
| `uv run polder index [--retry-failed]` | starts indexing the documents, without a second terminal; `--retry-failed` also parses the files that failed before (after setting up OCR or LibreOffice) |
| `uv run polder logs [--follow] [-n N]` | the end of the newest daily log, and with `--follow` the new lines as they come |
| `uv run polder stop` | stops cleanly (see [Stopping](#stopping)) and reports which services stopped cleanly and which had to be killed |
| `uv run polder doctor` | checks uv, Node.js, pnpm, the profile (and whether its models fit in memory), the data directory, the run file, and per service the configuration, the models and llama.cpp, and the ports, and says how to fix each problem |

`polder start` options: `--profile <id>` (default: `auto` when `tools/setup.py` recorded a profile
for this computer, else none), `--no-browser`, `--timeout <s>` (600), and for developers `--only`,
`--skip`, `--config`, and `--skip-build`, which it passes on to run-all. When Polder already runs,
`start` only opens the browser. Before it starts anything it runs `run-all.py --preflight` with
the same arguments; a port that a service needs and another program holds stops it with the
program's name and pid (from `lsof` on Linux and macOS, `netstat` and `tasklist` on Windows,
when those answer quickly). run-all checks the ports again itself and exits with code 3 before it
starts anything. Exit codes of `polder`: 0 done, 1 failed, 3 not running (`status`, `index`) or a
port is taken (`start`).

The supervisor's output goes to the daily log in `<data>/logs/run-all/` (with `POLDER_DATA_DIR`)
or `data/logs/run-all/` in the checkout; what it prints before that log is open goes to
`run-all.console.log` in the same folder, which `polder start` shows when run-all stops while
starting.

When the local-administrator tool `tools/admin-url.py` exists, `polder start` runs it with
`--launcher` and opens the link it prints instead of the plain address, provided the link starts
with the gateway's address. It opens the link without printing it. Without the tool nothing
changes.

### Double-click

The Polder folder has a file to double-click for each desktop:

- **macOS**: `Polder.command`. Terminal opens, runs `uv run polder start`, and you can close it
  once the browser shows Polder. On a problem it waits for Return so you can read it.
- **Windows**: `Polder.cmd` (Explorer) or `polder.ps1` (PowerShell; any `polder` command as an
  argument, `start` by default). Both stay open on a problem.
- **Linux**: no file ships; a desktop entry does the same. Save it as
  `~/.local/share/applications/polder.desktop` with your Polder folder in `Path` and `Exec`:

```ini
[Desktop Entry]
Type=Application
Name=Polder
Comment=Start Polder and open it in the browser
Path=/home/you/polder
Exec=sh -c 'cd /home/you/polder && UV_PYTHON_DOWNLOADS=never uv run --no-sync --offline polder start'
Terminal=true
Categories=Office;
```

The double-click files run `uv run --no-sync --offline polder start` with
`UV_PYTHON_DOWNLOADS=never`, so they never install or download anything. After an update, run
setup again before you double-click. When Windows refuses to run `polder.ps1` because it came from
the internet, allow it once with `Unblock-File .\polder.ps1`, or for one PowerShell window with
`Set-ExecutionPolicy -Scope Process RemoteSigned`; do not turn the execution policy off.

### Windows status icon

`polder start` of a Windows bundle starts the icon too (`--no-tray` skips it), and so does
`polder tray` (`.\Polder.cmd tray` in a bundle). Either starts `polder_launcher.tray_win32` with the
windowless `pythonw.exe` when there is one, in its own process outside the caller's console and
job, so closing the terminal or stopping run-all does not end it. A named mutex per user and
installation keeps it to one icon. Every few seconds it reads the run file and `GET /status` over
the control channel, as `polder status` does, and maps the answer to running, starting, stopping,
stopped, or problem (a service that restarts or stays down, setup mode, or no answer). Its menu runs
`polder start`, `stop`, `index`, `doctor`, and `diagnostics` without a window (the doctor's
report is redacted and written to `doctor-report.txt` next to the logs, the diagnostics report to
`diagnostics-report.txt`, and each is opened; nothing is uploaded), opens the newest log, and
opens the gateway address only when it is a loopback address. It opens no port of its own.
`polder tray --autostart on|off` writes or removes the value `Polder tray` under
`HKCU\Software\Microsoft\Windows\CurrentVersion\Run`. When an existing value starts the tray
of another Polder install folder, or an existing Start menu shortcut starts its `Polder.cmd`, and
that folder is gone or its `bundle.json` names an older release than this bundle's (SemVer or PEP
440; a release that cannot be compared, or a network path, is left alone), `polder start` of a
bundle prints a note that names the folder. It only reads the shortcut (a pure-Python `.lnk`
reader) and the value; it rewrites neither, as unrequested rewrites of a shortcut or a Run value
look like persistence to security software (#453). A Start menu folder redirected to a network
share (a UNC path in `APPDATA`) is not looked at; a mapped drive letter counts as local, as only
the text of the path is checked. The tray's menu item "Use this folder for the
shortcut and autostart" is enabled in exactly that case and re-points both: a newer release takes
over, an older one does not take back. The tray looks on its polling thread, so opening the menu
reads nothing. For a bundle on a mapped drive or a share, Windows saves the shortcut's target only
in network form; `polder shortcut`, its `--remove`, and doctor compare that text with the bundle
folder and never look it up. The shortcut is written in process through the Shell's
`IShellLinkW` COM object, without starting another program. Nothing creates either without that
request.

The tray shows a notification for two events (#412), each once, as a balloon of the icon it already
has (`NIF_INFO`):

- **Polder stopped unexpectedly.** The tray saw this supervisor running, and two polls in a row
  then find its run file while its process is gone or its port is closed. A clean stop removes the
  file, and a supervisor that was seen stopping never counts.
- **Indexing finished with errors.** An entry of `index` in `GET /status` ended with an exit code
  other than 0 and 2 (2 means there was nothing to index), in the state `failed` or `interrupted`,
  or with `files_failed` above 0. `index` lists only the runs that were started through run-all, so
  every 15 seconds the tray also asks each agent for its last run (`GET /v1/status` on loopback).
  That covers the runs on a schedule and after an upload; a run that both name is told once. Runs that
  had ended before the tray's first look are skipped, and of several runs that end within those 15
  seconds only the last counts. The text has a count, never a file name.

"Show notifications" in the menu switches both off. The choice is in `tray.json` next to `run.json`
(`{"notifications": false}`); without the file they are on.

### macOS status icon

`polder tray` (`./Polder.command tray` in a bundle) starts `python -I -m polder_launcher.tray_macos`
from the installation's interpreter, in a new session, so closing the terminal does not end it.
It draws a status item in the menu bar with AppKit, which it reaches through `ctypes` and the
Objective-C runtime: no extra package and no compiled helper. It reads the run file and
`GET /status` over the control channel every few seconds, as the Windows icon and `polder status`
do, and shows the same five states. The glyph is a monochrome template image that macOS tints for a
light or dark menu bar; the state shows in its shape (plain: running, hollow ring: starting or
stopping, disc with an exclamation mark: problem, faded: stopped) and in the tooltip. The menu has
a greyed state line, then Open Polder, Start, Stop, Index the documents, Show the log, Run doctor,
Collect diagnostics, Open at Login, and Quit. Start, Stop, and Index run the `polder` commands without a window; Start
passes `--no-tray`, because the icon already runs. The log and the doctor's report open in the
default text editor (`open -t`), never through a symbolic link; the reports are owner-only (0600).
Service names from the status lose control and format characters before they are shown. It opens no port of its own and posts no notifications. The uploaded
logo is not used on macOS.

On a bundle, every `polder start` that leaves Polder running also starts the icon: from
`Polder.command`, `Polder.app`, and a start that finds Polder already running. That includes a start
that times out or reports a service that could not start while run-all keeps running; a run-all
that has ended gets no icon. `polder start --no-tray` skips it. Without a desktop session (a login
over SSH) `polder start` does not start it, and the icon itself ends at once. A source checkout
starts the icon only through `polder tray`. A failure to start the icon never fails
the start. One icon runs per user and installation: it holds an exclusive lock on `tray.lock` next
to `run.json`, and a second icon ends at once. Errors of the icon go to `<data>/logs/tray/tray.log`
(256 KB, one rotated copy); the icon has no console. Quit, while Polder is not stopped, asks
**Stop Polder**, **Keep Polder running**, or **Cancel**.

`polder tray --autostart on|off` (the menu item "Open at Login") writes or removes
`~/Library/LaunchAgents/io.github.polder-ai.polder.tray.plist`, a LaunchAgent that runs the icon at
login (`RunAtLoad`, no `KeepAlive`). It takes effect at the next login: Polder never calls
`launchctl`. It is off by default, and nothing writes the file without that request. A file of that
name that Polder did not write, or that runs another installation's icon, is not reported as on;
choosing the item replaces it, as you asked for this installation. A symbolic link in its place is
never written through. macOS can show a "Background Items
Added" notice and list the item under the name of the bundled `python3`; this has not been
checked on a Mac yet. The icon exists on Windows and macOS only; `polder tray` on Linux says so and
exits with code 1.

## Start the platform

Run `tools/setup.py` once first. For a first run, follow the
[first-answer tutorial](../first-answer.md), which covers setup, start, and a first question.
After setup:

```bash
.venv/bin/python tools/run-all.py --list                     # show the inventory, start nothing
.venv/bin/python tools/run-all.py --profile cpu-16gb         # start everything that is enabled
```

Then open <http://127.0.0.1:3000>: the API gateway serves the web app and its API on that one
address. Before it starts anything, run-all builds the web app
(`pnpm --filter @polder-ai/web build`, into `apps/web/dist/web/browser`) when the build is
missing or older than its sources, for example after a `git pull`. Otherwise it reuses the build
and says it is up to date. `--skip-build` skips this check and serves whatever build is there.

On Windows use `.venv\Scripts\python.exe`. `uv run python tools/run-all.py` works too. Started
with a Python that lacks PyYAML, run-all re-runs itself with `.venv` (Linux and macOS) or prints
the command to use (Windows). Missing prerequisites (uv, pnpm, the venv, `node_modules`, the
llama.cpp binary, models) are listed once at startup; `--bootstrap` runs `tools/setup.py` first.

An agent starts only when it has a configuration of its own: `agents/<id>/config.yaml`, or the
environment variable named by `config_env` in `tools/run-all.yaml` (see
[Agents and their manifests](#agents-and-their-manifests)). Setup creates
`agents/filesystem/config.yaml` from the example. The `confluence` and `jira` agents need
credentials, so run-all skips them with one notice each until you copy their
`config.example.yaml` to `config.yaml` and edit it.

## What it starts

The inventory is `tools/run-all.yaml`. As shipped:

| Service | Type | Port | Runs |
|---|---|---|---|
| `ollama` | `ollama` | 11434 | `ollama serve`, optional: started only when a configured component uses Ollama, and skipped when something already listens or the binary is not installed |
| `inference` | `llama-server` | 8005 | OpenAI-compatible inference server |
| `embedding-shared` | `llama-server` | 8010 | shared query-embedding server |
| `filesystem-agent` | `uv` | 7777 | `uv run polder-filesystem-server` |
| `confluence-agent` | `uv` | 8888 | `uv run polder-confluence-server` |
| `jira-agent` | `uv` | 9999 | `uv run polder-jira-server` |
| `fusion` | `uv` | 8001 | `uv run polder-fusion` |
| `rerank` | `uv` | 8004 | `uv run polder-rerank` |
| `document-tools` | `uv` | 8007 | `uv run polder-document-tools` |
| `api` | `pnpm` | 3000 | `pnpm --filter @polder-ai/api serve` (`dev` with `--dev`, `start` with `--prod`); serves the built web app |
| `web` | `pnpm` | 4200 | `pnpm --filter @polder-ai/web dev`, the `ng serve` dev server (only with `--dev`) |
| `proxy` | `caddy` | 443 | optional reverse proxy, disabled |

Everything binds to `127.0.0.1`. Services start without ordering; each consumer retries a
dependency that comes up late. Ingestion is not a service: run `uv run polder index` (the
filesystem agent) or `uv run polder-<agent>-pipeline` when a source changed.

### When run-all starts Ollama

run-all starts the `ollama` service only when a configured component uses Ollama. It reads the
config of each configured agent, with the active profile's overlay, and checks these keys. The
rules live in `tools/run-all.yaml` under the service's `needed_when:`.

| Agent | Key | Needs Ollama when |
|---|---|---|
| `filesystem` | `classifier.backend` | `ollama`, or the key is absent (the filesystem agent's default) |
| `filesystem` | `parsers.ocr.vlm_enabled` | `true` |
| `confluence` | `ocr.vlm_enabled` | `true` |
| `jira` | `media.vlm_enabled` | `true` |

A rule counts whether or not the agent's own service runs, so an ingest machine that runs
pipelines by hand still gets Ollama. An agent without a config file does not count. A config that
run-all cannot read counts as needing Ollama.

When no rule matches, run-all logs `ollama skipped: not started: no configured service uses it
(classifier.backend: ollama or vision OCR)`; the text in parentheses is the service's
`needed_for:`. This check comes before `skip_if_listening`, so its reason is the one shown.
`polder doctor` and `polder status` show the same reason. To run the platform with Ollama,
configure a component to use it (for example `classifier.backend: ollama`). Naming `ollama` in
`--only` starts it even when nothing uses it, alongside the other services you name:
`uv run python tools/run-all.py --only ollama` starts Ollama alone.

### Ollama and the network

When Polder starts Ollama, it sets `OLLAMA_NO_CLOUD=1`. That turns off Ollama's cloud features
(cloud models and web search) and its fetch of model recommendations from ollama.com, which
otherwise repeats about every 4 hours and is signed with a per-install key. Without it, Ollama
0.32.1 on macOS opened an HTTPS connection to ollama.com within half a second of starting. Pulls
from the Ollama registry (`ollama pull`) still work.

An Ollama that already listens on `127.0.0.1:11434`, such as the tray app or a system service, is
left alone. Polder does not start, stop, or configure it, so its cloud setting is yours. To turn
the cloud features off there, set `OLLAMA_NO_CLOUD=1` for that Ollama, or set
`"disable_ollama_cloud": true` in `~/.ollama/server.json` (see Ollama's FAQ).

### The llama-server API key

llama-server answers any web page open in your browser: it reflects every `Origin` with
credentials and does not check the `Host` header. run-all therefore starts every `llama-server`
service with an API key:

- One random key per run, the same after a service restarts or a reload. The next run makes a
  new one. On a computer with [installed inference tiers](../deployment.md#5-inference-tiers),
  run-all uses their key instead, so its services can use those tiers as well as its own servers.
  When it cannot use that key file, it warns and makes a random key.
- llama-server gets the key in `LLAMA_API_KEY`, and the `uv` services (the agents, the Python
  services, and the pipeline runs of `polder index`) get it in `POLDER_LLAMA_API_KEY`. It is
  passed in the environment only, never on the command line, and it is never logged. The `pnpm`
  services (the gateway and the web dev server), Ollama, Caddy, and `command` services do not
  get it: none of them calls a llama-server. run-all drops a `POLDER_LLAMA_API_KEY` it
  inherited, and does not take it, or the control channel's variables, from `.env`.
- The run file holds the key as `llama_api_key`, next to the control token and protected the
  same way (see [Control channel](#control-channel)). A program you start outside run-all, such
  as `uv run polder-<agent>-pipeline` in a second terminal, `tools/run-pipelines.py`,
  `tools/bench-inference.py`, or a classifier eval, looks for the key in `POLDER_LLAMA_API_KEY`,
  then in the key file of the installed tiers (`/etc/polder/llama-api-key`,
  `runtime\llama-api-key` on Windows, or the file `POLDER_LLAMA_API_KEY_FILE` names), then in the
  run file. It looks for the run file where run-all writes it, so set
  the same `POLDER_DATA_DIR`, or none, in that terminal.
  A run file that is not yours alone, or that cannot be read, gives no key, and the server then
  answers 401. With `--no-control` there is no run file, so only run-all's own services have
  the key.
- The SDK's inference and embedding clients send `Authorization: Bearer <key>` to a loopback
  URL only. A remote server you opted in to never gets the key, from the environment or from the
  run file.
- The key goes to every loopback URL a client is configured for, also to another local server
  (for example one you set as `classifier.openai_base_url`); a non-loopback URL never gets it.
- Without the key llama-server answers only `/health` and `/v1/health`; every other route,
  `/v1/models` and `/props` included, answers 401.
- run-all also passes `--no-slots` (no `/slots` endpoint, which shows the prompts in progress),
  `--no-ui`, and `--no-cors-credentials` (llama-server then no longer reflects a page's
  `Origin`), before `extra_args`, so the opposite flag in `extra_args` turns each back on.
- A key of your own: `--api-key-file <path>` in `extra_args` adds the keys in that file, and
  llama-server accepts them as well as run-all's key. `--api-key <key>` does the same, but puts
  the key on the command line, where every process list shows it (run-all hides the value in its
  own log line), so prefer the file.
- A llama-server you start by hand without a key works as before: with `POLDER_LLAMA_API_KEY`
  unset, no installed inference tiers, and no running Polder, the clients send no key.

### The document-tools token

Without a credential, any program on the machine could upload files to the document-tools service
and read the results. run-all therefore gives it a token. The token keeps out other accounts on
the machine and web pages in a browser, which cannot send an `Authorization` header to the
service. It is not a boundary against programs that run as the same user as Polder: those can
still get the token, from run-all or from the environment a process was started with.

- One random token per run, the same after a service restarts or a reload. The next run makes a
  new one.
- Only the services with `document_tools_token: true` get it, in `POLDER_DOCUMENT_TOOLS_TOKEN`:
  in the shipped inventory `document-tools` and the gateway (`api`). It is passed in the
  environment only, never on the command line, is never logged, and is not in the run file or in
  `--list`. A service's `env:` cannot replace it. run-all drops a `POLDER_DOCUMENT_TOOLS_TOKEN` it
  inherited and does not take it from `.env`.
- The service answers only `GET /healthz` without `Authorization: Bearer <token>`; every other
  route, `/docs` and `/openapi.json` included, answers 401. Without a valid token of its own it
  still starts, logs one warning, and refuses everything but `/healthz`.
- The gateway reads the token once at startup and removes it from its environment, as the service
  does. It sends the token only to a loopback `documentTools` address and never follows a redirect.
- Both sides must come from the same run. A gateway you start by hand, or document-tools and the
  gateway split over two run-all instances with `--only`, have different tokens (or none), and
  the document tools in the web app then answer 502. To run the service by hand, set the same
  `POLDER_DOCUMENT_TOOLS_TOKEN` in the shell of the service and of the gateway.

### The projects token

The filesystem agent's `/projects` routes need a token of their own, handled the same way as the
document-tools token: one random token per run, kept across restarts and reloads, passed only in
the environment as `POLDER_FILESYSTEM_PROJECTS_TOKEN` to the services with `projects_token: true`
(in the shipped inventory `filesystem-agent` and the gateway, `api`), never logged, and not in the
run file or in `--list`. run-all drops an inherited value and does not take it from `.env`.
Without a valid token the agent still starts, logs one warning, and answers every `/projects`
route 503. The gateway sends the token only to a loopback endpoint of the agent that declares projects
(`agents.<id>.endpoint`; `agents.<id>.enabled: false` turns an agent off). Without
a token the web app hides projects and the gateway answers 503 where it would call the agent.
A token the agent refuses (the two did not start from the same run) also hides them in the web
app; the gateway logs one warning and answers other calls 502. To run the agent and the
gateway by hand, set the same `POLDER_FILESYSTEM_PROJECTS_TOKEN` in both shells. What projects
are for: see [Projects](../projects.md).

## Configuration file

Each entry under `services:` has a `type`, which selects one handler in `SERVICE_TYPES` in
`run-all.py`:

| Type | Command | Keys |
|---|---|---|
| `uv` | `uv run --no-sync <command> <args>` | `command`, `args` |
| `pnpm` | `pnpm --filter <filter> run <script>` | `filter` (empty = root script), `script` |
| `llama-server` | `llama-server --model … --host 127.0.0.1 --port … --no-slots --no-ui --no-cors-credentials` | `model`, `port`, `ctx_size`, `from_profile`, `extra_args` |
| `ollama` | `ollama <args>` | `args` (default `serve`) |
| `caddy` | `caddy run --config <caddyfile>` | `caddyfile` |
| `command` | an explicit argv | `argv` |

`--no-sync` means run-all never installs or downloads packages. The `llama-server` binary is,
in this order: the active profile's `llama.dir`; the build for the profile's `llama.backend` in
`runtime/llama.cpp/<version>-<os>-<arch>-<backend>/` (a bundle ships its CPU and Vulkan builds
side by side); the install `tools/setup-llama.py` recorded in `runtime/llama.cpp/active.json`
(the directory is `install_dir` in `tools/llama.yaml`); `runtime/llama.cpp/current/llama-server`;
`llama-server` on `PATH`. When the profile asks for a backend that is not installed, run-all
warns before it uses one of the last three. A build folder counts only with the
`.polder-llama.json` marker `setup-llama.py` writes after the checksum check, naming that
folder's version and backend; a build installed with `--allow-unpinned` runs with a warning.
The record in `active.json` is checked like `setup-llama.py` checks it: its `dir` is one folder
name, its `server` stays inside that folder and is named `llama-server` (on Windows
`llama-server.exe`), and the binary exists. A damaged or foreign build folder or an
`active.json` that fails those checks is an error, never a silent fallback.
`tools/diagnostics.py` reports the same binary. `ctx_size: N` adds `--ctx-size N`
unless `extra_args` already pass `-c` or `--ctx-size`. `from_profile: <block>` takes `model` (the
name of a GGUF in `tools/models.yaml`) and `ctx_size` from that block of the active profile when
the profile sets them; the service's own `model` and `ctx_size` are the fallback. The shipped
`inference` service uses `from_profile: inference`, with Qwen3.5-4B Q4_K_M and 8192 tokens as the
fallback; `--list` names the values that came from the profile. Every type also accepts:

- `enabled`: `false` keeps the entry without starting it.
- `port`: the port the service listens on. `llama-server` passes it on; for the other types the
  service's own config decides (`server.port` in an agent's `config.yaml`, or `polder.yaml`) and
  run-all only uses it for `--list` and the busy-port warning.
- `cwd`: working directory relative to the repository root (default: the root).
- `env`: extra environment for the child, non-secrets only.
- `dev`, `prod`: keys that replace the service's own keys under `--dev` or `--prod` (shallow
  merge, `enabled` included).
- `web_build: true`: the service serves the built web app, so run-all builds it first when it is
  missing or out of date (default mode only; `--prod` builds everything anyway).
- `restart: "on-failure"`, `restart_max` (default 5), `restart_window_s` (default 3600): restart
  after a non-zero exit, after 5 s doubling to at most 300 s, until the budget for the sliding
  window is spent. A clean exit (rc 0) and a shutdown never restart. Quote `"no"`.
- `optional: true`, or a short reason text: a missing prerequisite, such as an `ollama` binary
  that is not installed, skips the service with a notice instead of reporting an error; a reason
  text is shown in that notice and in `polder doctor`. The shipped `ollama` entry has one,
  because the default classifier runs on the inference server. Without `optional`, a missing
  binary is an error for that service, as before. `polder doctor` reports an
  optional service that is not installed as OK: for Ollama, "not installed; only needed for
  `classifier.backend: ollama` or vision OCR".
- `skip_if_listening: "host:port"`: skip the service, and do not supervise it, when that address
  already accepts connections (for example an Ollama started by its tray app). Polder does not
  start, stop, or configure that program, so its cloud setting stays yours; see
  [Ollama and the network](#ollama-and-the-network).
- `needed_when`: a list of rules that decide whether run-all starts the service at all. The
  shipped `ollama` entry has four; see [When run-all starts Ollama](#when-run-all-starts-ollama).
  `needed_for` is the short text the skip notice shows in parentheses.
- `gateway: true`: the API gateway. `http://127.0.0.1:<port>/` (https when `api.tls` is set in
  `polder.yaml`) is the address `polder start` waits for and opens.
- `document_tools_token: true`: the service gets this run's document-tools token in
  `POLDER_DOCUMENT_TOOLS_TOKEN`; see [The document-tools token](#the-document-tools-token). The
  shipped `document-tools` and `api` entries have it. A value other than `true` or `false` is a
  configuration problem, and the service does not start.
- `projects_token: true`: the service gets this run's projects token in
  `POLDER_FILESYSTEM_PROJECTS_TOKEN`; see [The projects token](#the-projects-token). The shipped
  `filesystem-agent` and `api` entries have it. A value other than `true` or `false` is a
  configuration problem, and the service does not start.
- `start_waits: true`: `polder start` also waits until this service's port answers before it
  says Polder is ready, so a question asked right then reaches it. The shipped `fusion` and
  `rerank` entries have it: an answer needs them. When the service fails before it ever answered
  (`restarting` or `stays down`), `polder start` stops waiting, names it with its last error, and
  exits 1; Polder keeps running for `polder status` and `polder logs`. At the `--timeout`,
  `polder start` names the services that do not answer yet. Absent or `false`: not waited for.
  The service needs a `port`; a value other than `true` or `false`, or the key on a service
  without a port, stops run-all before anything starts. With `restart: "no"` a service that
  fails shows as `stopped`, and `polder start` waits for it until `--timeout`. Setup mode waits
  for the gateway only.
- `index: {run_path, api_key_env, pipeline, retry_query, retry_arg}`: `polder index` starts this agent's pipeline while
  the agent runs. When the variable named by `api_key_env` is set (shell or `.env`), run-all calls
  the agent's `run_path` (`POST /v1/admin/run`) with it as `X-API-Key`; otherwise, or when the agent
  refuses, it runs `uv run --no-sync <pipeline>` itself as a one-off child with the service's
  `env`, with its output in the log as `[<service>-index]`. The shipped `filesystem-agent` has
  this block. `retry_query` (one `key=value`, added to `run_path`) and `retry_arg` (one option,
  added to the `pipeline` command) are how `polder index --retry-failed` and the web app's
  **Retry failed files** (#402) ask for the same run to also parse the files that failed before;
  the shipped block has `retry_failed=true` and `--retry-failed`. A block without them does not
  start for such a request, because a plain run is not what was asked for. The control channel's
  `POST /index` takes an optional JSON body `{"retry_failed": true}` and answers
  `"retry_failed": true` when it honored it; a run that started through the agent also reports
  `files_to_retry` per agent.

The order of the services in the file matters for a stop through the control channel:
dependencies come first, and a stop goes the other way, so the gateway stops taking requests
before what it calls goes away. Keep a new service below what it depends on.

The top-level `shutdown:` block sets how long a stop may take: `grace_s` (20) in total, and
`step_s` (5), how long a stop through the control channel gives each service before it asks the
next one. `--shutdown-grace` wins over `grace_s`.

The top-level `setup_jobs:` block configures the setup jobs. For now it holds `find_packs`, the
places and the name the `find-packs` job looks for (see
[Setup jobs configuration](#setup-jobs-configuration)).

An invalid value stops run-all before anything starts. Adding a type means adding one
`ServiceType` (resolve, describe, prerequisites) to `SERVICE_TYPES`.

### Agents and their manifests

Each agent has a manifest, `agents/<id>/agent.yaml` (see
[ADR 0025](../adr/0025-agent-contract-v1-and-registry.md)). run-all reads the manifests too:

- `agent: <id>` ties a service to its agent. The manifest fills in `type` (`uv`), `command` (the
  console script whose target is the manifest's `entrypoints.server`; see below), `port`,
  `requires_config` (`agents/<id>/config.yaml`), and `config_env` (only `POLDER_<ID>_CONFIG`)
  where the entry does not set them. The shipped `filesystem-agent`, `confluence-agent`, and
  `jira-agent` entries have `agent:` and still set those keys themselves, because other tools read
  them from the file; a test keeps them equal to the manifests.
- When the gateway would skip the agent's folder or manifest, run-all does not start the service
  and logs the reason. For an agent that is not built in these are all of the gateway's rules: a
  supported `contract` major, `capabilities` with `search`, a valid `port`, a boolean
  `default_enabled`, an `auth.token_env` in the agent's own namespace, and a `display_name` that
  is not a built-in source's and that no agent before it in registry order has (ignoring case).
  A folder whose reparse point cannot be read is skipped too. The log line reads, for example `jira-agent skipped: agents/jira: id must equal the directory
  name "jira"`. `polder status` and `polder doctor` show the same reason. On Windows that includes
  an installation in a folder that OneDrive or another cloud-sync program manages: such a folder
  is a reparse point, like a link, and the gateway reads agents only from plain folders. The
  message says to move the Polder folder out of the synced folder.
- An agent that is not one of the built-in three and has no entry of its own gets one from its
  manifest, named `<id>-agent`, with `restart: on-failure` and `HF_HUB_OFFLINE=1`. It starts only
  when `polder.yaml` sets `agents.<id>.enabled: true` (or `POLDER_AGENTS_<ID>_ENABLED=true`, with
  the hyphens of the id as underscores), the rule the gateway applies: the manifest's
  `default_enabled` does not count for it. Until then `--list` shows it as not enabled and run-all
  logs one line that says how to enable it. When `polder.yaml` cannot be read, every such agent
  stays off, whatever `POLDER_AGENTS_<ID>_ENABLED` says, and a value of only spaces counts as
  off. Like a built-in agent, it starts only once it has a configuration of its own. It is placed
  before the gateway in the stop order. It does not start when its port is the port of another
  service, or when the installation's `agents/` folder lies inside the data directory.
- Its command is looked up only in the Python that will run it: the workspace venv (`.venv`) in a
  checkout, the bundled Python in a bundle. Exactly one installed console script may run the
  manifest's `entrypoints.server`, no other package may provide a script of the same name, and
  the name must be a plain file name. In a checkout run-all starts that script by its absolute
  path (`.venv/bin/<name>`, `.venv\Scripts\<name>.exe` on Windows), not with `uv run`; in a
  bundle the runner checks that the script still runs that target
  (`python -m polder_sdk.bundle run --target <module:function> <name>`). The built-in agents
  start as before.
- Such an agent gets a reduced environment: the operating system's basics (`PATH`, `SYSTEMROOT`,
  `HOME` or `USERPROFILE`, `TEMP`, `TMP`, `TMPDIR`, the locale variables, and a few more Windows
  needs), `POLDER_DATA_DIR`, `POLDER_PROFILE`, `POLDER_ROOT`, `HF_HUB_OFFLINE`, `NO_PROXY`, the
  variables of its own namespace `POLDER_<ID>_*` (its configuration and the token its manifest
  names), and the service's `env:`. A variable of a built-in agent's namespace or of the platform
  (its tokens and settings) is never passed, even when the agent's id would put it in its
  namespace. It gets no llama-server API key: ADR 0025 does not let third-party agents use
  inference. It may not set `document_tools_token` or `projects_token`.
- run-all sets `POLDER_ROOT` to its own installation when it is unset, so the gateway discovers
  the agents whose manifests run-all applied, and refuses to start when `POLDER_ROOT` names
  another installation.

### Command-line options

| Option | Effect |
|---|---|
| `--list` | print the inventory and exit |
| `--only a,b` / `--skip a,b` | start a subset; a service named in `--only` with `needed_when` starts even when no configured component uses it |
| `--profile <id>` | machine profile (see below); `auto` for the one `tools/setup.py` recorded |
| `--config <file>` | a different inventory |
| `--dev` | development mode: the `ng serve` dev server on :4200 (see below) |
| `--prod` | production mode (see below) |
| `--skip-build` | use the existing build: no web build, or no `pnpm build` with `--prod` |
| `--log-dir <dir>` | daily log file (see below) |
| `--env-file <file>`, `--no-env-file` | which `.env` to load, or none |
| `--shutdown-grace <s>` | how long services get after Ctrl+C or a stop (default: `shutdown.grace_s`, 20) |
| `--allow-network-bootstrap` | `HF_HUB_OFFLINE=0` for this run only |
| `--bootstrap` | run `tools/setup.py` first |
| `--preflight` | check what would start (configuration, prerequisites, ports and who holds them), print it as one line of JSON, start nothing |
| `--detached` | run without a console, as `polder start` does (see [Control channel](#control-channel)) |
| `--no-control` | open no control channel and write no `run.json` |
| `--parent-pid <pid>` | stop, as `polder stop` does, when that process exits (for a launcher that owns run-all) |
| `--launch-id <hex>` | set by `polder start`: run-all writes it to `run.json`, so the launcher recognizes the run it started; 32 to 128 lowercase hex digits, anything else exits with code 2 |

## Profiles

A machine profile (`profiles/<id>.yaml`) comes from `--profile <id>` or `POLDER_PROFILE`. run-all
exports `POLDER_PROFILE` to every child, so each component applies its overlay, and uses
`tools/run-all.<id>.yaml` as the inventory when that file exists (an ingest machine runs a
different set of services than a serving machine). A profile's `llama.dir` points the
`llama-server` type at a build outside the repository; its `llama.backend` is what
`tools/setup-llama.py` installs. A profile's `inference` block sets the inference server's model
and context size (see `from_profile` above). When `--profile` differs from
`POLDER_PROFILE`, run-all warns and the flag wins for that run.

`--profile auto` (or `POLDER_PROFILE=auto`) starts the profile that `tools/setup.py` recorded in
`state.json` (`<data>/state.json` with `POLDER_DATA_DIR`, else `data/state.json` in the
checkout). run-all detects the hardware and compares it with the fingerprint recorded there: after
a change it warns and keeps the recorded profile; it never switches on its own. Without a record it
stops and asks for `python3 tools/setup.py --profile auto` or an explicit `--profile <id>`. run-all
reads `state.json` before it loads `.env`, so a `POLDER_DATA_DIR` set only in `.env` is not used to
find it. See [System profiles](https://github.com/polder-ai/polder/blob/main/profiles/README.md#automatic-selection).

## Environment and `.env`

run-all loads `<repo>/.env` (gitignored) before it starts anything. Variables already set in the
shell win, and values are never logged. Keep secrets there or in the shell, never in
`run-all.yaml`.

| Variable | Purpose |
|---|---|
| `POLDER_PROFILE`, `POLDER_PROFILES_DIR` | machine profile and where profiles live |
| `POLDER_CONFIG`, `POLDER_ROOT` | platform config file and project root |
| `POLDER_DATA_DIR` | the per-user data directory; see [Data directory](#data-directory) |
| `HF_HOME` | the Hugging Face cache; run-all sets it in data-directory mode unless it is already set |
| `POLDER_MODE` | `prod` for the API gateway; set by the `api` entry under `--prod` |
| `POLDER_UV_BIN`, `POLDER_OLLAMA_BIN`, `POLDER_CADDY_BIN` | binaries outside `PATH` |
| `HTTPS_PROXY`, `HTTP_PROXY`, `ALL_PROXY`, `NO_PROXY` | proxy for a remote model server, either case (`HTTPS_PROXY` for `https://`, `HTTP_PROXY` for `http://`, `ALL_PROXY` for both); `NO_PROXY` from the shell or `.env` is merged with the loopback addresses run-all adds for every service. See [macOS](#macos) |
| `POLDER_FILESYSTEM_API_KEY`, `POLDER_KEYCLOAK_CLIENT_SECRET` | examples of secrets for `.env` |

### Data directory

Without `POLDER_DATA_DIR` run-all works on the checkout, as it always has. With the variable set
(the launcher sets it; the value must be an absolute path), run-all:

- passes it on to every service, so each one keeps its state in that folder;
- starts the `llama-server` services on the models in `<data>/models` instead of `models/`;
- sets `HF_HOME` to `<data>/models/huggingface` for every service, unless `HF_HOME` is already
  set;
- also counts an agent as configured when its `config.yaml` is in
  `<data>/config/agents/<id>/`, where `tools/setup.py` writes it;
- writes its daily log to `<data>/logs/run-all/` when neither `--log-dir` nor `logging.dir`
  names a folder.

`paths.modelsDir` in `polder.yaml` moves the models (and the `HF_HOME` default) in either mode.
run-all prints the data directory and the models folder when it starts. For the full layout, see
[What lives where](../what-lives-where.md).

## Logs

Without a log directory run-all writes to the console only. With `--log-dir <dir>` (or
`logging.dir` in `run-all.yaml`, `${VAR}` expanded, or `<data>/logs/run-all` with
`POLDER_DATA_DIR` set) everything, including service output, also goes to
`<dir>/run-all-YYYY-MM-DD.log`:

- every line starts with an ISO 8601 timestamp with offset;
- a new file starts at local midnight; above `max_file_mb` (200) the day continues in `.1.log`;
- files older than `retention_days` (10) are removed, by the date in their name only;
- the first line names the pid, profile, mode, and inventory; the last line says why run-all
  stopped (Ctrl+C, a signal, a console event, a crash, or all services gone);
- fatal interpreter errors land in `run-all.fault.log` next to it.

## Control channel

When run-all has started its services, it opens a small HTTP endpoint on `127.0.0.1` on a free
port, creates a random token, and writes both to `run.json` next to `state.json`:
`<data>/run.json` with `POLDER_DATA_DIR`, else `data/run.json` in the checkout. The file is
created owner-only, under a random temporary name and then renamed: mode 600 on Linux and macOS;
on Windows `icacls` gives it an access list that grants only you (run-all warns when that fails).
It holds the pid, the port, the token, the API key of the llama-servers (`llama_api_key`, see
[The llama-server API key](#the-llama-server-api-key)), the profile, the gateway address, the
grace period, and the log folder. When `polder start` started the run, it also holds
`launch_id`, the id that `polder start` passed with `--launch-id`. The id identifies the run; it
is not a secret and grants nothing, and the token and the key do. It always writes `session` and `groups`
(also on Windows): `session` is true and `groups` (the name and process group id of each live
service; a list of more than 64 is ignored as a whole) is non-empty only under `--detached` on
macOS and Linux. On macOS and Linux it also holds `boot`, which names the boot and pid namespace
of the run (empty on Windows), so a reboot or another container never triggers a cleanup. run-all
rewrites the file after the first start and whenever a service exits, restarts, or the inventory
reloads, so `groups` stays current; see [Leftover processes](#leftover-processes). The file stays
at version 1, and a reader ignores keys it does not know. run-all removes the file when it exits, and only
while it still holds this run's pid and token. `polder` reads it, and so do the SDK's inference
and embedding clients for the key when `POLDER_LLAMA_API_KEY` is not set. Both refuse a file
that is not yours alone, and neither prints the token or the key.

| Route | Effect |
|---|---|
| `GET /status` | the supervisor, every service (state, pid, port, whether the port answers, `last_error`, `last_error_from_previous_start`, `up_s`, and `start_waits`), the skipped services and why, `index` (the last index run of each service; see below the table), `mode` (`setup` or `running`), `setup` (what setup has done so far, including `index_started`: true once an index run started, read from `index-state.json`), and `reload` (how the last reload went) |
| `POST /stop` | the stop protocol (see [Stopping](#stopping)); answers with the report when it is done |
| `POST /index` | starts indexing through each running service with an `index:` block; answers 202 (started), 200 (already running), or 409 with a top-level `error` and the per-service `results`; on 202 and 200 it writes `<data>/index-state.json`, never on 409; refused (409) while a `filesystem-root` job runs |
| `POST /jobs` | starts a setup job (see [Setup mode and setup jobs](#setup-mode-and-setup-jobs)); body `{"kind": ..., "args": {...}}` |
| `GET /jobs/<id>` | a setup job's state, progress, result, and error |
| `POST /jobs/<id>/cancel` | ends a running setup job; waits up to 5 seconds for it |
| `POST /reload` | setup mode only: in the background, stops every service except the gateway, reads the recorded profile again, and starts the services for it |

Each entry of `index` in `GET /status` has `service`, `at` (when it started), `via`, and `state`.
With `via: pipeline` the state is `running` or `done`, and `rc` is the exit code (null for a moment
after the end). With `via: agent` it is `started` until the agent's own status names the run, then
the agent's word for it: `running`, `finished`, `failed`, or `interrupted`. `files_failed` appears
when the run has ended: how many files it could not read. A pipeline exits with 0 when single files
fail, so only this number tells. run-all takes the state and the number from the agent's
`GET /v1/status` on its loopback port, every 5 seconds while the run lasts, and looks for the run
for at most 5 minutes. An agent without that route keeps `started`. Runs that run-all did not start (a
schedule, an upload, a pipeline in a terminal) are not in the list.

Every request needs `Authorization: Bearer <token>`; the token is compared in constant time and
never logged. The channel also refuses a client that is not on loopback, a `Host` header other
than its own loopback address (DNS rebinding), any request with an `Origin` header (so a web page
cannot reach it), a `Content-Length` that is not plain digits, a body over 16 KB, and a connection
that has not sent its whole request within 15 seconds.

A service's `last_error` is the last line it printed that is shaped like an error, without ANSI
colors, and `""` when there is none. Such a line starts with a level marker (`ERROR`, `FATAL`,
`CRITICAL`, also after a `[time]` stamp, or `[Nest] … ERROR`), carries `level=error`, or starts
an exception (`Error:`, `ValueError:`, `pydantic_core.ValidationError:`). A line that only
mentions an error does not count, and neither does a line that starts with whitespace (a stack
frame, an echoed input), except Node's `[cause]: Error:`. The line is cut to 1000 characters and
redacted before run-all stores it, as `tools/diagnostics.py` redacts a log line: paths become
`<repo>`, `<data>`, and `~`, and secrets, including this run's llama-server key, control
token, and document-tools token, become `<redacted>`. A line that may carry a question, an answer, input, or document text,
or that names a document file (`.pdf`, `.docx`, and the like), is withheld, and the stored line is at most 500 characters. A restart keeps it, with
`last_error_from_previous_start: true`, until the new process prints an error line of its own or
the service answers. A line that an earlier process of the service prints later never counts.
`up_s` is the number of seconds since the service last started (`null` before its first start).
`polder status` and `polder doctor` show the last error of a service that does not answer, and
`polder start` that of the gateway while it waits; an error an earlier process printed is marked
`(previous start)`. The gateway does not pass it to the browser.

The gateway (the service with `gateway: true`) is the one service that gets the channel's address
and token, as `POLDER_CONTROL_URL` and `POLDER_CONTROL_TOKEN` in its environment, for the setup
wizard in single-user mode. run-all drops both variables from its own environment when it starts,
so no other service and no setup job inherits them, and it never logs the token.

### Setup mode and setup jobs

On a fresh install no profile is recorded yet. `polder start` then runs run-all with
`--profile auto`, and run-all starts only the services with `setup: true` (in the shipped
inventory, the gateway) instead of stopping with "no profile recorded". `GET /status` says
`"mode": "setup"`. An inventory without a `setup: true` service keeps the old behavior: run-all
asks you to run `tools/setup.py --profile auto` first.

The setup wizard asks run-all for allow-listed jobs. run-all runs each step as a child process with
its own interpreter and a script of the installation (`tools/setup_jobs.py` builds and checks every
command line), one job at a time: a second request gets 409 while one runs, and an unknown kind or
invalid arguments get 400.

| Kind | `args` | What it does |
|---|---|---|
| `hardware` | none | detects the hardware and recommends a profile; the result is what `python -m polder_sdk.profile select --json` prints, plus the hardware report under `hardware` |
| `download-models` | `profile`, `accept_licenses` (a list of license ids) | `tools/download-models.py download --profile <id>`, which verifies every file against its pin; then creates the configs; then records the profile |
| `import-pack` | `profile`, `path` (an absolute path to a `.zip` on this computer, not on a network share) | checks the pack, `tools/model-pack.py import`, then `download-models.py verify --profile <id>`; then the configs and the record |
| `find-packs` | none | lists the model packs on this computer (`{"packs": [...]}`, each with `path`, `size`, `modified`, `profile`); read-only, opens no pack; see [Setup jobs configuration](#setup-jobs-configuration) |
| `filesystem-root` | `path` (an existing folder; a network share works, with a warning in the result) | points the filesystem agent at the folder; in running mode it then restarts the agent (step `restart`) |
| `find-libreoffice` | none | lists the installed LibreOffice programs in the standard places of the operating system, each checked with `soffice --version` (`{"installations": [{"path", "version", "error"}], "current": ...}`), and the stored choice; read-only |
| `libreoffice` | `enabled` (true or false), and with `true` the `path` (absolute, a file named `soffice`, `soffice.exe`, or `soffice.bin`, not on a network share) | checks the program, runs `soffice --version` once, and stores the choice next to the filesystem agent's `config.yaml` (`libreoffice.json`); it then restarts the agent. See [ADR 0021](../adr/0021-installed-libreoffice-opt-in.md) |
| `ocr` | `enabled` (true or false) | stores whether the filesystem agent reads scans, next to its `config.yaml` (`ocr.json`), and then restarts the agent. See [Settings](settings.md#scanned-documents-ocr) |

`download-models` and `import-pack` change the installation, so run-all accepts them only in
setup mode (409 otherwise; to change the profile or the models later, run `tools/setup.py`).
`hardware`, `filesystem-root`, `find-packs`, `find-libreoffice`, `libreoffice`, and `ocr` work in both modes. The profile must be a file in
`profiles/` whose `role` is `serving`; an ingest profile gets 400 ("this profile only indexes; set it up with
tools/setup.py").

Paths are checked twice. When the request arrives, only its text is read, so a path on a host that
does not answer cannot hold up the channel: a network path whose server part holds `@` (WebDAV,
such as `\\host@SSL@443\share`) and device paths (`\\.\...`, and `\\?\...` other than
`\\?\UNC\...` and `\\?\` followed by a drive letter) are refused, and so is a pack on a share. The
job's first step then follows links and junctions to where the path really leads, applies the same
rules there (a pack that leads to a share is refused, a folder that does gets a warning), and checks
that the pack or folder exists.

The profile is recorded and the configs are created
only after every file is verified: a failed or cancelled download records nothing and leaves its
`.part` files, so the next attempt resumes. `filesystem-root` changes the agent's config only
while it is untouched: the example setup copies, byte for byte, or what an earlier
`filesystem-root` job wrote. The example that 0.1.0-beta.1 and beta.2 shipped counts as untouched
too, also with a folder that job set (#308). Line ends do not count. The job then writes the
current example with the chosen folder. A config you edited is left alone, and the job says where
to set the folder yourself. The download job is the only one that uses the network, and only when the wizard
asks for it ([ADR 0008](../adr/0008-network-policy-and-model-provisioning.md)).

In running mode a `filesystem-root` job that wrote the config ends with one more step, `restart`
(#224). run-all's main loop restarts every running service whose `requires_config` names
`agents/filesystem/config.yaml` (the filesystem agent). It stops an index run of that service that
still goes on, then the service, with the grace period of a stop
([stop protocol](#control-channel)); waits up to the grace period for the service's port to come
free; and starts the service again with the same command, keys, and tokens. Meanwhile the loop
supervises nothing else, for up to about twice the grace period. A service in crash backoff is
left alone: its next start reads the new config anyway. The job's `result` names the restarted
services in `restarted`; in setup mode it is empty, because no agent runs yet.

`POST /index` answers 409 while the job or its restart runs, so no index run reaches the agent with
the previous folder, nor continues an index run of it. When the restart does not finish in time,
the port is still taken, or the service cannot start, the job fails with "The folder is saved, but
the documents agent did not restart: restart Polder." A service whose port is still taken is not
started, not even by the crash backoff, because whatever holds the port may still write the
agent's data: it stays down until Polder is restarted. The crash backoff starts a service that
could not start later. From then on `POST /index` answers 409
("the documents agent may still read the previous folder: restart Polder") until a later restart of
that service succeeds or Polder is restarted. In a console run on Windows the services cannot be
asked one by one, so the agent is stopped with `TerminateProcess`, without its clean shutdown.

A job answers `{"id", "kind", "state", "progress", "result", "error", "started_at",
"ended_at"}`, with `state` one of `running`, `succeeded`, `failed`, or `cancelled`. `progress`
holds the step (`step`, `step_index`, `steps`) and the fields of the last
`--progress json` event of `download-models.py` or `model-pack.py` (`model`, `file`, `phase`,
`bytes`, `total`, `rate`, `eta`). A failed job whose cause has a code also carries `error_code`
and `error_params` (#261): the code names the reason, such as `folder_missing` or
`libreoffice_unconfined`, and the values are the ones it names (the path that was typed, a number
of seconds), so the setup wizard can say it in the page language. `error` stays the English text,
which the wizard shows for a code it does not know. A step reports such a cause as `{"error",
"code", "params"}`; the codes are listed in `apps/web/src/app/pages/setup/setup-texts.ts`, and
`tools/tests/test_setup_text_codes.py` keeps them, the sources, and the translations in step. A
folder job's warnings come with codes the same way, in `warning_details`. The codes cover the
tools a job runs too: a `failed` progress event of `download-models.py` or `model-pack.py` carries
`code` and `params`, and so do the `{"error"}` lines of the computer test and the Start menu
shortcut. A request run-all refuses with 400 names its reason the same way (`code` and `params`
next to `error`), which the gateway passes on as `reasonCode` and `reasonParams`.
`POST /jobs/<id>/cancel` ends the job's step and waits up to 5
seconds: 200 with the final job, 202 when it is still ending, 409 when the job had already
finished. A stop cancels a running job and waits up to 15 seconds.

The `setup` block of `GET /status` is derived from the files every time, never stored: `state`
(`models-missing`, `configs-missing`, or `ready`), the recorded `profile`, `models` (`verified` or
`missing`; a profile is recorded only once its files are verified, and this checks they are still
there), `configs` (the platform config in the data directory and the filesystem agent's config
exist), and `filesystem_root` (`state`: `missing`, `sample`, `set`, or `edited`, and the `path`
of the first root). For `sample` the `path` is the folder that root stands for: the
`POLDER_FILESYSTEM_ROOT` value, else the sample corpus (a relative value is taken against the
installation's `agents/filesystem` folder), or `null` when it cannot be expanded. No other
environment variable is expanded. `from_env: true` is present when `POLDER_FILESYSTEM_ROOT` is
set and so picks that folder. For the other states the `path` is the text in the config file.

`POST /reload` finishes the setup. It answers 409 unless run-all is in setup mode, a profile is
recorded, and no setup job or other reload runs; otherwise it answers `202 {"status":
"reloading"}` at once. run-all then stops every other service, applies the recorded profile and its
inventory with the options it started with, starts them, and rewrites `run.json` with the new
profile (same token, port, and launch id); the gateway keeps running. `GET /status` tells how it
goes: `"reload": {"state", "profile", "error", "started_at", "ended_at"}`, with `state` one of
`idle` (no reload yet), `running`, `succeeded` (`profile` is the one applied, and `mode` is now
`running`), or `failed` (`error` says why; nothing was stopped when the profile or the inventory
could not be read). The services are stopped one by one as in a stop without a console; in a
Windows terminal (not `polder start`) they cannot be reached one by one and are ended without their
clean shutdown.

What `polder` trusts:

- **Only a run file you wrote.** `polder` uses `run.json` only when it is a regular file (not a
  link) that you own and that nobody else can read or change (mode 600; on Windows, owned by you).
  On Windows a file of the Administrators group is accepted too, when you are a member of that group
  and the file's permissions let in nobody but you: normally an earlier "Run as administrator"
  start of yours wrote it. Another administrator could write such a file too, but gains nothing
  new by it (see [What the Windows owner rule does not cover](settings.md)).
  Its `gateway_url` must be `http://` or `https://` on `127.0.0.1`, `localhost`, or `::1`, with a
  port and no path. Anything else is refused as unsafe, is never used to open a browser, and is
  never removed for you: look at it, and delete it if you did not expect it.
- **Only the supervisor that knows the token.** Before `polder` sends the token, it sends a
  random nonce without it; the channel answers every request with an HMAC of that nonce under the
  token. A program that took over the port of a supervisor that is gone cannot give that proof,
  so it never sees the token and is treated as a stale run.
- **No redirects.** Requests that carry the token, the agent's `X-API-Key` (`polder index`), and
  the gateway health check never follow a redirect, and never use a proxy.
- **Plain text only.** `polder` removes control characters (terminal escape sequences) from
  everything it prints that comes from the supervisor, a log, or a run file, and reads at most
  1 MB of an answer.
- **The installation it belongs to.** `polder` drives the installation it is installed in (the
  checkout of `uv run polder`); only `POLDER_ROOT`, or an install outside any checkout, makes it
  use another folder or the working directory. `polder start` prints which one it uses. It reads
  `.env` itself and runs no code of that installation except `tools/run-all.py`.

Under `--detached`, run-all writes to its console (`run-all.console.log`, owner-only) only until
its daily log is open, and at most 1 MB: service output goes only to the daily log.

A `run.json` whose run-all no longer runs, or whose port no longer answers, is stale (after a
crash or a hard kill). `polder start` and `polder stop` remove it, `polder status` and
`polder doctor` name it, and a new run-all replaces it. The exception is a stale file that still
anchors living leftovers (see [Leftover processes](#leftover-processes)): a new run-all does not
replace it, and `polder stop` or `polder start` removes it after it stopped them. When a second
run-all starts while the first still answers (for example `--only` for one agent in another terminal), the second one opens
no channel and says so; `polder` keeps talking to the first.

### Setup jobs configuration

The `setup_jobs:` block of `tools/run-all.yaml` holds the settings of the setup jobs. Only the
shared `run-all.yaml` counts, not a per-profile inventory. It has one entry today, `find_packs`,
for the `find-packs` job that the setup wizard uses to list model packs
([Setup wizard](setup-wizard.md#model-packs-found-on-this-computer)):

| Key | Meaning |
|---|---|
| `pattern` | A file name with one `*` that ends in `.zip`. The `*` stands for the profile id: `polder-models-cpu-16gb.zip` names `cpu-16gb`. A name whose `*` part is no profile id is listed without a profile. The text after the `*` matches in any case. Shipped: `polder-models-*.zip`. |
| `places` | The folders to look in, one level deep (no subfolders). A place is a path or a mapping with `path` and `os`. `{root}` is the install folder, `{root_parent}` the folder that holds it, and `{home}` the home folder of the account run-all runs as. `os` names `sys.platform` values (`darwin`, `linux`, `win32`) where the place counts. A folder that does not exist is skipped. |
| `max_results` | The most packs listed, newest first (1 to 100). Shipped: 20. |
| `max_scanned_per_folder` | The most entries read per folder, so a huge folder cannot hold up the job. A pack past that limit is not found. Shipped: 5000. |
| `timeout_s` | The longest a search may run (1 to 300 seconds). A search that runs longer is stopped and ends as failed. Shipped: 20. |

The shipped places are `{root}`, `{root_parent}`, `{home}/Downloads`, and `{home}/Desktop`. A
shared folder such as `/Users/Shared` is not searched, because any account can write there.

The job lists regular files only: links and folders are left out. On macOS and Linux it lists
only files owned by the account run-all runs as. A modification time in the future sorts as
"now". A path longer than the usual path limit is left out. Only Windows network shares (UNC
paths) are recognized and left out, by the rules the pack import applies; a network volume
mounted on macOS or Linux (for example under `/Volumes` or `/mnt`) counts as local. The job never
opens a pack. Each entry has the full `path`,
the `size` in bytes, `modified` (ISO 8601, local time with its offset), and the `profile` from the
file name (`null` if none). A pack that two places lead to is listed once. An unknown key, an
unknown placeholder, or a value out of range makes the job fail with a message that names the
key.

`{home}` is the home folder of the account run-all runs as. When run-all runs as another account
than the browser user's (a Windows scheduled task as SYSTEM, or a launchd or systemd service
account), `Downloads` and `Desktop` are that account's folders. On Windows, a `Downloads` folder
moved through the Windows known folders is not followed; only `%USERPROFILE%\Downloads` counts.
Then copy the pack into the Polder folder, or type its path in the wizard.

## Stopping

**In a terminal**, press Ctrl+C once. The interrupt reaches the services too; run-all waits up to
`--shutdown-grace` seconds for their own clean shutdown (SQLite checkpoints its WAL, uvicorn
drains requests) and then stops what is left. A second Ctrl+C is a hard stop. Closing the
console window kills the services without cleanup.

**Without a terminal**, `polder stop` sends `POST /stop`. run-all then follows the stop protocol
of [ADR 0015](../adr/0015-process-model-and-stop-protocol.md):

1. It asks each service to shut down cleanly, the last of the inventory first (the gateway first,
   the model servers last), and gives each up to `shutdown.step_s` seconds before it asks the
   next one.
2. It waits for all of them up to the grace period.
3. It stops what still runs: on Linux and macOS with `SIGKILL` to the service's process group, on
   Windows by terminating the process, after which the job object ends whatever it started.
4. It logs and returns a report of which services stopped cleanly and which it had to kill, removes
   `run.json`, and exits.

How a service is asked, per OS and mode:

| | Started by `polder start` (`--detached`) | Started in a terminal |
|---|---|---|
| Linux, macOS | `SIGTERM` to the service's own process group (uv and its Python, pnpm and its node) | `SIGTERM` to the service, which uv and pnpm pass on |
| Windows | `CTRL_BREAK` to the service's own process group, in run-all's hidden console | Ctrl+C to the whole console, exactly like pressing it, then the Ctrl+C path above |

A process that a service moves into a process group of its own is not reached by the signal to the
service's group, so it has to end itself. The file-share agent's project and incognito ingest
jobs do: each checks about ten times a second whether the agent that started it is still its
parent, and once it is not, it ends its parse processes and their LibreOffice conversions, then
itself. `polder stop` can therefore return while such a job still runs for up to about a second.
After a crash, the session lets [the cleanup](#leftover-processes) reach these processes too.

uvicorn treats `SIGTERM` and `CTRL_BREAK` like Ctrl+C. `SIGTERM` sent to run-all itself (for
example by `kill` or launchd) runs the same protocol, and so does the exit of the process named by
`--parent-pid`. On Windows without any console (a scheduled task), run-all cannot raise Ctrl+C and
terminates the services one by one instead; use `deploy\windows\stop-run-all.ps1` there.

## Development mode

In a checkout the gateway runs `nest start` by default, without a file watcher (a bundle runs
its build, `node dist/main.js`): when it cannot start, it ends, and run-all restarts it and
reports it as `restarting` and then `stays down`. `--dev` runs it with
`nest start --watch`, which rebuilds and restarts it on a source change; a gateway that fails to
start then waits for the next change instead of ending.

`--dev` applies the `dev:` blocks: the `web` service starts the `ng serve` dev server on
<http://127.0.0.1:4200>, which rebuilds and reloads the page on every change, and run-all skips
the web build. The dev server's page calls the gateway on port 3000 of the same host: the `api`
service's `dev:` block sets `POLDER_API_CORS_ORIGINS` to the dev server's origin and points
`POLDER_API_WEB_ROOT` at a folder without a build, so the gateway serves the API only and
accepts the dev server's requests, including the admin pages'. Combine it with `--only` for UI
work:
`--dev --only web,api,fusion`. `--dev` and `--prod` exclude each other.

The gateway serves the web app on its own address and port, and the browser returns to `web.port`
in `polder.yaml` after a sign-in. With sign-in enabled, set `web.port` to the gateway's port
(3000) unless you work with `--dev`.

## Production mode

`--prod` runs `pnpm build` once at the repository root and applies the `prod:` blocks: the
gateway runs its build with `POLDER_MODE=prod` and serves the web build, and the `ng serve`
dev server stays off. `--skip-build` reuses the existing build and only warns about missing
output.

The gateway serves the web app itself, with a strict Content-Security-Policy, from
`api.webRoot` (default `apps/web/dist/web/browser`; `POLDER_API_WEB_ROOT` overrides it). For
access from the network on :443 with a public hostname, the optional `proxy` service runs Caddy
in front of it: add `prod: {enabled: true}` to it and provide the Caddyfile. run-all exports
`POLDER_PUBLIC_HOST`, `POLDER_API_UPSTREAM`, `POLDER_TLS_CERT`, `POLDER_TLS_KEY`, and
`POLDER_WEB_ROOT`, derived from `api.publicUrl`, `api.port`, `api.host`, and `api.tls` in
`polder.yaml`. The proxy also requires sign-in (`identity.keycloak.enabled: true`): run-all
refuses to start it without, because the proxy puts the gateway on the network, where the
anonymous single-user identity would let every visitor act as any user. The gateway refuses
`identity.allowAnonymousIdentity: true` with `api.publicUrl` set or `POLDER_MODE=prod` for the
same reason. The web build ships a Brotli and a gzip copy of each text file, and the gateway
sends the one the browser accepts; it compresses nothing while it runs. The Caddyfile below has no
`encode` directive, so Caddy sends the gateway's response on as it is, and the browser gets the
precompressed copy. A minimal Caddyfile that forwards everything to the gateway:

```
{$POLDER_PUBLIC_HOST} {
	tls {$POLDER_TLS_CERT} {$POLDER_TLS_KEY}
	reverse_proxy {$POLDER_API_UPSTREAM} {
		transport http {
			tls_server_name {$POLDER_PUBLIC_HOST}
		}
	}
}
```

## Platform notes

### Linux

Run run-all as a systemd service. `KillSignal=SIGINT` makes a stop behave like Ctrl+C:

```ini
[Unit]
Description=Polder (run-all)
After=network-online.target
Wants=network-online.target

[Service]
User=polder
WorkingDirectory=/opt/polder
ExecStart=/opt/polder/.venv/bin/python tools/run-all.py --prod --log-dir /var/log/polder
KillSignal=SIGINT
TimeoutStopSec=60
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

### macOS

Run it from a terminal, or as a launchd agent with `ProgramArguments` set to
`.venv/bin/python tools/run-all.py --log-dir …`, `WorkingDirectory` set to the repository, and
`RunAtLoad` set to true. When Ollama already runs as an app or a Homebrew service,
`skip_if_listening` leaves it alone, when it is not installed, `optional` skips it, and when no
configured component uses it, `needed_when` skips it.

**Proxies.** On every OS the services reach a remote model server through the proxy set in the
environment or in `.env`, in either case: `HTTPS_PROXY` for an `https://` server, `HTTP_PROXY`
for an `http://` one, `ALL_PROXY` for both. run-all adds the loopback addresses to `NO_PROXY`
for every service and merges the entries from the shell and `.env` with them, so loopback
traffic is never proxied. Write a local server URL with `127.0.0.1` or `localhost`, not
`0.0.0.0` or a short form such as `127.1`: only the names on that list always go direct.
Because `NO_PROXY` is always set, no service under run-all reads the proxy from the macOS
System Settings; started without run-all, the Confluence and Jira agent servers and the index
rebuilds do not read it either, because that lookup can crash a process after `fork()`. The
rerank service never uses a proxy on macOS; it talks to loopback only. When your network needs
a proxy, set it in the environment or in `.env`.

### Windows

run-all puts itself in a kill-on-close job object before it starts a service, so no service
outlives it, even after a hard kill; it also logs console events (close, logoff, shutdown). pnpm
runs through a `cmd.exe` wrapper, which run-all stops at once on Ctrl+C (the node process below
it received the interrupt itself).

To start the platform at boot without a sign-in, run once from an administrator PowerShell:

```powershell
powershell -ExecutionPolicy Bypass -File deploy\windows\install-run-all-task.ps1 [-Profile <id>]
```

It registers `Polder-RunAll` (at startup, with a watchdog that restarts run-all when it is not
running; runs `tools\run-all.py --prod --log-dir %LOCALAPPDATA%\Polder\logs`) and the
on-demand helper `Polder-RunAll-Stop`. With `-Profile` it also sets `POLDER_PROFILE` at machine
level. Optional switches: `-SkipBuild`, `-SetActiveHours`, `-DisableFastStartup`,
`-WatchdogMinutes`, `-OnlyStopTask`.

Stop cleanly with `deploy\windows\stop-run-all.ps1`: it sends a real Ctrl+C to run-all (through
the helper task when run-all runs in session 0) and waits for it to exit. `Stop-ScheduledTask`
is a hard kill. For maintenance, `Disable-ScheduledTask -TaskName Polder-RunAll` first, or the
watchdog starts run-all again.

## Smoke test

With the stack up, `bash tools/smoke-inference.sh` (or `deploy\windows\smoke-inference.ps1`)
checks every health endpoint and asks each agent one question through the inference server.
`--quick` (`-Quick`) asks only one agent. Exit code 1 means a server is down, 3 means an agent
did not answer within the budget.

## Troubleshooting

For the messages a first run produces, see [Troubleshooting](../troubleshooting.md).

### Leftover processes

**After a supervisor crash (macOS, Linux).** When run-all dies without a stop (`kill -9`, a crash,
Force Quit), its services keep running and keep their ports. Under `polder start` run-all leads
its own session and records the process group of each service in `run.json` (`session` and
`groups`), so `polder` can find them again
([ADR 0016](../adr/0016-cleanup-after-a-supervisor-crash.md)):

- `polder stop` stops the leftovers of a run whose supervisor is gone, and removes `run.json` only
  after they are gone. If any survive, it keeps the file, says `Still running:` with their names,
  and exits with 1, so you can run it again.
- `polder start` stops verified leftovers by itself, says which, and starts as usual after a clean
  stop. If any survive, it keeps `run.json`, prints `Polder did not start.`, and exits with 1. A
  port held by anything else still stops it (exit code 3).
- `polder status` says that an earlier Polder was stopped without stopping its services, and
  names them. `status` and `start` also show the real process name of each group's leader, so you
  can see what would be stopped.
- A run-all that you start while such a stale file exists does not replace the file. Under
  `--detached` it does not start (a busy-port or control-channel message). A console run goes on
  without a control channel. Run `polder stop`, then start again.
- When the process table cannot be read, `polder stop` keeps `run.json`, says why, and exits with
  1; `polder start` warns and continues; `polder status` adds one line; a new run-all warns and
  replaces the file.

A process counts as a leftover only when it is yours, its session id is the dead supervisor's pid,
that pid is not alive (a zombie supervisor that is not reaped yet counts as alive), the run's
`boot` value matches the current boot and pid namespace, and at least one member of the session is
a recorded service group. A reboot or another container therefore never triggers a cleanup. Polder
then sends `SIGTERM` to every process group of that session, waits the grace period (1 to 120
seconds), and sends `SIGKILL` to the groups still there. The recorded groups come first, the
gateway first among them; groups of the session that the file does not name follow, by group id,
and are reported as `process group N`. A group that appears during the stop is killed too. A
zombie is not counted as a survivor. Polder checks the membership again before each signal, and
it does nothing while the supervisor runs. A run file without `session` and `groups` (an older
run, or a run in a terminal) gets no cleanup. On Windows the job object ends the services with
run-all, and this cleanup does nothing.

If a stop reports `Still running:`, see
[Troubleshooting](../troubleshooting.md#still-running) for the manual steps.

A run you started in a terminal with `tools/run-all.py` is not covered. Use the steps below for it,
for a process that is not yours, and for a run file that is gone.

**"port N is already in use"** at startup usually means a previous run did not stop cleanly.
run-all names the program when it can (`… is already in use by node (pid 4242)`). Otherwise find
it with `lsof -i :N` (Linux, macOS) or
`Get-NetTCPConnection -LocalPort N | Select-Object OwningProcess` (Windows) and stop it. Under
`polder start` (`--detached`) a taken port stops run-all before it starts anything (exit code 3).

**"another run-all (pid N) owns …/run.json"**: a second run-all started while the first still
runs. The second has no control channel; stop it with Ctrl+C, and the first with `polder stop`.

### Other messages

- **"stays down after N restarts"**: the service crashed `restart_max` times within the window.
  Its own output just above the message in the log says why.
- **"profile '…' points llama.dir at …"**: the profile names a llama.cpp directory that does
  not exist on this machine.
- **"…active.json points at …, which does not exist"**: the recorded llama.cpp install was
  moved or deleted. Re-run `python tools/setup-llama.py`.
