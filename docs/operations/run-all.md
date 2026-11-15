# Process supervisor (run-all)

`tools/run-all.py` starts every service of a native Polder installation in parallel, prefixes
each line of their output with `[<service>]`, restarts a service that crashes, can write a daily
log file, and stops everything cleanly on Ctrl+C. It runs on Linux, macOS, and Windows and
needs only the uv workspace (PyYAML and `polder-sdk`).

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
environment variable named by `config_env` in `tools/run-all.yaml`. Setup creates
`agents/filesystem/config.yaml` from the example. The `confluence` and `jira` agents need
credentials, so run-all skips them with one notice each until you copy their
`config.example.yaml` to `config.yaml` and edit it.

## What it starts

The inventory is `tools/run-all.yaml`. As shipped:

| Service | Type | Port | Runs |
|---|---|---|---|
| `ollama` | `ollama` | 11434 | `ollama serve` (skipped when something already listens) |
| `inference` | `llama-server` | 8005 | OpenAI-compatible inference server |
| `embedding-shared` | `llama-server` | 8010 | shared query-embedding server |
| `filesystem-agent` | `uv` | 7777 | `uv run polder-filesystem-server` |
| `confluence-agent` | `uv` | 8888 | `uv run polder-confluence-server` |
| `jira-agent` | `uv` | 9999 | `uv run polder-jira-server` |
| `fusion` | `uv` | 8001 | `uv run polder-fusion` |
| `rerank` | `uv` | 8004 | `uv run polder-rerank` |
| `document-tools` | `uv` | 8007 | `uv run polder-document-tools` |
| `api` | `pnpm` | 3000 | `pnpm --filter @polder-ai/api dev` (`start` with `--prod`); serves the built web app |
| `web` | `pnpm` | 4200 | `pnpm --filter @polder-ai/web dev`, the `ng serve` dev server (only with `--dev`) |
| `proxy` | `caddy` | 443 | optional reverse proxy, disabled |

Everything binds to `127.0.0.1`. Services start without ordering; each consumer retries a
dependency that comes up late. Ingestion is not a service: run `uv run polder-<agent>-pipeline`
when a source changed.

## Configuration file

Each entry under `services:` has a `type`, which selects one handler in `SERVICE_TYPES` in
`run-all.py`:

| Type | Command | Keys |
|---|---|---|
| `uv` | `uv run --no-sync <command> <args>` | `command`, `args` |
| `pnpm` | `pnpm --filter <filter> run <script>` | `filter` (empty = root script), `script` |
| `llama-server` | `llama-server --model … --host 127.0.0.1 --port …` | `model`, `port`, `ctx_size`, `from_profile`, `extra_args` |
| `ollama` | `ollama <args>` | `args` (default `serve`) |
| `caddy` | `caddy run --config <caddyfile>` | `caddyfile` |
| `command` | an explicit argv | `argv` |

`--no-sync` means run-all never installs or downloads packages. The `llama-server` binary is,
in this order: the active profile's `llama.dir`; the install `tools/setup-llama.py` recorded in
`runtime/llama.cpp/active.json` (the directory is `install_dir` in `tools/llama.yaml`);
`runtime/llama.cpp/current/llama-server`; `llama-server` on `PATH`. An `active.json` that points
at a missing binary is an error, never a silent fallback. `ctx_size: N` adds `--ctx-size N`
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
- `skip_if_listening: "host:port"`: skip the service, and do not supervise it, when that address
  already accepts connections (for example an Ollama started by its tray app).

An invalid value stops run-all before anything starts. Adding a type means adding one
`ServiceType` (resolve, describe, prerequisites) to `SERVICE_TYPES`. Discovering agents from
their manifests instead of this static list is planned for a later release.

### Command-line options

| Option | Effect |
|---|---|
| `--list` | print the inventory and exit |
| `--only a,b` / `--skip a,b` | start a subset |
| `--profile <id>` | machine profile (see below); `auto` for the one `tools/setup.py` recorded |
| `--config <file>` | a different inventory |
| `--dev` | development mode: the `ng serve` dev server on :4200 (see below) |
| `--prod` | production mode (see below) |
| `--skip-build` | use the existing build: no web build, or no `pnpm build` with `--prod` |
| `--log-dir <dir>` | daily log file (see below) |
| `--env-file <file>`, `--no-env-file` | which `.env` to load, or none |
| `--shutdown-grace <s>` | how long services get after Ctrl+C (default 20) |
| `--allow-network-bootstrap` | `HF_HUB_OFFLINE=0` for this run only |
| `--bootstrap` | run `tools/setup.py` first |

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

## Stopping

Press Ctrl+C once. The interrupt reaches the services too; run-all waits up to
`--shutdown-grace` seconds for their own clean shutdown (SQLite checkpoints its WAL, uvicorn
drains requests) and then stops what is left. A second Ctrl+C is a hard stop. Closing the
console window kills the services without cleanup. `SIGTERM` stops every service at once.

## Development mode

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
`polder.yaml`. A minimal Caddyfile that forwards everything to the gateway:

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
`skip_if_listening` leaves it alone.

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

**"port N is already in use"** at startup usually means a previous run did not stop cleanly.
Find the process with `lsof -i :N` (Linux, macOS) or
`Get-NetTCPConnection -LocalPort N | Select-Object OwningProcess` (Windows) and stop it.

### Other messages

- **"stays down after N restarts"**: the service crashed `restart_max` times within the window.
  Its own output just above the message in the log says why.
- **"profile '…' points llama.dir at …"**: the profile names a llama.cpp directory that does
  not exist on this machine.
- **"…active.json points at …, which does not exist"**: the recorded llama.cpp install was
  moved or deleted. Re-run `python tools/setup-llama.py`.
