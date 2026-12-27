# Incognito sessions

An incognito session keeps a conversation and the files added to it apart from everything else in
Polder. Its questions and files are **deleted from Polder** when the session ends. Nothing in it is
saved as a conversation, and nothing is added to the shared documents or to a project. The design
is in [ADR 0020](adr/0020-upload-targets-and-incognito-sessions.md).

## In the chat

When incognito chats are available to you, the chat header has an **Incognito chat** button
(**Incognitogesprek** in Dutch). On a narrow screen, open the conversation list and choose
**New incognito chat**. It always starts a new, empty conversation.

While it is on:

- a strip under the header says the chat is not saved, with **Leave**;
- the question box has a dashed border and the placeholder "Ask privately…";
- the page title starts with "Incognito";
- files you add from the **+** menu go to this incognito chat only; PDF analysis, shared
  documents, projects, and calculations are off;
- the chat does not appear in the conversation list, and nothing of it is kept in the browser's
  storage or the address bar.

Leaving a chat that holds a question or a file asks first: the button, **Leave**, a conversation
or **New chat** in the list, or another page. When the session has already ended (idle time, a
restart), the chat says so and its questions and files are gone from Polder.

## When a session ends

A session ends, and Polder deletes its questions, answers, and files, when:

- the user leaves it, or closes the tab (the web app tells the gateway when the page goes away);
- no heartbeat arrives for `incognito.heartbeatGraceSeconds` (a crashed browser, a closed laptop);
- no question or file arrives for `incognito.idleMinutes`;
- the user starts another incognito session (one per user);
- the gateway or the filesystem agent stops or restarts. Both delete every session when they
  start, so a crash leaves nothing behind either.

## What stays where

- **The conversation** lives only in the gateway's memory. No row goes to its database, and the
  server tells the browser not to cache any answer (`Cache-Control: no-store`).
- **The files** live in the filesystem agent's `projects.ephemeral_dir`, one folder per session,
  until the session ends. The agent's own temporary files for them go in that folder too. Its
  built-in readers always read them, also when
  [LibreOffice](operations/settings.md#older-office-files-an-installed-libreoffice) is switched on.
- **A question** searches the shared sources the user may read, read-only, plus the session's own
  files. When the user picks the session's files for a question, no shared source is searched. That
  is the only pick in an incognito session; without files in the session, Polder refuses it.
- **The logs** carry session ids, sizes, and checksums, never a question or a file name.

## What Polder cannot promise

Polder deletes what it stored. It cannot promise more:

- On an SSD, a deleted file can stay readable on the disk until the drive reuses its blocks.
  Full-disk encryption (BitLocker, FileVault, LUKS) is the protection that works.
- The operating system can write memory to swap or a hibernation file.
- The Confluence and Jira agents forward a question to their servers' search; what those servers
  log is outside Polder.
- The user's own copy of a file, and the browser's history, stay on their computer.
- A backup of the data folder, or a sync service such as OneDrive or iCloud Drive that holds it,
  can copy session files while a session is open.

## Settings

These defaults come from `incognito:` in `polder.example.yaml`. Change them in your `polder.yaml`,
then restart Polder. Incognito sessions use the upload checks and limits of
[projects](projects.md#limits), so `projects.enabled: false` turns them off too.

| Key | Default | Meaning |
|---|---|---|
| `incognito.enabled` | `true` | Offer incognito sessions. Off answers every `/api/incognito` route with 404. |
| `incognito.idleMinutes` | `30` | Minutes without a question or file before a session ends |
| `incognito.maxBytes` | `104857600` (100 MiB) | Total size of the files in one session |
| `incognito.maxSessions` | `20` | Sessions open at once, across all users |
| `incognito.heartbeatSeconds` | `30` | How often the web app reports that a session is still open |
| `incognito.heartbeatGraceSeconds` | `180` | A session without a heartbeat for this long ends; at least twice `heartbeatSeconds` |

The filesystem agent keeps the files under `projects.ephemeral_dir` (default `data/ephemeral`, next
to the projects folder). It empties that folder every time it starts, and refuses sessions when the
folder is a link to another place. It only ever empties a folder it created itself: it writes a
marker file, `.polder-ephemeral`, into a new or empty folder, and refuses a folder that holds other
files without that marker (nothing is deleted). The setting may not point at or contain the data
folder root, the agent's database, a log folder, the projects, media, uploads, or index folder, or a
source folder. When a file cannot be deleted yet (on Windows, a file that another program holds
open), the agent says so and the gateway retries until the files are gone. See the
[agent README](https://github.com/polder-ai/polder/blob/main/agents/filesystem/README.md#incognito-sessions).
