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

Three facts of the current code shape the decision:

- **Only the filesystem agent knows the documents folder.** Its source roots live in the agent's
  configuration and can change through the setup wizard. The gateway sees them only in the index
  status (`IndexStatus.roots`, [#225](https://github.com/polder-ai/polder/issues/225)).
- **The gateway's orphan cleanup protects projects on purpose.** When the gateway starts, it
  deletes agent projects that have no gateway row, but deletes nothing when more than half of the
  agent's projects would go (`apps/api/src/projects/projects.service.ts`). Short-lived sessions
  stored as projects would trip that rule on every restart.
- **The ask parser ignores fields it does not know.** `parseAskRequest`
  (`apps/api/src/ask/ask.dto.ts`) reads the fields it knows and drops the rest, so a field added
  to `AskRequest` is silently lost on a gateway that predates it.

## Decision

An uploaded file goes to **exactly one target**, and each target has its own route. The web app
shows the target in words that say who can read the file; it never offers a bare "Automatic".

| Target | Who | Route | Where the file lives | Who can ask about it |
|---|---|---|---|---|
| Project | Anyone with projects | `POST /api/projects/:pid/documents` | The project (ADR 0017, unchanged) | The project's owner |
| Personal inbox | Anyone with projects; the default for users who are not administrators | `POST /api/projects/inbox`, then the project route | The user's inbox project | The user |
| Documents folder | Administrators only | `POST /api/uploads` | `uploads.subfolder` of the filesystem agent's first root | Everyone the filesystem source is granted to |
| Incognito session | Anyone with incognito on | `POST /api/incognito/sessions/:sid/uploads` | The agent's `ephemeral/` directory | The user, in that session only |

`CapabilitiesResponse.uploads.autoTarget` tells the web app where a file goes when the user chose
no project: `documents-folder` for an administrator whose folder the agent can write to,
`personal` for other users, and `null` when neither applies.

**Uploads and incognito depend on projects.** They reuse the projects machinery: the upload checks
(size, allow-list, magic bytes), the agent's project store, and the per-run projects bearer token,
which the agent accepts only while `projects.enabled` is true. So `CapabilitiesResponse.uploads`
and `CapabilitiesResponse.incognito` are sent only together with `CapabilitiesResponse.projects`,
and `projects.maxFileSizeMb` and `projects.allowedExtensions` apply to every target. The two
capabilities carry no limits of their own beyond the incognito session limits.

**The first root** is the first entry of the filesystem agent's configured roots, in configuration
order: the order `IndexStatus.roots` lists them. Changing the roots in the setup wizard can change
it.

### 1. Project

Unchanged. The web app uploads through `POST /api/projects/:pid/documents` as ADR 0017 describes.

### 2. The shared documents folder

**The filesystem agent owns the write.** The gateway streams the upload over loopback to a new
agent route behind the existing per-run projects bearer token (ADR 0017). No new listener opens.
The agent:

- **Resolves the target folder.** It joins `uploads.subfolder` to its first root, creates the
  subfolder when missing, and refuses when the resolved path leaves the root (an absolute subfolder,
  `..`, or a symbolic link or junction that points elsewhere).
- **Generates the file name.** The client's file name is only a suggestion:
  - the base name only: everything up to the last `/` or `\` is dropped;
  - control characters, invisible format characters (such as zero-width spaces and soft hyphens),
    bidirectional overrides and isolates, and the characters Windows forbids
    (`< > : " / \ | ? *`) are removed; leading dots and trailing dots and spaces are removed;
  - dots left inside the stem become `_`, so an inner extension cannot disguise the file
    (`x.docx.exe` is stored as `x_docx_exe.pdf`);
  - a stem that is a reserved Windows device name (`CON`, `PRN`, `AUX`, `NUL`, `COM0` to `COM9`,
    `LPT0` to `LPT9`, and their superscript-digit forms), in any case and with any extension, gets
    a suffix so it is no longer reserved;
  - the name is normalized to NFC and cut to fit the file system's name limit, with room for a
    collision suffix;
  - the extension is the one the type check accepted (the allow-list and magic-byte checks of
    ADR 0017), in lowercase; an empty stem becomes a fixed placeholder.
- **Never writes through a link.** On Linux and macOS it walks from the root with directory
  handles that refuse links, creates the file exclusively under the held folder handle, and checks
  that the folder is still in place before the first byte. A delete hashes the open file and
  removes it only when it is still the same file in the same place. Windows has no directory
  descriptors, so there the agent holds a file handle on the root and every folder below it,
  opened without following a reparse point and without `FILE_SHARE_DELETE`: no folder on the way
  can be renamed or swapped for a junction while it is held. The file is created exclusively
  without following a link, its final path is checked through the handle, and a delete hashes
  and removes the file through one handle that nobody may write or delete meanwhile.
- **Never overwrites.** The exclusive create means a race with another writer cannot replace a
  file either. When the name is taken it tries `name (2).ext`,
  `name (3).ext`, and so on, up to a fixed limit, and then refuses. A partial file is removed when
  the write fails.
- **Records what it wrote.** It keeps the upload id, the path relative to the root, and the
  SHA-256 of the content in its data directory, so it can report on that file and delete only a
  file it wrote.
- **Queues a normal index run.** It starts the pipeline as `POST /v1/admin/run` does. When a run is
  already going, it marks one more run to start after it, so the file is not left waiting for the
  schedule.

The file then takes the normal path: parsing, classification by the local model, and the shared
index. Nothing about it is private.

The gateway keeps a row per upload (id, uploader, display name, stored name, size, time).
`GET /api/uploads/:id` reports `waiting` until a run picks the file up, then the file's status,
and carries the run's phase and file counters (`GetUploadResponse.index`, a `Pick` of
`IndexStatus` without the roots). `DELETE /api/uploads/:id` asks the agent to remove that one
file. The agent removes it only while its content still has the recorded SHA-256; otherwise the
gateway answers 409 `upload_changed` and the file stays, because someone has edited it since.

`/api/uploads` serves the documents folder only. Incognito files have their own routes (section 4).

**Who may use it:** the single-user administrator (ADR 0011) and OIDC administrators. Every other
user gets a 403. The web app asks for a one-time confirmation that names the target folder. The
path comes from `IndexStatus.uploadsFolder` on the admin-only `GET /api/index/status`, next to
`IndexStatus.roots`. This is an explicit, admin-only exception to ADR 0017's rule that no local
path reaches the web app; no other route and no capability carries the path.

### 3. The personal inbox

A user who is not an administrator and picks no project uploads into a personal inbox; any user
with projects can pick it explicitly. The inbox is an ordinary ADR 0017 project with
`Project.inbox` set:

- **Found or created by one route.** `POST /api/projects/inbox` takes no body and answers
  `CreateProjectResponse`: 201 when it created the inbox, 200 when the caller already had one. It
  is idempotent, and the gateway keeps at most one inbox per owner (a unique constraint), so two
  tabs racing on the first upload get the same project.
- **Uploads use the project route.** The web app then uploads through
  `POST /api/projects/:pid/documents`, with the same name-conflict and duplicate handling as any
  project.
- **Limits.** The inbox does not count toward `projects.maxProjectsPerUser`, so a user at the limit
  can still upload. Its files count toward `projects.maxBytesPerUser` like any other project's.
- **Rename and delete.** Renaming the inbox is refused (409 `project_inbox_rename_refused`); the
  web app names it in its own language. Deleting it is allowed, and the next upload to the inbox
  creates a new one through `POST /api/projects/inbox`.

Ownership, search, and the orphan cleanup work as for any project.

### 4. Incognito sessions

An incognito session is an ephemeral document set and an in-memory conversation.

**In the filesystem agent:**

- **Its own directory.** Session files live under `ephemeral/<session id>/` in the agent's data
  directory, next to `projects/` and never inside it, with the project store's layout (database,
  one shard, media store) and the same extraction safeguards.
