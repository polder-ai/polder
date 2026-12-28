# Projects: ask about your own documents

A project is a private, named collection of documents that you upload. When you pick a project in
the chat, Polder answers from that project's documents only, and the answer cites them. Nothing
leaves your machine: Polder reads, indexes, and searches the files locally.

Use a project for a contract, a report, or a folder of notes that does not belong on the shared
file share. The [first-answer tutorial](first-answer.md) covers the shared sources.

## Who can see a project

A project is private to the person who created it.

- With sign-in on, the project belongs to your account. Other users cannot open it, and a
  request for it answers "not found".
- Without sign-in (single-user mode), the project belongs to this browser, the same way your chat
  threads do. If you clear the browser's cookies or switch browsers, you lose access to the
  project. Sign-in avoids this. See [Settings and the admin token](operations/settings.md) for
  single-user mode.
- The files, the text Polder extracts from them, and the search index sit unencrypted on the
  machine that runs Polder (see [What lives where](what-lives-where.md#projects)). Anyone who
  can read that folder can read them. Keep the data directory private to your operating system
  account.

## Before you start

You need Polder running, and projects have to be available to you. The folder icon in the chat
header, which opens the projects page, appears only when they are. If it is missing:

- `projects.enabled` is `false` in your `polder.yaml`.
- Role-based access is on (`access.enabled`) and your role lacks the documents feature.
- The filesystem agent is not running, or it has no projects token. Start Polder with
  `uv run polder start` so [run-all](operations/run-all.md#the-projects-token) sets the token
  for you. Without the token the agent answers every projects request with 503.

## Create a project

1. Open the projects page with the folder icon in the chat header.
2. Type a name under "Name of the new project" and choose "Create project".

A name has 1 to 80 characters and no control characters. Names need not be unique. You can
rename a project later.

## Add documents

Open the project, then drag files onto the page or choose "Choose files".

| Allowed type | Notes |
|---|---|
| `pdf` | Text is read directly. A PDF without any text is read as a scan, see [Scanned PDFs](#scanned-pdfs). |
| `docx`, `xlsx` | Word and Excel files in the current format. |
| `doc`, `xls` | Word 97 and newer, and Excel 5.0 and newer. Polder reads text and numbers only: no images, and for a `.doc` only the main body (no headers, footers, footnotes, comments, or text boxes). It never runs LibreOffice on an upload. A password-protected file, Word 6.0/95 and older, and Excel 4.0 and older end as failed. |
| `txt`, `md`, `html` | Must be UTF-8 (a byte-order mark is fine). See [Known issues](known-issues.md#projects). |

The default size limit is 25 MB per file. An administrator can change it under **Administration >
Settings** (see [The largest file](#the-largest-file)). The page shows the limits that apply on
your server. Archives and other file types are refused.

Polder checks each file before it stores it. It looks at the extension and at the first bytes of
the content, so a renamed file does not get through. A refused file shows one of these messages:

| Message | Meaning |
|---|---|
| This file type is not allowed | The extension is not in the allowed list |
| The content of the file does not match its file type | For example a `.pdf` that is not a PDF, a text file that is not UTF-8, or a `.doc` that is really a `.docx` (a `.doc` must be a Word file and an `.xls` an Excel file in the older format) |
| The file is too large | The file is above the size limit. An administrator can raise it, see [The largest file](#the-largest-file). |
| The file is empty or missing | There was nothing to upload |
| You have reached the maximum number of projects | See [Limits](#limits) |
| This project holds the maximum number of documents | See [Limits](#limits) |
| Your projects have reached the storage limit | See [Limits](#limits) |
| The document service for projects cannot be reached | The filesystem agent is down. Nothing was changed. Try again later. |

### A file that is already in the project

Polder compares each upload with the documents of the same project, never with other projects
or with other users' documents. It compares the content (a SHA-256 hash), not the file's date,
which copying a file can keep or change.

| The upload has | Polder does |
|---|---|
| The same content as a document in the project, under any name | Adds nothing, and says that the file is already there and when it was added |
| The same content as a document whose status is **Failed** | Adds it, and deletes the failed document, so a failed file can simply be uploaded again |
| The name of a document in the project, with different content | Asks whether to replace the old document (suggested) or keep both. With several documents of that name, it says how many. |
| Anything else | Adds it |

**Replace** stores the new file first, then deletes the documents the question was about, as
[Delete a document](#delete-documents-and-projects) does. From then on answers come from the new
version only. If the filesystem agent cannot delete an old document, it stays in the list, the
page says so, and you can delete it yourself. **Keep both** adds the file next to the old
document. **Cancel** adds nothing.

Replace checks the [limits](#limits) as if the old documents were already gone. If none of them
can be deleted and the project or your storage is then over a limit, the new file is removed
again and the page shows the limit message. If some were deleted and another stayed, the new
file stays too, so a replace never leaves you with less than you had. The same holds when Polder
cannot tell whether an old document was deleted, for example when the filesystem agent did not
answer in time and its document list cannot be read either. The project can then hold more
documents than `projects.maxDocumentsPerProject`, or your storage can be over
`projects.maxBytesPerUser`: delete the old document that stayed before you add more.

Two names count as the same when they differ only in upper and lower case or in how the
characters are encoded (Unicode NFKC, so an accented letter typed as one character or as a letter
plus an accent, a ligature such as `ﬁ`, and full-width letters all match their plain forms).
Some differences remain:

- Polder keeps at most the first 255 characters of a file name. Two long names that differ only
  after that are the same name to Polder.
- Characters that Polder removes from names (control characters and text-direction overrides)
  do not count.
- Names that only look alike, such as a Latin `a` and a Cyrillic `а`, are different names.

For API clients: `POST /api/projects/{id}/documents` without `onNameConflict` answers a name
conflict with 409 `project_document_name_conflict`, whose `conflictingDocumentIds` lists the
documents of that name. Send the file again with `onNameConflict=keep`, or with
`onNameConflict=replace&replaceIds=<id>,<id>` to delete exactly those documents. Without
`replaceIds`, replace deletes every document of that name. An upload whose content is already
there answers 200 with `outcome: "duplicate"`.

Documents that were added twice before this check existed stay until you delete one of them.

### Status of a document

A stored file is read and indexed in the background. The page shows the
status of each document and refreshes it until nothing is pending. You can ask questions as
soon as a document is ready.

| Status | Meaning |
|---|---|
| Waiting (`queued`) | Stored, waiting for its turn |
| Reading (`parsing`) | Polder extracts the text. A scan takes longer |
| Indexing (`indexing`) | Polder embeds the text with the local embedding server |
| Ready (`ready`) | You can search it |
| Failed (`failed`) | It will not become searchable. The page shows the reason. |

If Polder stops while it reads or indexes a document, it queues that document again when the
filesystem agent starts.

### Why a document failed

| Reason on the page | What to do |
|---|---|
| Scanned document: text recognition (OCR) is off or not available here | The PDF holds pages as pictures and no text. Add a version of the file that has real text, or have an administrator turn on OCR and add the file again. See [Scanned PDFs](#scanned-pdfs). |
| No text could be found in this file | The file has no readable text, for example because it is empty. See [Scanned PDFs](#scanned-pdfs). |
| The content of this file does not match its file type | The file is not what its extension says. Convert it and upload it again. |
| The content of this file is too large to process | The file passed the upload limit, but what is inside is too big, for example a DOCX or XLSX that unpacks to a huge size, or an image with too many pixels. Split or shrink it. |
| The file could not be read | It may be damaged or protected with a password. Remove the password and upload it again. A `.doc` or `.xls` in Word 6.0/95 or Excel 4.0 format ends here too: save it in a newer format first. |
| The text was read but could not be indexed | Usually the local embedding server is not running. Start Polder, delete the document, and add it again. |
| The stored file is missing on the server | The agent's data was restored or cleaned without the file. Delete the document and add it again. |

### Scanned PDFs

Polder reads scans with OCR (text recognition). The release bundle has all it needs for Dutch and
English, and nothing is downloaded. What it reads:

- **A PDF without any text:** the first 10 pages (`parsers.ocr.max_pages` in the filesystem agent's
  `config.yaml`).
- **Scanned pages in a PDF that also has text:** pages with hardly any text of which a picture fills at
  least half, at most as many as above. A smaller picture on a page with text is not read.
- **Pictures in a Word or Excel file** (`docx`, `xlsx`).

OCR makes mistakes, above all in poor scans, and a table in a scan becomes plain lines. Check a
figure against the document.

Reading scans takes longer. An administrator can turn it off and on under **Administration >
Settings > Read scanned documents (OCR)** ([Settings](operations/settings.md#scanned-documents-ocr)).
While it is off, a PDF with pictures and no text ends as failed with "Scanned document: text
recognition (OCR) is off or not available here". Polder does not read project files again when OCR is
turned on: add the file again, and it replaces the failed one.

A PDF with no text and no pictures, any other file without text, and a scan in which OCR finds no
text end as failed with "No text could be found in this file".

A source checkout needs two things for OCR on the machine that runs the filesystem agent:

- The Tesseract program, on `PATH`, with the data of the languages you need
  (`parsers.ocr.languages` in the agent's `config.yaml`, `eng` and `nld` by default).
- The `ocr` extra of the filesystem agent ([Deployment](deployment.md#1-bootstrap)).

A Word file with a scan under a letterhead that was added with 0.1.0 may hold only the letterhead
and the first words of the scan. Polder does not read project files again after an update: remove
the file and add it again.

## Ask a question

1. Open the chat.
2. In the composer, choose your project under "Answer from". The default is "All sources".
3. Ask your question.

The answer comes only from that project's documents, with citations. Polder does not search the
other sources while a project is selected, and a project cannot be combined with them yet. A
citation shows the document's name and the excerpt. It shows no file path and no download link.

### How many documents an answer uses

A question about a whole project, such as "what is the average price over the year?", needs a
passage from every document. Polder therefore takes the best passage of each document first, and
only then a second passage of any document. It takes up to `projects.maxSources` passages (16 by
default), and the fusion service shares the model's context among them
(`fusion.contextBudgetTokens`), so each passage gets a shorter excerpt when there are many. An
excerpt is never shorter than `fusion.minTokenBudgetPerSource` (200 tokens, about 600 characters
of text, by default). When the context cannot give every passage that much, the model gets only
the best-ranked passages, and the source list shows only those.

When the answer used fewer documents than the project holds, it ends with a sentence such as
"This answer uses 8 of the 13 documents in this project." It counts the documents the model
actually read. Documents that are still being read or that failed count in that total too.

For a question about a larger project, raise `projects.maxSources` (at most 50). How many passages
the model can read depends on its context. With the default of 8192 tokens, about 20 passages fit.
The system profiles for Macs with 32 GB or more run the model with 16384 tokens and raise
`fusion.contextBudgetTokens` to 12800 to match, which fits about 45 to 50 passages. A long
previous answer in the chat leaves room for fewer. On such a profile
the value from the profile applies, not the one in `polder.yaml`. Set
`POLDER_FUSION_CONTEXT_BUDGET_TOKENS` to override it.

The same profiles also raise the answer's length limit (`fusion.maxTokens`) from 1024 to 1536
tokens, so a list over many documents runs half as long again before the note that the answer was
cut off. The profile's value wins over `polder.yaml` here too, and `POLDER_FUSION_MAX_TOKENS`
overrides it. The limit and the budget together must leave an eighth of the context free: raise
the limit only together with a lower budget.

Under "All sources", Polder keeps only the best passages of all sources together
(`rerank.topKAfterRerank`, 5 by default). Each agent is asked for more hits than that
(`agents.<id>.topK`, 10 by default), so rerank has a document to leave out. When that leaves out
documents the search found, the answer ends with a sentence such as "This answer uses the 5
best-matching documents; more documents were found." How many documents match in all is not known
there, so a count, a total, or a maximum in such an answer can be incomplete. Ask it in a project
instead, or use a
[calculation](#calculations).

As with every answer, check what matters: a small local model can be wrong, and it can answer
without a citation. See [Known issues](known-issues.md#answers-and-sources).

## Calculations

A question such as "what is the average price of item X over all periods?" needs every value, and
arithmetic that is exactly right. An ordinary answer cannot promise either, so a project has
calculations: Polder reads the value from every document and computes the figures in code.

Calculations are a first version, and a result can be incomplete: not every layout can be read yet.
Polder reads a PDF table only when it is certain which column each figure belongs to, and it finds no
tables in a scan. A selection of periods relies on the periods and dates in the document names. Check
the figures against the sources.

1. In the composer, choose your project under "Answer from".
2. Open the "+" menu and choose **Calculate**. A "Calculate" label appears in the box. Without a
   selected project the item is unavailable.
3. Ask your question, for example "What is the average price of Example grain A?" or "How much did
   it rise from the first period to the last?" Name the figure you mean ("the average *price* of
   Example grain A"): when a document holds more than one figure for the item, such as a price per
   kg and a price per ton, Polder cannot choose one for you and asks you to name it.

While Polder reads the documents, the chat shows how far it is, such as "7 of 13 read". Stop
cancels the calculation. The label applies to one question: the next one is an ordinary question
again, unless you choose **Calculate** once more.

Polder can calculate the average, the total, the lowest and the highest value (with the
documents it is in), and the change from the first to the last period. A calculation covers every
document in the project, unless the question names some of the periods. A question that names them
all in other words, such as "over all periods" or "over de vier periodes" in a project of four
documents, covers every document; so does "from the first period to the last".

### A selection of periods

A question can limit the calculation to some periods, in English or Dutch:

| You ask | Polder uses |
|---|---|
| "in March", "in maart 2026" | the documents of that month |
| "in Q3", "in het derde kwartaal van 2026", "in 2025" | the documents of that quarter or year |
| "from March to June", "van maart t/m juni", "between March and June" | March up to and including June |
| "in March and April" | both months |
| "in the first six periods", "de laatste twee lijsten", "the latest list" | those documents, in the order of the periods |
| "except the first", "behalve de eerste twee", "except Q3" | every document but those |
| "in period 3", "periods 3-5", "week 12" | the documents with that period number in their name |

Polder tells a document's period from its name, the same way it orders them (below). The answer
says which documents the selection kept: "Calculated over the periods the question names: 3 of the
13 documents in this project". A document whose name does not tell whether it belongs, such as
`Supplier A.xlsx` for "in March", `Q1 2026.xlsx` for "in March", or `Period 3.xlsx` (no year) for
"in 2026", is left out and named with the reason, and the result is marked incomplete. When no
document is in the periods, Polder says so instead of calculating over all of them.

Polder asks you to name the periods more plainly, and calculates nothing, when it cannot read them
for sure: "van maart tot juni" (is June included? write "t/m juni"), "since the 2nd list", "the
summer", "the first half", an abbreviation such as "jan", a date such as "2026-03", or a period and
an exclusion together ("Q3 except August"). It does the same when the question counts more periods
than the project holds ("the first six periods" of four).

The order of the periods
comes from the period or date in the documents' names, such as `Price list P3.xlsx`,
`periode 03.pdf`, `week 12.docx`, `2026-01.xlsx` or `prices January 2026.pdf`. A number without
a period word (`Supplier 3`) is not a period. When the names do not give one clear order (a name
without a period, two documents with the same period, a mix such as weeks and dates, or a date
such as `03-04-2026` that could be 3 April or 4 March), Polder does not calculate the change and
says so.

Polder reads `.xlsx`, `.pdf`, `.docx`, `.txt` and `.md` documents. In an `.xlsx`, it reads the
cell itself, with its number format and currency, so an empty column or a merged header does not
shift the values; hidden sheets, rows and columns are not read. In text, Dutch notation (`0,214`,
`1.234,5`) and English notation (`0.214`, `1,234.5`) are both read; each document's other numbers
tell which one it uses. Negative amounts such as `-500`, `500-` and `(500)` are read as
negative.

The answer is in the answer language an administrator chose (in the setup wizard or under
**Administration → Settings**). While none is chosen, it is in the language of the page you ask
from, with the numbers written that way too: `0,214` on a Dutch page, `0.214` on an English one.

The answer has three parts:

- the figures, with a short explanation;
- a table with the value from each document and a citation, which shows where in the document the
  value was found;
- a line such as "Used 12 of 13 documents. Not used: period-13.xlsx (no value found)."

When some documents are not counted, a bold line directly under the figures says so: "This result
is incomplete: 1 of 13 documents is not counted (see below)." Every calculation answer, also one
without a result, ends with a short note that calculations are a first version.

Polder would rather leave a document out than count a value it is not sure of. A document is not
used, and the answer says why, when:

- no value is found in it;
- it holds more than one value that could be meant, such as the item in two rows, two columns
  for the same measure (such as "Budget price" and "Actual price"), or a second line that names
  the item;
- a number in it can be read in two ways, such as `12,345` in a document that does not show
  whether it writes Dutch or English numbers, or `- 500`, where the dash may or may not be a
  minus;
- its value has no currency (or unit) where the other documents have one;
- its column headers, the value's row, a title above them, or a note such as "All amounts
  x 1.000" say the figures are in thousands or millions ("x 1.000", "kEUR", "mln");
- its file type is not read for calculations yet (`.doc`, `.xls`, `.html`);
- it is larger than one calculation reads;
- it could not be read (for example a spreadsheet formula without a saved result), or is still
  being processed.

Polder gives no result, and says why, when:

- the question does not say clearly what to calculate;
- the documents give the values in different currencies or different units;
- no document has a value;
- the question does not name the figure ("the average of Example grain A") and the documents hold
  more than one figure for the item, such as a price per kg and a price per ton: name the figure,
  for example "the average price of Example grain A";
- the question may be about some of the periods, but Polder cannot read which (see
  [A selection of periods](#a-selection-of-periods));
- the question names periods, and no document's name puts it in them;
- only the change was asked, and the documents' names do not give the order of the periods, or
  fewer than two documents have a value;
- the project holds more documents than one calculation reads (50 by default).

How it works: the filesystem agent reads the values from the documents without a language model,
and computes the figures with exact decimals; the figures in the answer are always written by
code. The model reads only your question, to learn what to calculate. An administrator can also
let it add a short explanation after the figures (`projects.calculation.explain`, off by
default); it never sees a document or its name. Text in a document can therefore not change the
calculation. A reloaded chat shows the answer and its citations.

One calculation runs at a time: while one runs, another is refused with "Another calculation is
running". A calculation stops after 2 minutes.

Calculations are on by default. An administrator can switch them off in the filesystem agent's
configuration (`projects.calculation.enabled: false`); the **Calculate** item then does not appear.
The gateway waits up to `projects.calculateTimeoutMs` in `polder.yaml` (150000 ms by default) for a
calculation. For the reasoning, read
[ADR 0023](adr/0023-calculations-over-project-documents.md).

## Your personal inbox

A user who is not an administrator can add a file from the chat box without choosing a project
first. With no project chosen under the box, the "+" menu offers "Add to my inbox (only you)".
The file goes to your personal inbox: a project of your own that Polder creates the first time you
use it, and that only you can ask about ([ADR 0020](adr/0020-upload-targets-and-incognito-sessions.md)).

- The inbox appears in your project list as "My inbox" ("Mijn inbox" in Dutch) and works like
  any project: choose it under the box to ask about its files.
- You have one inbox. Two tabs that add a first file at the same moment use the same one.
- It does not count toward `projects.maxProjectsPerUser`, so you can still add a file when you have
  the maximum number of projects. Its files do count toward `projects.maxBytesPerUser`.
- You cannot rename it. You can delete it; the next file you add creates a new one.

## Delete documents and projects

- **Delete a document.** Choose "Delete" next to it. The document disappears from search at once,
  and Polder removes its file and its text. Answers you received earlier keep their text, but lose
  their sources from this document.
- **Delete a project.** Choose "Delete" next to the project and confirm. Polder removes the
  documents, the stored files, and the index for good. Answers you received earlier keep their
  text, but lose their sources from this project.

If the filesystem agent cannot be reached, a delete fails and nothing is half-deleted. Try again
when the agent runs. When the gateway starts, it also removes any project on the agent that the
gateway no longer knows.

A file added to a normal chat is stored as a hidden project bound to that chat. The project list
never shows it, and the project routes answer 404 if you try to use it as a project (choose it
under "Answer from", rename it, or delete it). Deleting the chat deletes its files first. If the
agent cannot be reached (503 `project_agent_unavailable`) or fails (502 `project_agent_error`),
the delete fails and nothing is deleted. See [Files in a chat](chat-files.md).

## Limits

These defaults come from `projects:` in `polder.example.yaml`. Change them in your `polder.yaml`
(a copy of that file, see [What lives where](what-lives-where.md#moving-the-models-to-another-disk)
for how the copy works), then restart Polder.

| Key | Default | Meaning |
|---|---|---|
| `projects.enabled` | `true` | Turns projects on or off. Off answers every `/api/projects` route with 404 and hides the page. |
| `projects.maxFileSizeMb` | `25` | Largest upload in megabytes, at most 100. A value saved in the web app wins, see [The largest file](#the-largest-file). |
| `projects.allowedExtensions` | `pdf, docx, xlsx, txt, md, html, doc, xls` | File types you accept. Only these eight exist; leave out the ones you do not want. |
| `projects.maxDocumentsPerProject` | `200` | Documents in one project |
| `projects.maxProjectsPerUser` | `50` | Projects per user |
| `projects.maxBytesPerUser` | `1073741824` (1 GiB) | Total size of one user's documents |
| `projects.maxUploadMemoryMb` | `256` | Megabytes that the files being uploaded right now may hold in the gateway's memory together, across all users and across projects, chat files, incognito chats and document analysis (`/api/documents/extract`). One user's uploads may hold at most half of it: with sign-in, one user is one signed-in account; without sign-in, it is one client address, and every upload from the computer itself (or through a reverse proxy on it) counts as one user. An upload that does not fit is refused with 503 `upload_busy` before it is read; try again in a moment. One upload larger than this (or than half of it, for one user) is accepted only while no other upload runs (of that user). The logo upload under **Administration** is not counted: it is small and for administrators only. |
| `projects.uploadTimeoutMs` | `120000` | Milliseconds a client has to send the whole of one upload once it was accepted into `projects.maxUploadMemoryMb`. A slower upload is cut off (the connection is closed) and its memory freed, so a slow client cannot hold its share for long. |
| `projects.timeoutMs` | `30000` | Timeout of one call to the filesystem agent |
| `projects.topK` | `8` | Passages taken from the project for each question (1 to 50) |
| `projects.maxSources` | `16` | A project with more documents than `topK` gets up to this many passages, so each document can be represented (1 to 50) |
| `projects.scoreFloor` | not set | Drops passages that score below this value |

[Files in a chat](chat-files.md) follow the same limits, except `projects.maxProjectsPerUser`: a
chat's files do not count toward it, but they do count toward `projects.maxBytesPerUser`.

The filesystem agent checks the file size and the file types again. The gateway sends it the size
limit that applies with each upload, so the agent's own `max_file_size_mb` in
`agents/filesystem/config.yaml` no longer has to match. The file types come from its own
`projects:` section (`allowed_extensions`): keep that list in line with `projects.allowedExtensions`.
See the
[agent README](https://github.com/polder-ai/polder/blob/main/agents/filesystem/README.md#projects).

### The largest file

An administrator sets the largest file under **Administration > Settings**, in the **Files**
section, or in the setup wizard's branding step. It takes a whole number of megabytes from 1 to
100, and applies from the next upload on, without a restart. Empty the field and save to go back
to `projects.maxFileSizeMb` from `polder.yaml`.

This one value is the limit everywhere a project file is checked:

- the web app, before it sends a file;
- the gateway, while the file comes in;
- the filesystem agent, which gets the value with each upload and stores nothing larger;
- the agent's indexing job and calculations. The limit that applied is stored with each file, so a
  later change does not affect files that wait for indexing. The per-type caps of the documents
  folder (`parsers.extensions.<type>.max_bytes_mb` in the agent's `config.yaml`, 20 MB for `.doc`
  and `.xls` by default) do not apply to project files. A `.docx` or `.xlsx` that unpacks to an
  extreme size is still refused.

That is also why an updated installation needs no file edits: its configuration files may still
hold the values from first setup, but the saved setting wins.

Reading a file takes much more memory than the file's size: a spreadsheet or a long PDF can need
ten times its size or more. Raise the limit only on a computer with plenty of memory. The agent's
time and memory limit per file (`parsers.file_timeout_s` and `parsers.file_memory_limit_mb`, see
the [agent README](https://github.com/polder-ai/polder/blob/main/agents/filesystem/README.md))
still applies: a file that needs more ends as failed with "The content of this file is too large
to process".

The setting does not cover two other limits, which stay in the configuration files:

- **The documents folder.** Files the agent indexes from the folder keep
  `sources.max_file_size_mb` (100 MB) and the per-type caps in `agents/filesystem/config.yaml`.
  A folder can hold thousands of files that are read in parallel, so its caps protect the memory
  of the whole computer.
- **Document analysis of a PDF in the chat.** It keeps `documentTools.maxFileSizeMb` in
  `polder.yaml` (25 MB): the document-tools service reads the whole file for one job and does not
  keep it.

**Upgrading.** `doc` and `xls` are new in the default list. A list that is exactly the one
beta.1 and beta.2 shipped, `pdf, docx, xlsx, txt, md, html` in that order, counts as unchanged and
gets the new default, in `polder.yaml` and in the agent's `config.yaml`. Any other list stays as
you wrote it: to keep `doc` and `xls` out, change the order of that list. Without a list of your
own you get the new default.

Indexing runs one job at a time by default (`max_concurrent_jobs: 1` in the agent's
configuration), and it competes with other work for the CPU. On a small machine, a large upload
makes the rest of Polder slower until it is done.

## Not available yet

These are planned and not part of this release:

- images from project documents in answers
- downloading the original document
- a thread that remembers its project
- sharing a project with other users
- a project combined with the other sources

For the reasoning behind projects, read [ADR 0017](adr/0017-projects.md).
