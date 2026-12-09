# 0020. Upload targets and incognito sessions

- **Status:** Proposed. The defaults under [Decisions to confirm](#decisions-to-confirm) are for
  the maintainer to confirm.
- **Date:** 2026-12-09

## Context

[ADR 0017](0017-projects.md) gave each user private projects: named document collections that only
their owner can ask about. Three follow-up features build on it:

- **Upload from the chat input** into the project chosen under the box
  ([#250](https://github.com/polder-ai/polder/issues/250)).
- **Upload into the shared documents folder,** so the normal index run processes the file and
  everyone can ask about it. Other users get a personal inbox
  ([#251](https://github.com/polder-ai/polder/issues/251)).
- **An incognito chat,** where what a user asks and adds is removed from Polder when they leave
  ([#252](https://github.com/polder-ai/polder/issues/252)).

The three tracks touch the same contracts in `packages/shared-types/src/index.ts`. This ADR fixes
those contracts first, so the tracks do not edit the file at the same time
([#249](https://github.com/polder-ai/polder/issues/249)).

Two facts of the current code shape the decision:

- **Only the filesystem agent knows the documents folder.** Its source roots live in the agent's
  configuration and can change through the setup wizard. The gateway sees them only in the index
  status (`IndexStatus.roots`, [#225](https://github.com/polder-ai/polder/issues/225)).
- **The gateway's orphan cleanup protects projects on purpose.** When the gateway starts, it
  deletes agent projects that have no gateway row, but deletes nothing when more than half of the
  agent's projects would go (`apps/api/src/projects/projects.service.ts`). Short-lived sessions
  stored as projects would trip that rule on every restart.

## Decision

An uploaded file goes to **exactly one target** (`UploadTarget`). The web app shows the target in
words that say who can read the file; it never offers a bare "Automatic".

| Target | Who | Where the file lives | Who can ask about it |
|---|---|---|---|
| `project` | Anyone with projects | The project (ADR 0017, unchanged) | The project's owner |
| `personal` | Anyone with projects; the default for users who are not administrators | The user's personal inbox project | The user |
| `documents-folder` | Administrators only | `uploads.subfolder` of the filesystem agent's first root | Everyone the filesystem source is granted to |
| `incognito` | Anyone with incognito on | The agent's `ephemeral/` directory | The user, in that session only |

`CapabilitiesResponse.uploads.autoTarget` tells the web app where a file goes when the user chose
no project: `documents-folder` for an administrator whose folder the agent can write to,
`personal` for other users, and `null` when neither applies.

### 1. Project

Unchanged. The web app uploads through `POST /api/projects/:pid/documents` as ADR 0017 describes.

### 2. The shared documents folder

**The filesystem agent owns the write.** The gateway streams the upload over loopback to a new
agent route behind the existing per-run project bearer token (ADR 0017). No new listener opens.
The agent:

- **Resolves the target folder.** It joins `uploads.subfolder` to its first root, creates the
  subfolder when missing, and refuses when the resolved path leaves the root (an absolute subfolder,
  `..`, or a symbolic link that points elsewhere).
- **Generates the file name.** The client's file name is only a suggestion:
  - the base name only: everything up to the last `/` or `\` is dropped;
  - control characters, bidirectional overrides and isolates, and the characters Windows forbids
    (`< > : " / \ | ? *`) are removed; leading dots and trailing dots and spaces are removed;
  - a stem that is a reserved Windows device name (`CON`, `PRN`, `AUX`, `NUL`, `COM1` to `COM9`,
    `LPT1` to `LPT9`, and their superscript-digit forms), in any case and with any extension, gets
    a suffix so it is no longer reserved;
  - the name is normalized to NFC and cut to fit the file system's name limit, with room for a
    collision suffix;
  - the extension is the one the type check accepted (the allow-list and magic-byte checks of
    ADR 0017), in lowercase; an empty stem becomes a fixed placeholder.
- **Never overwrites.** It creates the file exclusively (`open(..., "xb")`), so a race with another
  writer cannot replace a file either. When the name is taken it tries `name (2).ext`,
  `name (3).ext`, and so on, up to a fixed limit, and then refuses. A partial file is removed when
  the write fails.
- **Queues a normal index run.** It starts the pipeline as `POST /api/run` does. When a run is
  already going, it marks one more run to start after it, so the file is not left waiting for the
  schedule.

The file then takes the normal path: parsing, classification by the local model, and the shared
index. Nothing about it is private.

The gateway keeps a row per upload (id, uploader, display name, stored name, size, time) so that
`GET /api/uploads/:id` can report `waiting` until a run picks the file up, then the run's progress
from `IndexStatus`, and so that `DELETE /api/uploads/:id` can ask the agent to remove that one
file. The agent deletes only a file it wrote, and only while its content is still what was
uploaded.

**Who may use it:** the single-user administrator (ADR 0011) and OIDC administrators. Every other
user gets a 403. The web app asks for a one-time confirmation that names the target folder
(`UploadsCapability.documentsFolder`).

### 3. The personal inbox

A user who is not an administrator and picks no project uploads into a personal inbox; any user
with projects can pick it explicitly. The inbox
is an ordinary ADR 0017 project with `Project.inbox` set. The gateway creates it on the first
upload with target `personal` and answers as the project upload route does. Ownership, limits,
deletion, and the orphan cleanup work as for any project.

### 4. Incognito sessions

An incognito session is an ephemeral document set and an in-memory conversation.

**In the filesystem agent:**

- **Its own directory.** Session files live under `ephemeral/<session id>/` in the agent's data
  directory, next to `projects/` and never inside it, with the project store's layout (database,
  one shard, media store) and the same extraction safeguards.
- **Wiped without conditions.** The agent deletes the whole `ephemeral/` directory when it starts,
  before it serves a request. Unlike the orphan cleanup, no safety rule applies: nothing in it is
  meant to survive a restart.
- **Out of every other search.** Shard discovery and the fetcher skip `ephemeral/`, as they skip
  `projects/`.
- **No stray copies.** A parse job runs with its temporary directory (`TMPDIR`, `TEMP`, `TMP`)
  inside the session directory, so a converter such as LibreOffice writes its temporary files
  there instead of the system temporary directory.
- **No classification.** As for projects, no language model runs while a session file is indexed.

**In the gateway:**

- **Memory only.** The session, its file list, and its follow-up history live in the gateway's
  memory. No row goes to its database, and no thread or message is persisted.
- **Wipe at start.** When the gateway starts, it asks the agent to delete every ephemeral session,
  and retries while the agent is still starting. A gateway that restarted while the agent kept
  running therefore leaves nothing behind.
- **Heartbeat and idle timeout.** A closed tab cannot be observed reliably, so the web app sends a
  heartbeat while the session is open (`IncognitoSession.heartbeatSeconds`). A session ends when
  the user leaves it, when no heartbeat arrives within a fixed grace period, after
  `incognito.idleMinutes` without a question or upload, or when the gateway or the agent restarts.
  Ending a session deletes its files at the agent and its history in the gateway.
- **No caching.** Every incognito response carries `Cache-Control: no-store`.
- **Questions.** `AskRequest.incognitoSessionId` selects the session. Such a question searches the
  shared sources the user may read, read-only, plus the session's own files, and goes through
  rerank and fusion like any other. It cannot be combined with `projectId`, `sources`, or
  `threadId` (a 400).
- **Logs.** Logs carry session ids, sizes, and hashes, never question text or file names.

**In the web app:** the conversation stays in memory, never in local storage or IndexedDB. The
upload target is locked to the session while it is open. The texts say "deleted from Polder",
never "never stored".

### Contracts

All additive, in `packages/shared-types/src/index.ts`:

- `UploadTarget`, `UploadTargetKind`, and `UPLOAD_TARGET_KINDS`.
- `POST /api/uploads` (`CreateUploadParams`, `CreateUploadResponse`), `GET /api/uploads/:id`
  (`GetUploadResponse`, which carries the `IndexStatus` of
  [#225](https://github.com/polder-ai/polder/issues/225) for the documents folder),
  `DELETE /api/uploads/:id` (`DeleteUploadResponse`), `Upload`, and `UPLOAD_STATUSES`.
- The incognito session routes: `IncognitoSession` and `IncognitoSessionResponse`.
- `CapabilitiesResponse.uploads` (`autoTarget`: `documents-folder`, `personal`, or `null`) and
  `CapabilitiesResponse.incognito`.
- `AskRequest.incognitoSessionId`, and `Project.inbox`.

The error codes come with the routes, together with the web app's texts for each of them, because
the web app's catalog test requires a text for every code in `API_ERROR_CODES`. Proposed codes:
`upload_not_found` (404), `upload_target_forbidden` (403), `upload_target_unavailable` (503, no
writable documents folder), `incognito_disabled` (404), `incognito_session_not_found` (404),
`incognito_conflict` (400), and `incognito_storage_limit_reached` (409). The file checks reuse the
`project_file_*`, `project_type_not_allowed`, and `project_content_mismatch` codes.

### Configuration

| Key | Read by | Default | Meaning |
|---|---|---|---|
| `uploads.subfolder` | Filesystem agent | `Polder uploads` | Folder under the first root that uploads go to |
| `incognito.enabled` | Gateway (`polder.yaml`) | `true` | Offer incognito sessions |
| `incognito.idleMinutes` | Gateway | `30` | Minutes without a question or upload before a session ends |
| `incognito.maxBytes` | Gateway | 100 MiB | Most bytes of files one session holds |

These keys are not in any configuration file yet. Each one is added together with the code that
reads it: configuration that nothing reads would suggest a feature that does not exist.

## What Polder cannot promise

Polder deletes what it stored, and says "deleted from Polder". It cannot promise more:

- **Secure erase.** On an SSD, deleting a file does not overwrite the blocks that held it. Wear
  leveling and TRIM decide when the data is gone. Full-disk encryption (BitLocker, FileVault, LUKS)
  is the protection that works.
- **Swap and memory.** The operating system can page gateway or agent memory, including a session's
  history, to swap or a hibernation file. The inference server can keep a recent prompt in memory
  until a later one replaces it.
- **The user's own copy.** The file the user picked stays on their computer, and the browser keeps
  its own history and downloads.
- **Backups.** A backup of the data directory (Time Machine, Windows File History, a server backup)
  can copy session files while a session is open.
- **Synced folders.** When the documents folder is in OneDrive, iCloud Drive, Dropbox, or a similar
  folder, an upload to it leaves the machine through that service. The confirmation names the
  folder; Polder does not detect sync clients.

## Consequences

- Administrators can add a file for everyone without leaving the chat, and the file takes the
  same path as one copied into the folder by hand.
- The filesystem agent gains its first write path into a user folder. Name generation, the root
  check, and exclusive creation need tests for Windows names and a security review before release.
- Users who are not administrators always have a private place to upload to, with no new storage
  model.
- An incognito session costs memory in the gateway and disk in the agent while it is open. Both are
  bounded by `incognito.maxBytes` and the idle timeout.
- A gateway restart ends every incognito session. A user loses an open incognito conversation; that
  is the promise, not a defect.
- A gateway that predates incognito sessions ignores `incognitoSessionId` and would store the
  question as a normal thread. The web app offers incognito only while
  `capabilities.incognito.available` is true, and web and gateway ship together.
- An uploaded file that a running index run reads before it is complete is read again by the run
  queued after the write.

## Alternatives considered

- **The gateway writes into the documents folder.** Rejected: the gateway does not know the roots,
  which belong to the agent's configuration and can change through the setup wizard. Two writers
  would also need two copies of the path and name checks.
- **Incognito sessions as ordinary projects.** Rejected: a restart would leave many agent projects
  without gateway rows, and the orphan cleanup refuses to delete when more than half of the agent's
  projects are unknown. Weakening that rule would put real projects at risk after a database
  restore. Projects are also persisted in the gateway database, which incognito must avoid.
- **Overwrite or reject on a name collision in the documents folder.** Rejected: an overwrite could
  destroy a colleague's file, and a rejection makes the user rename files by hand. A numbered
  suffix is what file managers do.
- **The client's file name used as is.** Rejected: path separators, reserved Windows names, and
  bidirectional characters make it unsafe as a path.
- **A session that ends only on an explicit "Leave".** Rejected: a closed tab or a crashed browser
  would leave files behind until the next restart.

## Decisions to confirm

Defaults proposed in [#249](https://github.com/polder-ai/polder/issues/249) and in this ADR, for
the maintainer to confirm or change:

1. Upload into the shared documents folder is for administrators only; other users get a personal
   inbox project.
2. The upload subfolder is `Polder uploads`, configurable with `uploads.subfolder` in the
   filesystem agent's configuration.
3. An incognito session answers from the shared sources the user may read, read-only, plus its own
   files.
4. The idle timeout is 30 minutes, configurable with `incognito.idleMinutes`.
5. Incognito is on by default (`incognito.enabled: true`), and one session holds at most 100 MiB
   (`incognito.maxBytes`).
6. An administrator whose documents folder cannot be written gets `autoTarget: null`, not the
   personal inbox, as #251 says.
7. A request with `incognitoSessionId` cannot also carry `threadId`, in addition to `projectId`
   and `sources`.
8. The web app sends a heartbeat every 30 seconds, and a session ends after 3 minutes without one.
   The grace allows for browsers that slow timers in background tabs.
9. An upload into the documents folder is never compared with the folder's existing files by
   content; only the name is checked.
10. A user has at most one incognito session open; starting another ends the first.
