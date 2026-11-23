# 0016. Cleaning up after a supervisor crash (macOS, Linux)

- **Status:** Accepted
- **Date:** 2026-11-23

## Context

[ADR 0015](0015-process-model-and-stop-protocol.md) makes the supervisor (`tools/run-all.py`) the
single parent and gives it a stop protocol. That protocol works only while run-all is alive. On
Windows a job object ends every service when the supervisor dies. macOS and Linux have no
equivalent.

Beta finding F2 (issue #52) showed the result. After `polder start`, a `kill -9`, a crash, or a
Force Quit of run-all (the pid in `run.json`) left every service running and holding its port:

- `polder status` said Polder was not running and that a run file was left behind.
- `polder stop` removed the run file and stopped nothing.
- `polder start` refused, because the ports were taken.

The tester ended eight processes by hand. The troubleshooting page described exactly those manual
steps.

## Decision

On macOS and Linux, Polder finds and stops the leftovers of a crashed run by itself.

- **run-all leads its own session.** Under `polder start` (`--detached`) run-all is a session
  leader, so every service and everything a service starts belongs to one session whose id is
  run-all's pid. Each service already has its own process group (ADR 0015).
- **Two optional fields in `run.json`.** `session` is true when run-all is its own session leader.
  `groups` lists the name and the process group id of each live service. run-all rewrites the file
  when a service restarts or the inventory reloads, so the list stays current. `session` is true
  only for a `--detached` run that leads its own session. A list of more than 64 groups is ignored
  as a whole, so no cleanup happens. The file stays at version 1, and a reader ignores keys it
  does not know.
- **A stale run file is a possibly crashed run.** `polder stop`, `polder start`, and
  `polder status` treat it that way.
- **What counts as a leftover.** A process is a leftover only when all of these hold:
  - it belongs to the current user;
  - its session id is the dead supervisor's pid;
  - the supervisor pid is not alive;
  - at least one member of that session is a recorded group (the anchor).

  Nothing is done while the supervisor is alive.
- **How leftovers are stopped.** Every process group in that session gets `SIGTERM`. The recorded
  groups come first, in reverse inventory order, so the gateway goes first. Groups of the same
  session that the run file does not name (index runs, a restart that was not recorded yet) follow
  by group id. Polder waits the grace period from the run file, clamped to 1 to 120 seconds, and
  then sends `SIGKILL` to the groups still in the session. A group that appears during the stop
  is killed too and reported as "process group N". It checks the membership again before every
  signal. A zombie is not a survivor.
- **`polder stop`** removes `run.json` only after the leftovers are gone. If any survive, it keeps
  the file, so a retry can find them, and it exits with 1.
- **`polder start`** stops verified leftovers by itself, says which, and continues only after a
  clean stop. If any leftover survives, it keeps `run.json`, prints "Polder did not start.", and
  exits with 1. A port held by anything else still stops the start, as before.
- **The process table cannot be read.** `polder stop` keeps `run.json`, says why, and exits with 1.
  `polder start` warns and continues as before. `polder status` adds one line.
- **A new run-all refuses to start over a stale `run.json` that still anchors living leftovers.**
  It keeps the file, because it is the only record that lets `polder stop` find them. Under
  `--detached` it exits with "--detached needs the control channel; nothing is started". If the
  process table cannot be read, it warns and replaces the file as before.
- **Windows keeps the job object.** The two fields are empty there, and the cleanup does nothing.
- **Console runs are not covered.** `tools/run-all.py` started in a terminal does not lead its own
  session. Use the manual steps in [Troubleshooting](../troubleshooting.md).

Security rules:

- Polder uses `run.json` only when the trusted reader accepts it: a regular file, owned by you,
  mode 600, not a link.
- It signals only processes of your own user id.
- It never signals a pid, group id, or session id of 1 or lower, or the launcher's own.
- It ignores a run file with more than 64 groups, and it sanitizes the names before it prints
  them.
- It runs `/bin/ps` by absolute path and starts no shell.

## Consequences

- Recovery is one command, and `polder start` does it without being asked. Nobody has to find
  eight processes by hand.
- Services get a clean `SIGTERM` first, so SQLite closes its WAL files normally. The kill comes
  only after the grace period.
- Orphans keep running, and keep their memory (GPU memory included), until the next `polder`
  command finds them.
- `run.json` now changes while Polder runs: on a service restart and on a reload.
- A run file from an earlier version has no `session` and no `groups`. It means "no cleanup", as
  before.
- A process that a service moves into a process group of its own can survive a normal
  `polder stop` while the supervisor is alive. This gap predates this ADR. After a crash, the
  session lets the cleanup reach such a process anyway.
- A residual risk remains, and it is very unlikely. All of this would have to happen: the whole
  old session died, its pid was reused as the session id of a new session, and a recorded group id
  was reused inside that new session. Then Polder could signal processes of that new session. They
  would still be yours.

## Alternatives considered

- **`PR_SET_PDEATHSIG` on Linux.** Rejected. It exists only on Linux, it needs `preexec_fn`, which
  is unsafe in a threaded supervisor, it fires when the parent's thread exits, not the process, and
  it does not reach grandchildren.
- **A lifeline pipe with a wrapper per service.** Rejected. It adds eight interpreters, needs
  signal plumbing, and the wrapper can be killed too.
- **A watchdog process.** Not built. It is a possible later step if lingering orphans cause harm,
  for example by holding GPU memory.
- **Start-time fingerprints of the processes.** Rejected. Session id plus a recorded group is
  stronger. On macOS, `ps lstart` has a resolution of one second and depends on the locale.
- **psutil.** Rejected. It is a new binary dependency for a few `ps` calls.
- **Stopping whatever holds our ports.** Rejected. It could kill an unrelated program.
- **Operating system services** (launchd, systemd). Rejected for the same reasons as in ADR 0015.
