# 0015. Process model and stop protocol

- **Status:** Proposed
- **Date:** 2026-11-13

## Context

`tools/run-all.py` starts every service as a child process and supervises it. Stopping relies on
the console ([Running the platform](../operations/run-all.md)):

- One Ctrl+C reaches the supervisor and every child, because they share the console or process
  group. Each service then runs its own clean shutdown. After a grace period (`--shutdown-grace`,
  20 seconds by default) the supervisor stops whatever still runs.
- A second Ctrl+C or closing the console window skips the clean shutdown. SQLite can then leave its
  `-wal` and `-shm` files next to the database, and `tools/checkpoint-dbs.py` exists to fold them
  back in.
- On Windows the supervisor puts itself and its children in a job object that kills every member
  when the last handle closes (`tools/win_supervision.py`). That prevents orphans when the
  supervisor dies, but it is a hard kill, not a clean stop. macOS and Linux have no such job; see
  [ADR 0016](0016-cleanup-after-a-supervisor-crash.md) for how Polder cleans up there.

A launcher or desktop shell ([ADR 0006](0006-packaging-and-desktop-shell.md)) has no console to
press Ctrl+C in. On Windows a program without a console cannot easily send a console control event
to a process group. Without a stop protocol, the only ways to stop are a hard kill, which risks
WAL leftovers, or nothing at all, which leaves orphaned processes that hold their ports and block
the next start.

## Decision

- **The supervisor stays the single parent.** The launcher, the desktop shell, and a planned
  command-line interface start one supervisor. They never start services themselves.
- **A loopback control channel.** On start, the supervisor opens a small HTTP endpoint on
  `127.0.0.1` on a free port, creates a random token, and writes both to a run file in the data
  directory ([ADR 0007](0007-per-user-data-directory.md)) that only the current user can read.
  Every request must carry the token. The channel offers status and stop.
- **Stop protocol:**
  1. A client sends stop.
  2. The supervisor asks each service to shut down cleanly, with the same effect as today's first
     Ctrl+C, through a mechanism that does not need a visible console. The mechanism per OS is
     fixed and tested in the implementation.
  3. It waits up to the grace period.
  4. It then stops what still runs: through the job object on Windows, and by signaling the
     process group on macOS and Linux.
  5. It reports which services stopped cleanly and which it had to kill, and exits.
- **The parent going away is a stop.** If the launcher or shell exits, the supervisor runs the
  same protocol. On Windows the job object remains the last line of defense.
- **Console use does not change.** In a terminal, Ctrl+C keeps working as documented.

## Consequences

- A GUI can stop Polder cleanly. Databases close normally, and no orphaned process keeps a port.
- One more listening port on loopback. It is token-protected, but it is a new surface. It is
  covered by the security review and by the test that checks the stack opens no connection beyond
  loopback.
- The supervisor needs a way to deliver a clean shutdown on Windows without a shared console. That
  is not built or verified yet, and Windows needs its own smoke test: start, stop, then check for
  leftover processes and WAL files.
- The run file must be removed on a clean exit and detected as stale after a crash, so a new start
  does not talk to a dead supervisor.
- The same channel can later serve status for a tray icon and for the command-line interface.

## Alternatives considered

- **Let the GUI kill the supervisor.** On Windows the job object then kills every service at once.
  Rejected: no clean shutdown, so SQLite WAL leftovers and possible damage during a write.
- **Run the supervisor with a hidden console.** It would keep today's Ctrl+C path, but hidden
  consoles behave differently across Windows versions and terminal hosts, and closing one kills
  the children without cleanup. Rejected as the main mechanism.
- **Stop each service through its own HTTP endpoint, called by the GUI.** Every service would need
  a shutdown endpoint and the GUI would need to know all of them. Rejected: the supervisor already
  knows every child.
- **Operating system services** (launchd, systemd, Windows services). Suitable for servers, but
  needs administrator rights and changes the install model of a desktop app. Rejected for the
  desktop; server deployments keep that option.

## Implementation notes