- **Wiped without conditions.** The agent deletes the whole `ephemeral/` directory when it starts,
  before it serves a request. Unlike the orphan cleanup, no safety rule applies: nothing in it is
  meant to survive a restart.
- **Never through a link.** Before it wipes, the agent checks that `ephemeral/` is a real directory,
  not a symbolic link or a Windows junction. When it is a link, the agent deletes nothing, logs a
  warning, and refuses incognito sessions until an administrator removes the link, so a planted
  link cannot turn the wipe on another folder. Inside the directory, the wipe removes links
  themselves and never follows them.
- **Out of every other search.** Shard discovery and the fetcher skip `ephemeral/`, as they skip
  `projects/`.
- **No stray copies.** A parse job runs with its temporary directory (`TMPDIR`, `TEMP`, `TMP`)
  inside the session directory, so a converter such as LibreOffice writes its temporary files
  there instead of the system temporary directory.
- **No classification.** As for projects, no language model runs while a session file is indexed.

**In the gateway:**

- **Memory only.** The session, its file list, and its follow-up history live in the gateway's
  memory. No row goes to its database, and no thread or message is persisted.
- **A controller of its own.** All incognito routes, the question route included, live in one
  controller that never injects the threads service, so no code path from it can persist a thread
  or message. The controller sets `Cache-Control: no-store` on every response it sends, errors and
  the event stream included.
