# 0016. Cleaning up after a supervisor crash (macOS, Linux)

- **Status:** Proposed
- **Date:** 2026-11-23

## Context

[ADR 0015](0015-process-model-and-stop-protocol.md) makes the supervisor (`tools/run-all.py`) the
single parent and gives it a stop protocol. That protocol works only while run-all is alive. On
Windows a job object ends every service when the supervisor dies. macOS and Linux have no
equivalent.

A beta report (issue #52) showed the result. After `polder start`, a `kill -9`, a crash, or a
Force Quit of run-all (the pid in `run.json`) left every service running and holding its port:

- `polder status` said Polder was not running and that a run file was left behind.
- `polder stop` removed the run file and stopped nothing.
- `polder start` refused, because the ports were taken.

The reporter ended eight processes by hand. The troubleshooting page described exactly those manual
steps.

## Decision

On macOS and Linux, Polder finds and stops the leftovers of a crashed run by itself.

- **run-all leads its own session.** Under `polder start` (`--detached`) run-all is a session
  leader, so every service and everything a service starts belongs to one session whose id is
  run-all's pid. Each service already has its own process group (ADR 0015).
- **Three optional fields in `run.json`.** `session` is true only for a `--detached` run that is
  its own session leader. `groups` lists the name and the process group id of each live service.
  `boot` identifies the boot and the pid namespace the run belongs to. On Linux it is
  `/proc/sys/kernel/random/boot_id` plus the inode of the pid namespace; on macOS it is
  `kern.bootsessionuuid`. run-all rewrites the file after the first start and whenever a service
  exits, restarts, or the inventory reloads, so the list stays current. A list of more than 64
  groups is ignored as a whole, so no cleanup happens. The file stays at version 1, and a reader
  ignores keys it does not know.
- **A stale run file is a possibly crashed run.** `polder stop`, `polder start`, and
  `polder status` treat it that way.
- **What counts as a leftover.** A process is a leftover only when all of these hold:
  - it belongs to the current user;
  - its session id is the dead supervisor's pid;
  - the supervisor pid is not alive (a supervisor that is a zombie, not yet reaped, counts as
    alive, so nothing is cleaned up; that fails closed, and it matters for a future desktop shell
    that keeps its `Popen` without reaping it);
  - the run's `boot` value matches the current boot and pid namespace. A missing or different
    value means no cleanup: an old run file, a reboot, or another container;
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
- **A new run-all does not replace a stale `run.json` that still anchors living leftovers.** It
  keeps the file, because it is the only record that lets `polder stop` find them. Under
  `--detached` it does not start (a busy-port or control-channel message). A console run goes on
  without a control channel. If the process table cannot be read, it warns and replaces the file
  as before.
- **Windows keeps the job object.** The three fields are empty there, and the cleanup does nothing.
- **Console runs are not covered.** `tools/run-all.py` started in a terminal does not lead its own
  session. Use the manual steps in [Troubleshooting](../troubleshooting.md).

Security rules:

- Polder uses `run.json` only when the trusted reader accepts it: a regular file, owned by you,
  mode 600, not a link.
- It signals only processes of your own user id, and only in the run's own boot and pid namespace.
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
- `run.json` now changes while Polder runs: after the first start, and when a service exits or
  restarts, and on a reload.
- A run file from an earlier version has no `session` and no `groups`. It means "no cleanup", as
  before.
- A process that a service moves into a process group of its own can survive a normal
  `polder stop` while the supervisor is alive. This gap predates this ADR. After a crash, the
  session lets the cleanup reach such a process anyway.

  > **Update (2026-12-14):** The file-share agent's project and incognito ingest jobs are such
  > processes, and they no longer survive a stop
  > ([#396](https://github.com/polder-ai/polder/issues/396)). Each job ends itself, its parse
  > processes and their LibreOffice conversions once the agent that started it is gone: it checks
  > its parent about ten times a second against the process id the agent passed it. `polder stop`
  > can return while a job still runs for up to about a second. The jobs stay in the service's
  > session, so the cleanup after a crash still reaches them.

  > **Update (2026-12-27):** LibreOffice no longer leaves the session
  > ([#459](https://github.com/polder-ai/polder/issues/459)). It ran in a session of its own,
  > which the cleanup could not find; it now has only a process group of its own, so the cleanup
  > stops it as "process group N" (see [ADR 0021](0021-installed-libreoffice-opt-in.md)). The
  > Jira and Confluence pipeline commands also pass a `SIGTERM` on to the index rebuild they
  > started, as the file-share agent's already did.
- Pid reuse is unlikely to fool the check. Within one boot and one pid namespace, the kernel never
  reuses a pid while a process group or session with that id still exists, so while the leftovers
  live, their session cannot be someone else's. A reboot or another pid namespace could reuse the
  numbers, and the `boot` value closes that case: it must match, or nothing is cleaned up. When
  the run file names a boot but the current one cannot be read, the check counts as failed and the
  run file is kept.
- Residual risk: if every leftover dies some other way (killed by hand, the OOM killer) and the run
  file stays, a later session that reuses the dead supervisor's pid and also holds a group with a
  recorded pgid would match. A destroyed pid namespace can also hand its inode number to a new one
  within one boot, which falls in the same class. All of this needs the whole old session to die
  first and two pid reuses in one boot, so it is very unlikely, and it only ever reaches your own
  processes; `polder status` shows the real process names first.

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
