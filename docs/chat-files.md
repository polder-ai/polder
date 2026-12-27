# Files in a chat: ask about a file you add

You can add a file to a normal chat and ask questions about it. The file stays with that chat, so
later questions in the same chat still search it, also after you reload the page or restart
Polder. Nothing leaves your machine: Polder reads, indexes, and searches the file locally. The
design is in [ADR 0024](adr/0024-files-in-a-saved-conversation.md).

Use a chat file for a document that matters to one conversation. For a document you want to ask
about in many chats, use a [project](projects.md). For a conversation that Polder must not save,
use an [incognito session](incognito.md).

## Before you start

Chat files are built on [projects](projects.md), so they need what projects need:

- `projects.enabled` is not `false` in your `polder.yaml`.
- The filesystem agent runs and has its projects token. See
  [Before you start](projects.md#before-you-start) on the projects page.
- With role-based access on (`access.enabled`), your role has the `documents` feature.

Without projects (off, or the filesystem agent not available), the **+** menu has no **Add to this
chat (only you)** entry, and a dropped file goes to PDF analysis instead (see
[Analyze a PDF](#analyze-a-pdf-instead)). Without the `documents` feature there is nothing to
attach: the **+** menu offers neither entry, and a dropped file is ignored.

## Add a file

1. Open a chat. It must be a normal chat, not an [incognito](incognito.md) one.
2. Open the **+** menu and choose **Add to this chat (only you)**, or drag a file onto the chat.
   The menu hint says "Kept with this chat until the chat is deleted". The drop area says "Drop a
   file to keep it with this chat until the chat is deleted".
3. Wait until the file shows **Ready to ask**. Polder first shows **Reading…** and **Indexing…**.
4. Type your question and press Enter.

The answer cites the file. A citation shows the file's name and the excerpt, with the source
"This chat". It has no file path and no download link.

The file types, the size limit, and the checks are those of project uploads. See
[Add documents](projects.md#add-documents) for the list of types and the messages Polder shows for
a refused file. Two cases work as they do in a project:

- A file with the same content as one already in the chat adds nothing and says "Already in this
  chat".
- A file with the same name as one in the chat, but different content, asks whether to replace the
  old file (suggested) or keep both.

A new chat that gets a file appears in the conversation list as "New chat" until you ask the first
question. The chat then takes that question as its title. The "New chat" title is in the language
of the web app.

### Press Enter before the file is ready

You do not have to wait. Press Enter while Polder still reads the file, and the question appears in
the chat with "Reading the file…". Polder sends it as soon as the file is ready.

If Polder cannot read the file, it does not send the question. The question returns to the
question box, so you can fix the file and send it again. The same happens when you choose Stop
while the question waits for the file.

## Ask a question

Every question in the chat searches the chat's files, in addition to the sources it would search
anyway, unless you [pick sources](#search-only-the-sources-you-pick) for it. This also holds when
you have chosen a project under "Answer from": the answer then comes from that project and from the
chat's files.

Rerank orders the passages from the chat's files but never drops them. A passage from a shared
source with a higher score cannot push your file out of the answer. As with every answer, check
what matters: a small local model can be wrong. See
[Known issues](known-issues.md#answers-and-sources).

### Search only the sources you pick

A question can name the sources to search. Polder then searches those and nothing else. To ask only
about the files of this chat:

1. Type `@` at the start of your question. A menu opens above the question box.
2. Choose **@chat-files** with the arrow keys and Enter, or click it. It appears as a chip in the
   question box.
3. Type your question and press Enter.

You can also type `@chat-files` in front of the question yourself, without the menu.

- With only the chat's files picked, no shared source is searched.
- With another source picked, the chat's files are left out, unless you pick them too.

Polder refuses a pick that it cannot search, and never searches other sources instead. In a chat
without files it says that there is nothing to search. A source that your role does not grant is
refused too. The refused question is not stored in the chat: it returns to the question box with
its chips.

A pick cannot be combined with a project under "Answer from". Choose "All sources" there first.

[Pick sources and start actions](chat-commands.md) describes the other sources, the `/` actions,
and how to keep a pick for the whole chat.

For scripts, the pick is the field `picks` of `POST /api/chat/stream`, and the chat's files are
`conversation`. `GET /api/commands` lists what you can pick. See
[ADR 0030](adr/0030-chat-commands.md) for the names and the error codes.

## Analyze a PDF instead

The **+** menu has a second entry, **Analyze a PDF (not saved)**. It uses the document tools: they
read the PDF for one job, such as showing its details, and keep nothing. Choosing it opens the tool
picker as soon as the tool list has loaded, so no typed question is dropped.

When projects are off or unavailable, a dropped file goes to this entry too. When they are
available, a dropped file is added to the chat.

An incognito chat has its own menu and is not affected by any of this.

## Remove a file

Remove the file's chip in the question box to delete the file. Polder asks no confirmation. It
deletes the stored file, its text, and its index. It also purges the file's snippets (the sources
of the answers) from the answers Polder stored for the chat. The text of an answer stays, and it
may quote the file.

If the delete fails, the chip comes back and says that removing the file did not work. Try again
when the filesystem agent runs.

## How long a file stays

A chat file lives exactly as long as its chat.

| What happens | What happens to the files |
|---|---|
| You reload the page, or restart Polder | Nothing. They stay with the chat. |
| You remove the chip | Polder deletes that file. |
| You delete the chat | Polder deletes the chat's files first, then the chat. |
| The files of the chat cannot be deleted when you delete the chat | The API answers 503 `project_agent_unavailable` (the agent cannot be reached) or 502 `project_agent_error` (the agent failed, for example because a folder is locked on Windows). Nothing is deleted, not the files and not the chat. The web app shows "The files of this chat could not be deleted. Try again later." and keeps the chat on screen. |
| You delete the chat while `projects.enabled` is `false` | The chat is deleted anyway. The sweep removes its files later. |
| You start a chat beyond `threads.lastN` | Polder deletes your oldest chats with their files. |

Polder keeps your newest `threads.lastN` chats (20 by default). A user who starts one more loses
the oldest chat, and with it that chat's files. Polder prunes in the background and never fails a
request for it. When a pruned file cannot be deleted at once, a sweep removes it later. The sweep
runs when the gateway starts and then every hour, whenever the filesystem agent is configured,
also with projects off. It deletes every chat file whose chat is gone. Until then, such files do
not count toward `projects.maxBytesPerUser`.

## Limits

Chat files follow the limits of [projects](projects.md#limits), with one exception.

| Limit | Applies to chat files? |
|---|---|
| `projects.maxProjectsPerUser` | No. A user at the limit can still add a file to a chat. |
| `projects.maxBytesPerUser` | Yes. Chat files count toward your total storage. |
| `projects.maxFileSizeMb` (or the value saved under **Administration > Settings**) | Yes |
| `projects.allowedExtensions` | Yes |
| `projects.maxDocumentsPerProject` | Yes, for the files of one chat |
| `projects.maxUploadMemoryMb` | Yes. It is shared by the uploads of projects, chat files, incognito chats and document analysis, and one user (without sign-in: one client address) may hold at most half of it; an upload that does not fit gets 503 `upload_busy`. The administrator's logo upload is not counted. |
| `projects.uploadTimeoutMs` | Yes |

## What stays where

- **The files** are stored on disk in the filesystem agent's projects folder, in a folder of their
  own, until the chat is deleted. A backup of the data directory, or a sync service such as
  OneDrive or iCloud Drive that holds it, includes them. See
  [What lives where](what-lives-where.md#projects).
- **The extracted text** is stored in the gateway's messages database (`threads.db`), as the
  snippets of the answers. Removing the file purges those snippets.
- **Only you** can ask about the file through Polder. Other users cannot open it. This does not
  mean Polder removes the file when you close the browser: it stays until you delete it or the chat.
- **The logs** carry ids, sizes, the file extension, and a SHA-256 hash of the content. They never
  carry a question, a file name, or the text of a file.
- **A chat's project belongs to the chat.** It cannot be chosen under "Answer from", renamed, or
  deleted as a project: the project routes answer 404 for it.
- **The files are not encrypted.** Anyone who can read the data directory can read them. Keep it
  private to your operating system account.

## Good to know

- Text in a chat file reaches every later question in that chat, like the text of any document.
  A file can hold instructions meant for the model. Add files you trust.
- Rolling back to a version without chat files (the database migration goes down) keeps the files
  and turns each chat's project into an ordinary project named "Chat files". It is then in your
  project list and is no longer deleted with its chat. Delete it yourself when you no longer need
  it.

## Not the same as

| You want | Use |
|---|---|
| A file for this chat, kept after a reload | This page |
| A file for many chats, with a name you choose | [A project](projects.md) |
| A file with no trace, gone when you leave | [An incognito session](incognito.md) |
| A file everyone can ask about | [The shared documents](shared-uploads.md) |
| A one-off look at a PDF, nothing kept | [Analyze a PDF](#analyze-a-pdf-instead) |