- **Questions on their own route.** `POST /api/incognito/sessions/:sid/chat/stream` takes an
  `IncognitoAskRequest` (`question` and `topK` only; any other field is a 400 `invalid_request`)
  and answers with the same SSE events as `/api/chat/stream`. `DoneEvent.thread` is always absent.
  A gateway that predates incognito answers 404 on this route, so an incognito question fails
  closed instead of being stored as a normal thread.
- **What a question searches.** The shared sources the user may read, read-only, plus the
  session's own files, through rerank and fusion like any other question. Snippets from the
  session's files have source `incognito`: id prefix `inc-` (`inc-1-4`), `title` the upload's
  display name (`Upload.name`), `url` `''` (never a local path), `metadata.uploadId`, and no images.
  The gateway emits `agent.incognito.fetching`, `agent.incognito.done`, and
  `agent.incognito.skipped` for them, next to the agent phases.
- **Files.** `POST /api/incognito/sessions/:sid/uploads` answers 202 `{ upload }`;
  `DELETE /api/incognito/sessions/:sid/uploads/:id` answers the session. The web app polls the
  files' status with `GET /api/incognito/sessions/:sid`.
- **Wipe at start.** When the gateway starts, it asks the agent to delete every ephemeral session,
  and retries while the agent is still starting. A gateway that restarted while the agent kept
  running therefore leaves nothing behind.
- **Heartbeat and idle timeout.** A closed tab cannot be observed reliably, so the web app sends a
  heartbeat while the session is open (`IncognitoSession.heartbeatSeconds`). A session ends when
  the user leaves it, when no heartbeat arrives within a fixed grace period, after
  `incognito.idleMinutes` without a question or upload, or when the gateway or the agent restarts.
  `IncognitoSession.idleSecondsLeft` counts down from the gateway's clock, so a client whose clock
  is off still shows the right time. Ending a session deletes its files at the agent and its
  history in the gateway.
- **Leaving.** The web app ends a session with `DELETE /api/incognito/sessions/:sid`, and on
  `pagehide` with `navigator.sendBeacon` to `POST /api/incognito/sessions/:sid/end`, which ignores
  its body and answers 204. A beacon that does not arrive leaves the heartbeat grace to end the
  session. The session id is random and bound to its user, so a forged request cannot end
  another user's session.