*Added 2026-11-14, while the status is Proposed.* `tools/run-all.py` opens the channel
(`tools/control_channel.py`) and writes `run.json` next to `state.json`; the `polder` command
(`packages/launcher`) starts run-all with `--detached` and uses the channel for status, stop, and
index. See [Running the platform](../operations/run-all.md#control-channel). The clean stop of
step 2 is chosen per OS and per way of starting:

| | Started by `polder start` (`--detached`) | Started in a terminal |
|---|---|---|
| Linux, macOS | `SIGTERM` to the service's own process group | `SIGTERM` to the service, which uv and pnpm pass on |
| Windows | `CTRL_BREAK` to the service's own process group, in run-all's console without a window | Ctrl+C to the whole console, as `deploy/windows/stop-run-all.ps1` does; services cannot be reached one by one there |

Services are asked the last of the inventory first, each gets `shutdown.step_s` before the next
one is asked, and after `shutdown.grace_s` what still runs is killed: `SIGKILL` to the process
group on Linux and macOS, `TerminateProcess` plus the job object on Windows. `SIGTERM` uvicorn
handles like Ctrl+C, and a second one does not force an exit, which a second `SIGINT` would.

Not verified on Windows yet, and the largest risk: `polder start` runs under `uv run`, which may
keep its children in a kill-on-close job object. The launcher starts run-all with
`CREATE_BREAKAWAY_FROM_JOB` and, when the job does not allow that, without it; in that case
run-all would end when `uv` exits, without a warning. The Windows smoke test must start Polder
with `uv run polder start` and with `Polder.cmd`, close the window, and check that run-all and
the services keep running, then stop and check for leftover processes and WAL files.

*Added 2026-11-18 (#55).* `polder start` recognizes the run file of the run-all it started by a
launch id, not by a process id. The launcher creates a random id (32 hex digits), passes it with
`--launch-id`, and run-all writes it to `run.json` as `launch_id`. On Windows the venv's
`python.exe` is a redirector that starts the base interpreter as a child process, so the process
the launcher starts is not run-all and the pids never match. The field is optional and the run
file stays version 1: readers ignore keys they do not know, and a file without `launch_id` is
never the launcher's own. The launch id identifies a run; it is not a secret and grants nothing
(the token does). Starting the base interpreter directly was rejected: it depends on CPython
internals (`sys._base_executable`, `__PYVENV_LAUNCHER__`) and otherwise loses the venv's
site-packages and `.pth` files.

## Amendments

**Amendment (2026-11, issue #48).** The control channel also runs allow-listed one-off setup jobs
(`/jobs`) and a reload that restarts every service except the gateway with the recorded profile.
The gateway becomes a client: run-all passes it the channel's address and token in its environment,
and the gateway uses them only in single-user mode.

- The supervisor stays the single parent. A setup job (`hardware`, `download-models`,
  `import-pack`, `filesystem-root`, `find-packs`) runs as child processes of run-all, with
  run-all's interpreter and a script of the installation; `tools/setup_jobs.py` validates each
  request and builds every command line, so nothing from a request becomes a command line except
  a checked profile id, license id, or absolute path. One job runs at a time, and a stop cancels
  it. Planning reads only
  the request's text; what a path leads to (links followed, a share or not, whether it exists) is
  checked by the job's own first step, so an unreachable host cannot block the channel.
- On a fresh install (`--profile auto`, no profile recorded) run-all starts only the services with
  `setup: true`, the gateway, instead of exiting. After setup recorded a profile, `POST /reload`
  answers at once and run-all's loop stops the other services in the order of the stop protocol
  and starts the selection for that profile; the gateway keeps running, and `GET /status` reports
  the outcome.
- The jobs that change the installation (`download-models`, `import-pack`) and the reload run
  only in setup mode; hardware detection and the documents folder are allowed afterwards too.
- Only the service with `gateway: true` gets `POLDER_CONTROL_URL` and `POLDER_CONTROL_TOKEN`.
  run-all removes both from its own environment at start, so no other service or job inherits
  them, and never logs the token. The channel's other defenses do not change: loopback only, the
  token on every request, no request with an `Origin` header. The body cap is raised from 4 KB to
  16 KB, the size a setup request with a long path or every license id needs.
- The setup status the gateway shows is derived from the files on every request (`GET /status`),
  never stored.

See [Running the platform](../operations/run-all.md#setup-mode-and-setup-jobs).

**Amendment (2026-12, issue #224).** In running mode a successful `filesystem-root` job restarts
the services whose `requires_config` names the written config, on the supervisor's main thread
through the stop protocol; `/index` is refused while that job runs. The services to restart come
from run-all's own inventory, never from the request, and the channel gains no route or input.
