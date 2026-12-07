# 0017. Projects: private document collections

- **Status:** Accepted. The supported upload types are amended by
  [0019](0019-built-in-legacy-office-readers.md): `doc` and `xls` are now accepted.
- **Date:** 2026-11-29

## Context

Users want to upload their own documents and ask questions about them. Today every answer draws on
the shared sources that an administrator configures. A person who wants to ask about a contract or
a report has no place to put it.

Three existing building blocks look like a fit. None of them is.

- **An extra source root for the filesystem agent.** The agent searches every shard in its index
  directory when a query matches no domain (`discover_shards` in
  `agents/filesystem/src/polder_agent_filesystem/rag/search.py`). A shard for one person's upload
  would appear in everyone's answers. The pipeline would also classify the upload into the shared
  domains, so a private document would take part in shared classification.
- **A new agent.** It would need its own parsers for PDF, Office, and text files, a copy of the
  redaction, OCR, and zip-bomb protections that the filesystem agent already has, and a second
  index format to maintain.
- **The document-tools service.** It is stateless by design: it takes a document, returns a
  result, and keeps nothing. Retrieval needs a stored index.

The feature must also keep the project's first two priorities: no data leaves the machine, and one
user's documents never reach another user's answers.

## Decision

Polder adds **projects**: named, private collections of uploaded documents. A user creates a
project, uploads files into it, and picks it in the composer. The answer then draws on that project
only.

**Storage and ownership**

- **The filesystem agent stores and searches projects.** Each project gets its own directory under
  the agent's index directory, with its own SQLite database, one shard, and its own media store.
  Project code reuses the agent's existing document extraction (redaction, OOXML zip-bomb guard,
  OCR, `defusedxml`), `Database`, `IndexManager`, and `MediaStore`.
- **The gateway owns names and ownership; the agent sees only UUIDs.** The gateway keeps the project
  name, the display name of each document, and the owner in its own database. The agent receives
  UUIDv4 project and document ids. No client-supplied name ever becomes part of a path.
- **Private to the creator.** The owner is the OIDC `sub` when sign-in is on. In anonymous
  single-user mode it is the browser identity, the same one that owns threads. Every gateway route
  checks ownership and answers 404 for a project the caller does not own.
- **The `documents` access feature gates the routes.** No new access feature is added.

**Indexing**

- **Uploads skip classification.** No language model runs while a project is indexed. Embeddings
  come from the local embedding server.
- **Adding a document is incremental.** `add_documents_incremental` embeds only the new document.
- **Deleting a document reuses vectors.** `rebuild_from` rebuilds the shard from the remaining
  documents and reuses every stored vector. Search hides a document the moment it is marked deleted,
  before the rebuild runs.
- **One job queue per agent.** Each job runs as a subprocess, like the existing index rebuild. A
  document moves through `queued`, `parsing`, and `indexing` to `ready` or `failed`. Documents
  left half-done by a crash are queued again when the agent starts.

**Search and answers**

- **A selected project answers only from that project.** A request with a project id replaces the
  fan-out to other agents. Combining a project with `sources` is rejected with a 400.
- **Hits take the normal path.** They go through rerank and fusion. Fusion already escapes snippets
  and validates citation ids, so it does not change. Project content is untrusted like any other
  snippet.
- **Citations show the document name and an excerpt only.** The local file path never reaches the
  web app, and there is no download link.

**Uploads and file types**

- **An allow-list of six types:** `pdf`, `docx`, `xlsx`, `txt`, `md`, and `html`. The limit on file
  size is configurable.
- **Magic-byte checks on both sides.** The gateway and the agent each check that the content
  matches the extension. Archives are not accepted. The legacy `.doc` and `.xls` formats are not
  accepted either, because they need LibreOffice.
- **Limits.** The gateway enforces the file size, the number of documents per project, the number
  of projects per user, and the bytes per user. The agent enforces the file size again while it
  streams the body to disk.

**Network and secrets**

- **A per-run bearer token, shared only with the gateway.** `tools/run-all.py` creates the token for
  each run and hands it through the environment to the agent and the gateway, and to no other
  process. The agent refuses every project route without it. Calls stay on loopback, and no new
  listener opens.
- **The shared file share never indexes the projects directory.** The fetcher always skips it, even
  when a user points the documents folder at a directory that contains the data directory.
- **Logs carry ids, sizes, and hashes.** They never carry display names or document text.
- **Project images are never served in beta.1.** The unauthenticated media route does not read
  project stores.

**Deletion**

- **Deleting a project** goes to the agent first. The agent stops any running job, closes its
  database, and removes the project directory. Only then does the gateway delete its own rows and
  remove that project's snippets from the owner's stored thread messages. The answer text stays.
- **If the agent is unreachable,** the delete fails with 503 and nothing is half-deleted.
- **Orphans.** When the gateway starts, it lists the agent's projects and deletes any that have no
  gateway row. It deletes nothing, and logs the counts, when its own database has no projects or
  when more than half of the agent's projects would be removed: both point to a wrong or restored
  database rather than to leftovers.
- **If the filesystem agent is down,** every Projects route that needs it (detail, upload, and
  the deletes) answers 503 and says so; listing, creating, and renaming projects keep working.

## Consequences

- Users can ask about their own documents without exposing them to anyone else, and nothing leaves
  the machine.
- The change reuses the extraction, indexing, and fusion code that already exists. The new surface
  is the project store, the job queue, and the routes.
- Adding a document costs one embedding pass over that document, not a rebuild of the project.
- Deleting a project's directory on Windows can fail while a file handle is open. The agent uses
  short-lived database connections and retries the removal. We cannot test this offline, so it needs
  a Windows check.
- Scanned PDFs need Tesseract on `PATH`, and only the first `ocr.max_pages` pages are read. Without
  Tesseract such a document ends as `failed` with a "no text" reason, and the web app must say why.
  OCR quality and real embedding quality are also not testable offline.
- Indexing jobs compete for CPU with pipeline runs. On a small machine both slow down. The agent
  runs one job at a time by default.
- In anonymous single-user mode the browser cookie is the owner. A user who clears cookies or
  switches browser loses access to their projects. Signing in avoids this.
- The gateway database gains two tables, and the gateway, the agent, and the shared types change
  together. The shared types only get wider, and web and gateway ship together.
- The bearer-token middleware moves into the shared SDK so the agent and the document-tools
  service use one implementation.

## Alternatives considered

- **An extra source root for the filesystem agent.** Rejected: unscoped searches read every shard,
  so uploads would leak into other users' answers, and the pipeline would classify them into the
  shared domains.
- **A new project agent.** Rejected: it duplicates parsers and their safety checks. Two parsers for
  the same formats would drift apart.
- **Extending the document-tools service.** Rejected: it is stateless on purpose. Adding storage
  and an index would change its contract and its security model.
- **Classification of uploads.** Rejected: it needs a language model while indexing, slows each
  upload, and has no use in a collection that one person owns.
- **A rebuild of the project index on every change.** Rejected: embedding cost grows with the
  project. Incremental add and vector-reusing delete keep it proportional to the change.
- **A project combined with the shared sources.** Deferred, not rejected. Keeping the scope to one
  project makes the privacy rule easy to state and to test.

## Out of scope for beta.1

Planned, and not part of this decision:

- images in project answers;
- downloading the original document;
- a thread that remembers its project;
- sharing a project with other users;
- a project combined with other sources;
- progress display beyond polling the document status;
- a separate `projects` access feature.
