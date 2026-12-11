# 0024. Files in a saved conversation

- **Status:** Accepted
- **Date:** 2026-12-11

## Context

In a normal chat (not incognito), the composer's **+** menu offered "Use in this chat only (not
saved)". It and a dropped PDF attached the file to the document tools. Pressing Enter opened the
tool picker and dropped the typed question. The file was not part of the conversation, so later
questions did not see it either
([#413](https://github.com/polder-ai/polder/issues/413)). The label was renamed in
[#256](https://github.com/polder-ai/polder/issues/256); the behavior never followed.

The expected behavior is simple: add a file, type a question, press Enter, and get an answer from
the file. Later questions in the same chat still search it, also after a reload or a restart.

The pieces already exist, and none of them fits as it is.

- **Projects** ([ADR 0017](0017-projects.md)) store, index, search, and delete private documents.
  They are named collections that the user creates and picks. A file for one chat should not
  clutter that list.
- **Incognito sessions** ([ADR 0020](0020-upload-targets-and-incognito-sessions.md)) keep files
  for one conversation. They are wiped when Polder restarts, by design, and the conversation is
  never stored. A saved chat needs the opposite.
- **The document tools** are stateless: they take a file, return a result, and keep nothing.
- **The ask parser ignores fields it does not know** (`parseAskRequest`, see ADR 0020). A field
  added to `AskRequest` is silently lost on a gateway that predates it, and the question would then
  go out without the file.

## Decision

A file added to a normal chat is stored as a **project bound to that chat**. It reuses everything
ADR 0017 built and adds only the binding, the lifetime, and one more source in the search.

**Storage**

- **One hidden project per chat.** The gateway's `projects` table gets a nullable `thread_id`. A
  partial unique index on it allows at most one such project per chat.
- **Hidden.** A chat project is left out of the project list and the **Answer from** picker. The
  user reaches its files only through the chat. The server enforces this: a chat project cannot be
  used as `projectId`, renamed, or deleted as a project (404).
- **Limits.** A chat project does not count toward `projects.maxProjectsPerUser`, so a user at the
  limit can still add a file to a chat. Its files count toward `projects.maxBytesPerUser`, and
  they obey `projects.maxFileSizeMb`, `projects.allowedExtensions`, and
  `projects.maxDocumentsPerProject`.
- **The same machinery.** Upload checks (size, allow-list, magic bytes), storage in the filesystem
  agent, indexing, search, and deletion are those of ADR 0017. The project belongs to the owner of
  the chat.
- **The same lifetime as the chat.** The files live exactly as long as the chat does.

**Deleting**

- **Deleting a chat** deletes its files at the filesystem agent first. When the agent cannot be
  reached (503 `project_agent_unavailable`) or fails (502 `project_agent_error`, for example a
  locked folder on Windows), the delete fails and nothing is deleted, as for a project in ADR 0017.
  While `projects.enabled` is false the chat is deleted anyway, and the sweep removes its files.
- **Pruning** beyond `threads.lastN` deletes the files of the pruned chats too. Pruning is
  automatic and must not fail a request, so it is best effort: a file that cannot be deleted is
  left for the sweep.
- **A sweep** removes chat projects whose chat is gone. It runs at gateway start and then every
  hour, whenever the filesystem agent is configured, also with projects off. Until it runs, the
  files of a deleted chat do not count toward `projects.maxBytesPerUser`.

**Asking**

- **A new source, `conversation`.** A question in a chat that has files searches those files, in
  addition to the sources it would search anyway. This holds when the user has also selected a
  project. The chat's own files are always added to the search, whatever else it covers.
- **Rerank orders these hits but never cuts them.** The user added the file to this chat to ask
  about it. A shared source with a higher score must not push it out of the answer.
- **`AskRequest` does not change.** `threadId` already names the chat, so the gateway finds the
  chat's files from it. A gateway that predates this change simply never searches them.

**Contracts**

All additive, in `packages/shared-types/src/index.ts`:

- `RetrievalSource` gains `conversation`.
- `StreamPhase` gains the `agent.conversation.*` values, next to the agent phases.
- Two routes: `GET /api/projects/conversations/:threadId` (the chat's project and its documents,
  with their status) and `POST /api/projects/conversations/:threadId` (finds or creates the chat's
  project). Files then go through `POST /api/projects/:pid/documents`, as for any project.

**The web app**

- **The menu.** The first entry in the **+** menu is "Add to this chat (only you)". The document
  tools become "Analyze a PDF (not saved)". That entry opens the tool picker as soon as the tool
  list has loaded, so no typed question is dropped. Without projects, a dropped file goes to
  analysis; without the `documents` feature, a drop is ignored.
- **Enter while the file is still being read** shows the question with "Reading the file…" and
  sends it when the file is ready. When the file fails, or the user chooses Stop, the question
  returns to the composer.
- **Attaching in an empty chat** creates the thread first, because the file needs a chat to belong
  to. The thread is titled "New chat" in the user's language until the first question.
- **Incognito does not change.** It keeps its own routes and its own files (ADR 0020).

## Consequences

- A user can ask about a file in a normal chat, and later questions in that chat still see it,
  also after a reload or restart.
- The change adds no new listener, process, or outbound call. The file stays on the machine and
  goes only to the local filesystem agent over loopback.
- The files stay on disk under the agent's projects folder until the chat is deleted. A backup of
  the data directory includes them. "Only you" means other users cannot read them through Polder;
  it does not mean the files are removed when the browser closes.
- The text extracted from a file is stored in the gateway's messages database with the snippets of
  the answers. Removing the file purges those snippets. The text of an answer stays, and it may
  quote the file.
- Text in a chat file reaches every later question in that chat, like any document, so a file can
  carry instructions meant for the model.
- Rolling back below this version (migration down) drops the `thread_id` column. Each chat project
  then stays as an ordinary project named "Chat files" and is no longer deleted with its chat.
- Automatic pruning now deletes files as well as messages. A user with `threads.lastN` chats who
  starts a new one loses the files of the oldest chat.
- Chat projects add rows and disk that no list shows. They count toward `projects.maxBytesPerUser`,
  so the limit still bounds what one user stores.
- Deleting a chat that has files depends on the filesystem agent. While the agent is down or
  failing, such a chat cannot be deleted, unless projects are off.

## Alternatives considered

- **An incognito session keyed by chat id.** Rejected: incognito files are wiped when Polder
  restarts, on purpose (ADR 0020). A saved chat must keep its files.
- **The personal inbox.** Rejected: the inbox is one project for all of a user's chats, so a file
  added in one chat would answer questions in every other.
- **An automatically selected visible project.** Rejected: it fills the project list with one
  entry per chat, and the project outlives the chat.
- **A new attachments table.** Rejected: it duplicates the upload checks, the storage, the search,
  and the deletion that projects already have.
- **A new field on `AskRequest`.** Rejected: an older gateway ignores the field without an error
  and answers without the file.
- **Waiting for indexing inside the stream.** Rejected: it holds the connection open for as long
  as indexing takes and needs a new stream phase. The web app waits instead, and sends the
  question when the file is ready.