- **Bounded.** One session holds at most `incognito.maxBytes` of files, and the gateway holds at
  most `incognito.maxSessions` sessions at once, so the disk the agent's `ephemeral/` can take is
  bounded by their product.
- **Logs.** Logs carry session ids, sizes, and hashes, never question text or file names.

**In the web app:** the conversation stays in memory, never in local storage or IndexedDB. The
upload target is locked to the session while it is open. The texts say "deleted from Polder",
never "never stored".

### Agent routes

The tracks need these filesystem agent routes. All are loopback only, behind the existing per-run
projects bearer token (ADR 0017): the bearer middleware that guards `/projects` today covers
their prefixes too, before a body is read. They answer 503 like the project routes while that
token is not set. The paths are a proposal for the tracks to settle:

| Route | Purpose |
|---|---|
| `PUT /uploads/{upload_id}` | Write one file into the documents folder, record it, and queue an index run; answers the stored name and SHA-256 |
| `GET /uploads/{upload_id}` | One upload's status: waiting, in the current run, ready, or failed |
| `DELETE /uploads/{upload_id}` | Delete one file the agent wrote, only while its SHA-256 matches (409 otherwise) |
| `PUT /ephemeral/{session_id}` | Create a session's directory |
| `PUT /ephemeral/{session_id}/documents/{upload_id}` | Store and index one session file |
| `GET /ephemeral/{session_id}/documents` | The session files' statuses |
| `DELETE /ephemeral/{session_id}/documents/{upload_id}` | Delete one session file |
| `POST /ephemeral/{session_id}/search` | Search the session's files |
| `DELETE /ephemeral/{session_id}` | Delete one session and everything in its directory |
| `DELETE /ephemeral` | Delete every session; the gateway calls it when it starts |

### Contracts

All additive, in `packages/shared-types/src/index.ts` and `index-status.ts`:

- `POST /api/projects/inbox` (`CreateProjectResponse`) and `Project.inbox`.
- `POST /api/uploads` (`CreateUploadResponse`), `GET /api/uploads/:id` (`GetUploadResponse`),
  `DELETE /api/uploads/:id` (`DeleteUploadResponse`), `Upload`, `UPLOAD_STATUSES`, and
  `UPLOAD_PENDING_STATUSES`.
- The incognito routes: `IncognitoSession`, `IncognitoSessionResponse`, and
  `IncognitoAskRequest`; the session's uploads reuse `CreateUploadResponse`.
- `RetrievalSource` `incognito` and the `agent.incognito.*` values of `StreamPhase`.
- `CapabilitiesResponse.uploads` (`UploadsCapability`, `UploadAutoTarget`) and
  `CapabilitiesResponse.incognito` (`IncognitoCapability`).
- `IndexStatus.uploadsFolder`.

`AskRequest` does not change.

The error codes come with the routes, together with the web app's texts for each of them, because
the web app's catalog test requires a text for every code in `API_ERROR_CODES`. Proposed codes:

