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
  supervisor dies, but it is a hard kill, not a clean stop.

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
