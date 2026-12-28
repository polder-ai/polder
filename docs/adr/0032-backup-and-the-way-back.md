# 0032. Backup, and the way back after an update

- **Status:** Proposed
- **Date:** 2026-12-28

## Context

The gateway changes `threads.db` when a new version starts for the first time. That file holds the
chats, the roles, the saved settings, and the names of projects. Until now nothing was copied first,
and nothing noticed when an older version opened a database that a newer one had changed
([#536](https://github.com/polder-ai/polder/issues/536)).

Two facts make the way back harder than putting one file back:

- **The names of projects and their files live apart.** `threads.db` has the names, the filesystem
  agent has the files. The gateway deleted, at its start, the agent's projects without a row in
  `threads.db`, unless more than half had none ([ADR 0017](0017-projects.md)). An older `threads.db`
  does not know the newest projects, so that cleanup deleted their files, which may be the only copy.
- **A copy by hand is easy to get wrong.** The data folder also holds the models, and the databases
  can have changes in a write-ahead log that a file copy misses.

## Decision

**A copy before every change of the database, no start on a database from a newer version, no
deletion of files because a row is missing, and one command that copies what cannot be made again.**

### Before a migration

When a migration is pending and the database is not empty, the gateway copies it with SQLite's
`VACUUM INTO` to `before-update/threads-before-update-<number>.db` next to it, private to the user.
The number is the last migration in the copy, so there is one copy per state of the database, and a
start that fails again and again replaces its own copy only. Three copies stay, and no file with
another name is ever removed. When the copy fails, or another gateway migrated the database while it
was made, no migration runs.

`VACUUM INTO` leaves out the free space of the file, where SQLite keeps the text of deleted rows until
it needs the room. `polder backup` does the same with every database it copies.

### A database from a newer version

The gateway refuses to start when the database holds a migration it does not know. It writes nothing,
and the message names the copy to go back to. There is no setting to start anyway. Version 0.1.1 and
older do not have this check.

The way back moves `threads.db` away together with its `-journal`, `-wal`, and `-shm` files: SQLite
would apply one that stays behind to the copy put in its place.

### Projects without a row

The gateway only logs them, with their ids. Every way to delete a project keeps its row until the
agent confirmed the delete, so a missing row is a sign of another database, not of a leftover. This
replaces the rule on orphans in ADR 0017. It holds from 0.2.0: version 0.1.1 and older still delete
such projects, so the way back to them starts with a copy of the projects folder.

### `polder backup <folder>`

It makes a new folder, private to the user before anything is written, in the folder the user names.
It holds the databases, the configuration, the logo, and the files of projects and chats, in the
layout of the data folder, with a manifest. It leaves out what Polder can download or build again,
incognito sessions, and the user's own documents folder. The copy of a project's database asks the
filesystem agent to build that project's search index again at its next start.

It refuses a folder inside Polder's data, the installation, or anything an agent indexes (a source
root, also one that is turned off, or a folder of exports): the next index run would make private
projects and chats searchable for everybody with access to that source.

The manifest is a list, not a signature. It shows whether a backup is finished, not whether somebody
changed it.

There is no `restore` command. Putting a backup back is a few folders to move and copy while Polder is
stopped ([Install guide](../install.md#put-a-backup-back)).

## Consequences

- An update needs room for one more copy of `threads.db`.
- The copies hold chats that the user deleted after the update, until later updates push them out or
  the user deletes the folder.
- The files of a project that `threads.db` does not know stay on the disk until someone deletes the
  folder. The web app does not show them.
- A developer who switches back to a branch with fewer migrations gets the refusal too, with the copy
  to use.
- The backup is not encrypted. It is as private as the folder it is in.
- The launcher writes one counter in a table of the filesystem agent. A test with the agent's own code
  keeps the two together.

## Alternatives considered

- **Migrate down when an older version starts.** Rejected: the older version does not have the code
  of the newer migrations, and a `down()` that drops a table loses data without asking.
- **Start with a warning on a newer database.** Rejected: it works until a migration changes what a
  column means, and then it damages data without a sign.
- **Keep the orphan cleanup with a stricter limit.** Rejected: one newer project is as valuable as
  ten, and nothing was found that leaves a real orphan.
- **Put the search indexes of projects in the backup.** Rejected: a copy made while a job writes can
  hold files that do not belong together.
- **A `restore` command.** Not now: it would be the one command that overwrites live data, with checks
  of its own for the version, the running services, and a copy that stops halfway.
- **An encrypted backup.** Not now: it needs a password that a user can lose. A disk with BitLocker,
  FileVault, or LUKS gives the same protection.