| Code | Status | When |
|---|---|---|
| `upload_not_found` | 404 | Unknown upload id, or an upload of another user |
| `upload_target_forbidden` | 403 | `/api/uploads` for a user who is not an administrator |
| `upload_target_unavailable` | 503 | No writable documents folder |
| `upload_changed` | 409 | The file in the documents folder no longer has the uploaded content, so it is not deleted |
| `upload_file_too_small` | 422 | The file is below the agent's `parsers.min_file_size_bytes`, so the index run would skip it; nothing is written |
| `project_inbox_rename_refused` | 409 | A rename of the personal inbox |
| `incognito_disabled` | 404 | Any incognito route while `incognito.enabled` is false |
| `incognito_session_not_found` | 404 | Unknown or ended session, or a session of another user |
| `incognito_session_limit_reached` | 503 | The gateway already holds `incognito.maxSessions` sessions |
| `incognito_session_starting` | 409 | A session start of the same user is still on its way (#409) |
| `incognito_storage_limit_reached` | 409 | The upload would take the session above `incognito.maxBytes` |

The file checks reuse the `project_file_*`, `project_type_not_allowed`, and
`project_content_mismatch` codes.

### Configuration

| Key | Read by | Default | Meaning |
|---|---|---|---|
| `uploads.subfolder` | Filesystem agent | `Polder uploads` | Folder under the first root that uploads go to |
| `incognito.enabled` | Gateway (`polder.yaml`) | `true` | Offer incognito sessions |
| `incognito.idleMinutes` | Gateway | `30` | Minutes without a question or upload before a session ends |
| `incognito.maxBytes` | Gateway | 100 MiB | Most bytes of files one session holds |
| `incognito.maxSessions` | Gateway | `20` | Most sessions open at once, across all users |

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
- **Questions to other systems.** An incognito question searches the shared sources, and the
  Confluence and Jira agents forward it to the upstream search API of those servers. What that
  server logs or keeps is outside Polder.
- **The user's own copy.** The file the user picked stays on their computer, and the browser keeps
  its own history and downloads.
- **Backups.** A backup of the data directory (Time Machine, Windows File History, a server backup)
  can copy session files while a session is open.
- **Synced folders.** When the documents folder is in OneDrive, iCloud Drive, Dropbox, or a similar
  folder, an upload to it leaves the machine through that service. The same holds for session
  files when Polder's data directory is in such a folder. The confirmation names the documents
  folder; Polder does not detect sync clients.

## Consequences

- Administrators can add a file for everyone without leaving the chat, and the file takes the
  same path as one copied into the folder by hand.
- The filesystem agent gains its first write path into a user folder. Name generation, the root
  check, and exclusive creation need tests for Windows names and a security review before release.
- Users who are not administrators always have a private place to upload to, with no new storage
  model, even when they have reached their project limit.
- An incognito session costs memory in the gateway and disk in the agent while it is open. Both are
  bounded by `incognito.maxBytes`, `incognito.maxSessions`, and the idle timeout.
- A gateway restart ends every incognito session. A user loses an open incognito conversation; that
  is the promise, not a defect.
- Incognito questions and files have routes of their own, so a web app that is newer than its
  gateway gets a 404 instead of a stored thread. The web app also offers incognito only while
  `capabilities.incognito.available` is true.
- Uploads and incognito are off whenever projects are off.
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
- **An `AskRequest` field plus a capability gate.** An `incognitoSessionId` on `AskRequest`, sent
  only while the capability says incognito is available. Rejected: a gateway that predates the
  field ignores it, as `parseAskRequest` ignores every unknown field, and would store the question
  as a normal thread. A capability is a hint that a stale or mismatched gateway can contradict; a
  separate route fails closed.
- **One `/api/uploads` route for every target.** Rejected: the personal inbox is a project and
  already has the project route, and an incognito file belongs to its session's routes, where the
  whole controller is `no-store` and never touches the database. A shared route would need a
  target parameter and per-target rules in one place.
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
   files. It takes no source selection.
4. The idle timeout is 30 minutes, configurable with `incognito.idleMinutes`.
5. Incognito is on by default (`incognito.enabled: true`), one session holds at most 100 MiB
   (`incognito.maxBytes`), and the gateway holds at most 20 sessions at once
   (`incognito.maxSessions`).
6. An administrator whose documents folder cannot be written gets `autoTarget: null`, not the
   personal inbox, as #251 says.
7. The web app sends a heartbeat every 30 seconds, and a session ends after 3 minutes without one.
   The grace allows for browsers that slow timers in background tabs.
8. An upload into the documents folder is never compared with the folder's existing files by
   content; only the name is checked.
9. A user has at most one incognito session open; starting another ends the first.
10. Uploads and incognito are available only while projects are, and use the project upload
    limits.
11. The personal inbox does not count toward the project limit, cannot be renamed, and can be
    deleted.
