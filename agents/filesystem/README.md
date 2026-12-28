# Filesystem agent

`polder-agent-filesystem` indexes documents on local disks and network shares for retrieval. It
runs fully offline, keeps one FAISS vector shard per domain, and serves search and ask requests
over HTTP on loopback (`127.0.0.1:7777` by default).

## What it indexes

- **Office and PDF:** `.pdf` (pypdf, pdfplumber, and pdfium), `.docx` (python-docx), `.xlsx` (openpyxl), and legacy
  `.doc` (Word 97 and newer) and `.xls` (Excel 5.0 and newer) through built-in readers
  (on top of olefile) that need no LibreOffice. They read text and numbers only; see
  [Older Word and Excel files](#older-word-and-excel-files).
- **Structured and web files:** `.json`, `.xml`, `.xsl`, `.xslt`, `.html`, `.htm`, flattened
  structure-aware instead of indexed as raw markup.
- **Images:** embedded raster images are harvested into a content-addressed media store and
  OCR'd with Tesseract (optionally with a second pass by a local vision model). A marker at the
  image position, `[image: name — OCR excerpt]`, puts the OCR text in place in the document
  text; PDF text is split into `[page N]` blocks.
- **Headings and tables:** they keep their shape in the document text, see
  [Headings and tables](#headings-and-tables).
- **Where a chunk stands:** every chunk starts with its file name, the path of headings above it
  (`Section: Prices › Grains`), and the file's modification date, so a question finds a passage by a
  word that only its heading has (#297). `embeddings.chunk_context: false` leaves the file name only.
- **Mermaid diagrams:** a closed ```` ```mermaid ```` block (in practice in a Markdown file) stays
  in one chunk, fences included, so a question about the diagram retrieves all of it (#362). A
  block longer than `embeddings.chunk_diagram_max_chars` (default 6000 characters; `0` = off) is
  chunked like other text. See `polder_sdk.diagram_chunks` and
  [Diagrams in answers](../../docs/diagrams.md).
- **Metadata:** modification and creation dates, the root-relative path, and a link back to the
  file (`file://`, UNC, or drive path).

Each file goes through: scan (size/mtime fast path, SHA-256 only on change) → parse → secret
redaction → domain classification (a keyword pre-pass first, then a local LLM, by default the
inference server that answers questions, with an input-hash cache) → per-domain shard rebuild in a
subprocess. Version numbers per parser, for classification, and for embedding decide what is
reprocessed after an upgrade.

A file the classifier could not classify, because its server could not be reached or failed on
that file, gets no final domain. It keeps the domain it had, or the fallback domain when it is new,
so it stays searchable. The next run classifies it again from its stored text, without parsing it
again. After the first refused connection a run stops calling the classifier and classifies the
remaining files by the keyword pre-pass only. The run ends as finished and logs one warning with the
number of files it could not classify (`N unclassified` in the partition line). A connection that
drops in the middle of a request counts as a failure on that file, not as a server that is down. A
file the server answers with an error in `classifier.max_failed_classifications` runs in a row
(default 3; runs while the server is unreachable do not count) is stored in the fallback domain as
final, until its content changes. A model answer that lands on the fallback domain on purpose, such
as one below `classifier.confidence_threshold`, is final. A file waiting to be classified again is
never archived as a generation, so `--rollback` still restores the last classified one.

## Install

From the repository root:

```bash
uv sync --all-packages
```

Optional extras of `polder-agent-filesystem`:

| Extra | Adds |
|---|---|
| `local-embeddings` | In-process embeddings (sentence-transformers, torch) instead of the shared embedding server |
| `ocr` | `pytesseract`, to read scanned PDFs and images; also install the Tesseract binary and the language data you need |
| `classifier` | The Ollama client for LLM domain classification; needed only for `classifier.backend: ollama` |
| `pdf-fallback-agpl` | PyMuPDF (`>=1.24,<2`), required to harvest the images inside PDFs |

> [!WARNING]
> PyMuPDF is licensed under the **AGPL-3.0**. Installing the `pdf-fallback-agpl` extra makes the
> combined work subject to the AGPL. It is never installed by default; only enable it if that
> license works for your deployment. Without it, the text, the tables, and OCR of scanned PDFs work;
> only the images inside PDFs are not harvested.

**Tesseract.** The program is `parsers.ocr.tesseract_path` when set, else the one a Polder bundle
ships, else the one on `PATH`. Of the languages in `parsers.ocr.languages` (default `eng` and
`nld`) the installed ones are used, and one warning names the others. Images whose text was read
without a language are read again after you install it: when the set of languages in use changes, the
next run reads the files again whose text came from OCR, once.

An administrator can switch OCR off and on in the web app (**Administration > Settings**). The choice
is `ocr.json` next to `config.yaml`; `parsers.ocr.enabled: false` in `config.yaml` always wins. When
OCR becomes available, the next run reads the files again that failed as a scan or without text, the
files whose scanned pages or pictures were left out, and the files with an image that has no text.
When it goes, text that OCR read before stays, also when an update parses unchanged files again; it
goes when the file itself changes.

**Scanned pages in a PDF.** A PDF without any text is read with OCR as a whole. In a PDF that has text,
OCR reads the pages that have fewer letters than `parsers.ocr.min_chars` and whose pictures cover at
least half of the page; their text stands under `[page N (OCR)]`. Lines that stand on more than one
page, such as a stamp or a fax header, do not count as letters of a page. `parsers.ocr.max_pages` is the most
pages OCR reads of one PDF, in both cases.

Runtime services, all local: an OpenAI-compatible inference server, which serves `/v1/ask` and, by
default, the classifier (`classifier.backend: openai`); and either the shared embedding server or
the `local-embeddings` extra. [Ollama](https://ollama.com) is optional. You need it for
`classifier.backend: ollama`, which the profiles without an inference server (`apple-silicon-36gb`,
`strix-halo-128gb`) set, and for vision OCR; `tools/setup.py --with-ollama` pulls its models. Fetch models explicitly; at runtime the
agent sets `HF_HUB_OFFLINE=1`.

## Headings and tables

| File | Headings | Tables |
|---|---|---|
| `.docx` | `#` to `######` lines, from the outline level or the heading style, also of a style based on one | One `a \| b` line per row, empty cells kept |
| `.pdf` | The bookmarks: a line that equals a bookmark title gets `#` to `######`; a title that is not a line of its page follows `[page N]` | One `a \| b` line per row, empty cells kept |
| `.xlsx`, `.xls` | `[sheet: name]` | One line per row, with a cell for every column the sheet uses. A sheet with fewer than one in five cells filled is written without its empty cells |
| `.html`, `.htm` | `[h1]` to `[h4]`, each at the start of a block | One line per row; a cell that spans columns or rows is repeated |

Bold or large text is never taken for a heading.

A PDF does not say where its tables are. Polder finds them by their ruling lines or by the position
of the words, and leaves out what is not certain, because a figure in the wrong column is worse than
no table:

- A table needs a header without figures, at least three rows, and a column of mostly numbers.
- A row that does not fit, for example with merged cells or two numbers in one cell, keeps its plain
  line. A table whose columns are not certain is not written as a table at all.
- The table replaces the plain text only when two readers (pypdf and pdfplumber) see exactly the same
  characters and numbers, in the same order, and no other table on the page could be meant.
- A page with more than 10,000 crossings of ruling lines, such as graph paper, is read without them.

Tables that a scan shows are not found: OCR gives plain lines.

## Configure

```bash
cp agents/filesystem/config.example.yaml agents/filesystem/config.yaml
cp agents/filesystem/domains.example.yaml agents/filesystem/domains.yaml
export POLDER_FILESYSTEM_API_KEY="$(openssl rand -hex 32)"
```

Then edit `config.yaml`: point `sources.roots` at your folders, set `domains.known_file` to
`domains.yaml`, and adapt the taxonomy in `domains.yaml`. Both copies are gitignored.

Every command loads its configuration in this order (the first match wins):

1. `--config <file>`
2. the `POLDER_FILESYSTEM_CONFIG` environment variable
3. `agents/filesystem/config.yaml`
4. `agents/filesystem/config.example.yaml`, with a warning

Key settings:

| Setting | Meaning |
|---|---|
| `language` | `en` or `nl`: language of the status page, the classifier prompt, and the synthesized answers |
| `sources.roots` | Folders to index; `key` is stored in the database. Keep it stable: after a rename or removal, the next index run takes documents that no configured folder contains out of search. A disabled root keeps its documents only under the same key |
| `sources.exclude_patterns` | File and folder names to skip everywhere (lock files, credential stores) |
| `domains.known_file` | Taxonomy file: one shard per domain, keywords for classification and routing. The optional `names` of a domain (`{en: "human resources", nl: "personeelszaken"}`) are its name inside a sentence, for the example questions of the web app; the classifier does not see them |
| `parsers.*` | Per-extension toggles and limits, OCR, redaction, and for `.doc`/`.xls` the reader (`method`) and the optional LibreOffice path |
| `parsers.file_timeout_s`, `parsers.file_memory_limit_mb` | Time limit in seconds (default 600) and memory cap in MB (default 2048, 0 for none) of the parse of one file; see [Parse limits and failed files](#parse-limits-and-failed-files) |
| `classifier.*` | Backend (`openai` in the example configuration, `ollama` in code when the key is absent), inference server URL or Ollama host and model, confidence threshold, structured output |
| `embeddings.*` | Model, chunking, shard directory, optional shared embedding server |
| `embeddings.chunk_context` | The headings above a chunk and the date of its file in the chunk's header (on by default); `false` keeps the file name only. A change needs `polder-filesystem-rebuild-index --force-full`, which embeds nearly every chunk again |
| `search.hybrid.*` | Hybrid search (on by default): a keyword (BM25) index next to every shard finds exact invoice numbers, years and names, and reciprocal rank fusion merges it with dense search. `dense_top_k` and `bm25_top_k` (default 20 each) are the candidates of each side, `rrf_k` (default 60) the fusion constant, `max_query_terms` (default 32) the most terms of a question matched. Chunks with an exact code from the question get at most `exact_code_places` (default 3, 0 is off) places at the top; `exact_code_min_digits` (default 3) and `exact_number_min_digits` (default 6) say what a code is; `keep_first_dense` (default `true`) keeps the best dense hit in the result. `enabled: false` searches dense only, as before. See [Hybrid search](#hybrid-search) |
| `search.question_filters.enabled` | A period or file type named in the question ("the PDFs from 2024", "facturen sinds maart") narrows the search to those documents (on by default); `false` searches the question as it reads. See [Question filters](#question-filters) |
| `search.neighbors.*` | Neighboring chunks (off by default): `window` (default 0) chunks on each side of a hit, from the same document, are merged into its text, at most `max_extra_chars` (default 2000) characters per hit. See [Neighboring chunks](#neighboring-chunks) |
| `schedule.*` | Optional cron for nightly runs (off in the example) |
| `pipeline.progress_interval_s` | How often, in seconds, a run writes its file counters to the database for `GET /v1/status` (default 2; a new phase is always written at once) |
| `server.*` | Host (loopback only; anything else is refused), port, and the API key for the operator endpoints |
| `projects.*` | Private document collections that users upload through the web app; see [Projects](#projects) |

Secrets are `${ENV_VAR}` references; an unset variable stops the process at startup. Relative
paths resolve against the configuration file's directory, so all commands find the same database
and shards from any working directory. A system profile (`POLDER_PROFILE`) can override existing
keys under the component name `filesystem`.

**Upgrading from the Ollama default.** A `config.yaml` without a `classifier.backend` key, or with
`backend: "ollama"`, keeps using Ollama. To switch, set `classifier.backend: openai`. Every
document is then classified once more, because the cache key includes the model. Compare the two
on your own files first with the [classifier eval](eval/README.md).

## Run

```bash
uv run polder-filesystem-pipeline              # scan + parse + classify + rebuild shards
uv run polder-filesystem-pipeline --dry-run    # partition report only; writes nothing
uv run polder-filesystem-pipeline --retry-failed   # also parse unchanged files that failed before
uv run polder-filesystem-server                # HTTP server on server.host:server.port
uv run polder-filesystem-rebuild-index         # rebuild dirty shards (normally run for you)
uv run polder-filesystem-rebuild-index --force-full   # embed everything again
uv run polder-filesystem-pipeline --rollback --extension pdf   # restore the previous generation
uv run polder-filesystem-project-ingest --project <project id>  # parse and index one project's queued documents
```

`--dry-run` opens the database read-only and records no run. `polder-filesystem-purge-full-text`
removes the stored text of deleted files and archived generations (dry run by default, `--yes`
to apply), for example before backing up the database.

## Parse limits and failed files

Every file is parsed in a separate process, never in the agent's own process that answers
searches. That process is stopped when one file takes longer than `parsers.file_timeout_s` or
needs more memory than `parsers.file_memory_limit_mb`, so a file that makes a parser library loop
or allocate without bound cannot stall a run or take the agent down. The file becomes an error,
the run goes on with the next file, and a new process takes over. The log has one WARNING line
per stopped file, with the file's database id and the reason, never its name or path:

```text
Parse stopped (file id 812): parsing took longer than 600 s and was stopped (parsers.file_timeout_s)
```

```yaml
parsers:
  file_timeout_s: 600          # seconds per file, above 0
  file_memory_limit_mb: 2048   # MB per parse process; 0 = no memory cap
```

Reading PDF tables and OCR stop at half of `file_timeout_s`: the file keeps the text that was read so
far, and an image that was skipped is read when the file is parsed again. For uploads in a project
the limit is at most half of `projects.job_timeout_s`.

Each process in `max_concurrent_parse` has its own cap. Raise the time limit when OCR runs with
the vision model (`parsers.ocr.vlm_enabled`): that can take minutes per document. How the memory
cap works depends on the operating system:

| System | Memory cap |
|---|---|
| Linux | `RLIMIT_DATA`, enforced by the kernel: an allocation above the cap fails. |
| macOS | Best effort: macOS does not enforce a memory limit on a process, so a watchdog in the parse process checks its peak memory ten times a second and ends it above the cap. A parser that allocates very fast can go past the cap for that moment; the time limit stays the backstop. |
| Windows | A Job object with a memory limit: an allocation above the cap fails. If the job cannot be set up, one warning is logged and only the time limit applies. |

On Windows with a memory cap, stopping a parse also ends the programs it started (LibreOffice,
Tesseract), because they are in its job. Otherwise those end on their own time limits: 120 seconds
for LibreOffice, `parsers.ocr.timeout_s` for Tesseract.

Each parse process writes its temporary files (LibreOffice conversions, for example) to a private
directory of its own, which the agent deletes when the process ends, also when it was stopped in
the middle of a file. On Linux a parse process also ends at once when the agent's process ends.

**A failed file is not retried until it changes.** A file whose parse failed (an error, no text,
or a stopped parse) is stored with its parser version, size, modification time, and hash, as an
unsupported file is. Later runs skip it until the file or its parser version changes. Before
this, every run parsed every failed file again. When an indexed file fails to parse again, because
it changed or because a new parser version reads it, its text, its image references, and its
chunks in the index go. Its last text is kept as an earlier version first, so `--rollback` brings
it back into search. A rolled-back file is parsed again on the next run when the parser version
changed. To parse all failed files again, for example after you raise a limit or set up OCR, run
`polder-filesystem-pipeline --retry-failed` once. Without a terminal, use **Retry failed files** on
**Administration > Indexing** in the web app, or run `polder index --retry-failed`.

**Upgrading.** Files that failed before this version are parsed once more on the next run, and
from then on only when they change.

## Older Word and Excel files

The agent reads `.doc` and `.xls` with two pure-Python readers of its own. `olefile`
(BSD-2-Clause) opens the compound-file container, and Polder's code reads the Word text and the
workbook records. Nothing else is installed, started, or downloaded.

```yaml
parsers:
  extensions:
    doc:
      enabled: true
      method: "native"          # "native" | "libreoffice"
    xls:
      enabled: true
      method: "native"
```

| What | Supported | Not supported |
|---|---|---|
| `.doc` | Word 97 and newer: the text of the main body, with table cells joined by ` \| `, and hidden text | Headers, footers, footnotes, comments, and text boxes; the text of tracked deletions (revision marks), as with `.docx`; deletions that only a character style marks |
| `.xls` | Excel 5.0 and newer (BIFF5 and BIFF8): cell text, numbers, dates (1900 and 1904 date systems, built-in and custom formats), and cached formula results (text, number, boolean, error), as `[sheet: name]` blocks | Charts, hyperlinks, cell notes, drawing objects, and defined names: anything that is not a cell value. The reader skips these records without parsing them |
| Both | A file named `.doc` or `.xls` that is really a `.docx` or `.xlsx` goes to the OOXML parser | Images: none are harvested and no embedded picture is OCR'd |

These files get the status `unsupported`: password-protected (encrypted) `.doc` and `.xls`, and
encrypted `.docx` and `.xlsx`; Word 6.0/95 and older; Excel 4.0 and older; and RTF or HTML saved
with a `.doc` or `.xls` extension. A damaged file is still an error. Very large or malformed files
are refused as errors: for example a compound file with more than 8192 directory entries, a
workbook with more than 4096 sheets, or a worksheet with more than 5,000,000 kept cells.
The text of one document or workbook is cut at 10 million characters.

**An unsupported file is not retried.** The agent stores its parser version, size, modification
time, and hash, so it tries the file again only when the file or the parser version changes, or
when the LibreOffice switch changes how `.doc` and `.xls` files are read: the agent remembers the
way it read them (`agent_state`), and when it differs at the start of a run it forgets the parser
version of those files, so they, the unsupported and failed ones too, are read again in that run. Before
this, a `.doc` or `.xls` that failed became an error row and was retried, with one warning per
file, on every run. A file that was indexed and becomes unsupported leaves the index, and its earlier versions (the
ones `--rollback` can restore) and image references are deleted, so none of its old text or images
stays available. Each run that
finds new ones logs one INFO line, with counts by reason and no file names:

```text
3 files in an unsupported format could not be read (2 password-protected, 1 Word 95 and older). They are not tried again until they change. LibreOffice may read them (parsers.extensions.<ext>.method: libreoffice).
```

The LibreOffice hint is left out when every file is password-protected. The partition part of the
`Pipeline done` line then ends with `, 3 unsupported`.

**LibreOffice is an opt-in.** Set `method: "libreoffice"` for `doc` or `xls` and set
`parsers.libreoffice_path` to `soffice` (looked up on `PATH`) or an absolute path. LibreOffice
headless then converts the file to `.docx` or `.xlsx` first, which also harvests its images.
If the path is empty or not found, the agent logs one warning per process and uses the built-in
reader. The agent never installs or downloads LibreOffice. `method` accepts only `native` and
`libreoffice`; the configuration does not load with any other value.

Before every conversion the agent checks the program: an absolute path (or `soffice` on the
`PATH`) to an executable file named `soffice`, `soffice.exe`, or `soffice.bin`, not on a network
share, and on macOS and Linux owned by root or you and not writable by others. A program that fails
the check is not run: the built-in reader runs after one warning. A conversion that fails also
falls back to the built-in reader. Uploads to a project never use LibreOffice.

Every LibreOffice run is hardened: its profile turns macros off, never updates links, and never
recalculates formulas on load; it gets only an allowlisted environment (no proxy variables, no
tokens); conversions pass `--headless --norestore --nolockcheck --nodefault --nologo`, stop after
120 s, and the whole process tree is ended on a timeout.

**LibreOffice runs without network.** A document can link to an image or a style sheet on a
server, and LibreOffice would fetch it. So Polder starts LibreOffice only behind a network block
from the operating system: `sandbox-exec` on macOS (which also blocks host-name lookups), and
`bwrap --unshare-net` on Linux (install `bubblewrap` from your distribution's packages; on
Ubuntu 23.10 and later also allow it in AppArmor, see
[below](#libreoffice-on-ubuntu-2310-and-later-apparmor)). Each parse process checks once that the
block works. Where it doesn't (Windows, Linux without bubblewrap or with `bwrap` blocked),
LibreOffice can't be switched on, and a switch that is already on is ignored: the
built-in readers run after one warning. Only a real Word 97 or Excel file reaches LibreOffice, as
a private copy with an explicit import filter. RTF or HTML saved as `.doc` goes to the built-in
reader. The profile also points every proxy at a closed local port. See
[ADR 0022](../../docs/adr/0022-libreoffice-runs-without-network.md).

**Switching it on without editing `config.yaml`.** An installed LibreOffice can be found, checked,
and switched on with a command; Polder never installs it:

```bash
uv run python -m polder_sdk.libreoffice detect                      # lists what it finds, with versions
uv run python -m polder_sdk.libreoffice enable /usr/lib/libreoffice/program/soffice
uv run python -m polder_sdk.libreoffice status
uv run python -m polder_sdk.libreoffice disable                     # the built-in readers
```

`detect` looks in the standard places of your operating system. `enable` runs
`soffice --version` once, in a throwaway profile with a time limit, and stores the real path and
version in `libreoffice.json` next to the agent's `config.yaml`. Restart Polder afterwards. While
the switch is on, `doc` and `xls` use LibreOffice whatever `config.yaml` says; `disable` makes
them use the built-in readers; without the file, `config.yaml` decides. The setup jobs
`find-libreoffice` and `libreoffice` do the same for run-all, and **Administration > Settings >
Older Office files** uses them in single-user mode
([Settings](../../docs/operations/settings.md#older-office-files-an-installed-libreoffice)). See
[ADR 0021](../../docs/adr/0021-installed-libreoffice-opt-in.md).

Switching does not parse again the `.doc` and `.xls` files that earlier runs stored: a file is
parsed again when it changes or the parser version does. To make LibreOffice read files that were
`unsupported` or that failed, change those files or index with `--retry-failed` for failed ones.

**Upgrading.** The parser versions of `doc` and `xls` are now 6, so the next run parses every
existing `.doc` and `.xls` once more. The parser version does not depend on `method`. A
`config.yaml` that 0.1.0-beta.1 or beta.2 created still has `method: "libreoffice"` for `doc` and
`xls`, `libreoffice_path: "soffice"`, and no `max_bytes_mb` for either, and updates keep it. With
`soffice` on the `PATH`, LibreOffice keeps converting these files and their images stay; without
it, the built-in reader runs after one warning. For the built-in readers, the `unsupported` status,
and the 20 MB cap of the current example, set `method: "native"` and `max_bytes_mb: 20` for both.
With `native`, files parsed from then on have no image markers. If you never changed
that `config.yaml`, choosing the documents folder in the setup wizard replaces it with the current
example and that folder, which sets all of this.

### LibreOffice on Ubuntu 23.10 and later (AppArmor)

On Ubuntu 23.10 and later, installing `bubblewrap` is not enough. AppArmor limits what a program
may do in a user namespace it creates, so `bwrap --unshare-net` can't set up its private network
and the check fails. `detect` and the Administration page then say:

```text
Polder cannot block LibreOffice's network access on this computer (bwrap did not run the check
(status 1: bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted)) ...
```

Polder keeps the built-in readers in that case, which is a valid choice. To use LibreOffice, an
administrator allows `bwrap` its user namespace with an AppArmor profile for that one program.
Polder never changes AppArmor itself. Read what the profile allows, at the end of this section,
before you add it.

1. Check that the limit is on. `1` means it is:

   ```bash
   sysctl kernel.apparmor_restrict_unprivileged_userns
   ```

2. If your distribution ships its own AppArmor profile for `bwrap`, use that one instead. Ubuntu
   24.04 does not. Otherwise, create `/etc/apparmor.d/bwrap` with this content. The profile names
   `/usr/bin/bwrap`, the program Polder runs; leave it as is unless
   `readlink -f "$(command -v bwrap)"` shows another path under `/usr/bin` or `/bin`:

   ```text
   abi <abi/4.0>,
   include <tunables/global>

   profile bwrap /usr/bin/bwrap flags=(unconfined) {
     userns,

     include if exists <local/bwrap>
   }
   ```

3. Load it. It stays loaded after a reboot:

   ```bash
   sudo apparmor_parser -r /etc/apparmor.d/bwrap
   ```

   If you later upgrade to a release that ships its own profile for `bwrap` (such as
   `bwrap-userns-restrict` in `/etc/apparmor.d/`), unload and remove this one as described below,
   so that two profiles don't claim the same program.

4. Check the block, then Polder's view of it. The first command prints `ok`. `detect` no longer
   shows the message above:

   ```bash
   bwrap --unshare-net --ro-bind / / true && echo ok
   uv run python -m polder_sdk.libreoffice detect
   ```

**What this allows.** With this profile, every local account can use `bwrap` to run any program
in a new user namespace with full capabilities inside it, as on Linux without this limit, not only
Polder's LibreOffice. Ubuntu added the limit because those capabilities reach kernel code that has
had privilege-escalation bugs. On a computer that only trusted people log in to, that is a small
change. On a shared server with accounts you don't trust, weigh it first: without the profile,
Polder keeps working with the built-in readers. Don't switch the limit off for the whole system
(`kernel.apparmor_restrict_unprivileged_userns=0`): that gives every program this access. To undo
the profile, run `sudo apparmor_parser -R /etc/apparmor.d/bwrap` and remove the file. Verified on
Ubuntu 24.04 with bubblewrap 0.9.0 and AppArmor 4.0.1 (#467).

## Hybrid search

Dense search finds passages that mean the same as the question, but it misses exact tokens: an
invoice number, a year, a surname. Next to every shard (each domain shard and each project or
incognito shard) lies a keyword index, `<prefix>_kw_<domain>.sqlite`: a SQLite FTS5 table over
the same chunks, ranked with BM25 (#296).

- **Search.** Both sides search the same shards. The dense side returns its best
  `search.hybrid.dense_top_k` chunks, the keyword side its best `search.hybrid.bm25_top_k`;
  reciprocal rank fusion (`1 / (rrf_k + rank)`, summed over both lists) orders the union and the
  best `top_k` are returned. Every filter applies to both sides before candidates are counted: a
  project or incognito search keeps only documents that are ready, so a keyword match never
  brings back a deleted document. The `score` of each hit stays the dense similarity (computed
  from its stored vector for a chunk only the keyword side found), so a gateway `scoreFloor`
  means what it did; the order follows the fusion. A chunk found only by keywords can be below a
  strict `scoreFloor`.
- **Exact codes and the best semantic hit.** The fusion ranks a chunk halfway down both lists
  above the first of one list, so two kinds of hits keep a place whatever it says (#513). Chunks
  that hold a code from the question, such as `INV-2024-0042`, come first: one per document and
  code, at most `search.hybrid.exact_code_places`. The best dense hit is always among the `top_k`, when
  `top_k` is 2 or more. A code is a word with letters and at least
  `search.hybrid.exact_code_min_digits` digits in a row (`INV-10431`), a number of at least
  `search.hybrid.exact_number_min_digits` digits (`4711001`), or a year with a number
  (`2023-117`). Years, dates, amounts and quantities (`250GB`) are no codes. Not recognized, and
  ranked as any other word: a code with one or two digits (`PROJ-42`), a separate number of four
  or five digits, a code with spaces in it, and one the document writes differently
  (`INV20240042`). A code is looked up in the searched domains only and through the same filters.
  A strict `scoreFloor` can still drop its chunk. `exact_code_places: 0` and
  `keep_first_dense: false` give the plain fused order.
- **Question.** The question is data, never query syntax: it is split into words, every word is
  quoted, and the terms are joined with `OR`. A code such as `INV-2024-0042` also counts as one
  phrase. Case and diacritics are ignored (`unicode61 remove_diacritics 2`). At most
  `search.hybrid.max_query_terms` terms (default 32) are taken from the start of the question, so
  a pasted page costs no more than a sentence.
- **Index.** The rebuild writes the keyword index in the same atomic swap as the shard. It carries
  a fingerprint of the chunks it was built from; a missing or stale file (a shard from before
  hybrid search) is rebuilt in memory on the first search, in a background thread and with a log
  line, and written to disk by the next `rebuild-index` run. The search never waits for it: until
  it is ready, that shard is searched dense only. Should the keyword index of a shard fail to
  build or to search, that shard is searched dense only too, with a warning in the log. No
  re-embedding is needed, in either direction.
- **Memory.** Every shard the search process holds in its cache keeps its keyword index in
  memory as well, next to its vectors and records: about the size of its
  `<prefix>_kw_<domain>.sqlite` file. Every domain shard stays cached once searched; project and
  incognito shards are bounded by `projects.shard_cache_size`. With hybrid search off nothing is
  loaded.
- **Off.** `search.hybrid.enabled: false` searches dense only, exactly as before, and the next
  rebuild writes no keyword index (and removes one left from before). A Python whose SQLite lacks
  FTS5 behaves the same, with one warning in the log.

## Question filters

"The PDFs about the lease from 2024" asks for documents of one period and one file type. Dense
and keyword search rank a 2019 Word file just as high when its text matches, so the agent reads
the period and file type from the question and searches only the documents that match (#437).
The rules are in `rag/question_filter.py`: no model call, English and Dutch.

- **Periods.** Years (`2025`, `in 2024`, `van 2023`; several years span from the first to the
  last), months with or without a year (`March 2025`, `maart`: the latest March up to today),
  quarters (`Q3 2025`, `derde kwartaal`), `this year`/`dit jaar`, `last year`/`vorig jaar` (the
  previous calendar year) and the same for months and quarters. `since`/`sinds`/`vanaf` leave the
  end open, `before`/`vóór` and `until`/`tot`/`t/m` the start.
- **File types.** PDF; Excel, spreadsheet, xlsx, xls; Word, docx; text files; Markdown; HTML;
  JSON; XML. The agent indexes no e-mail files, so there is no e-mail type.
- **Not a filter.** A year inside a code or number (`INV-2024-0042`, `2024/2025`, `2.025`), next
  to an amount or unit (`2025 euro`, `€ 2025`, `2000 m2`), after a number word
  (`factuurnummer 2024`) or a product name (`Office 2019`, a capitalized word inside the
  sentence), and a file type that is a tool or a conversion target (`in Excel`,
  `convert to PDF`, `opslaan als PDF`). `afgelopen jaar` is ambiguous (the past twelve months or
  last year) and is not read.
- **Which date.** A document matches a period when its modification time, its creation date, or a
  year in its file name or path falls inside it, so `Jaarrekening 2024.pdf` saved in 2025 still
  counts for 2024.
- **Both sides, before the cut.** The filter applies to the dense and the keyword side before
  their candidates are counted, as the ready filter of a project search does.
- **Never empty because of a filter.** When the filter matches no document, the search runs again
  without it. The response says so: `/search`, `/ask`, `/v1/search`, and `/v1/ask` carry an
  optional `question_filter`, `{"applied": true, "date_from": "2024-01-01", "date_to":
  "2024-12-31", "file_types": ["pdf"]}` (dates inclusive, `null` for an open end), with
  `applied: false` after a fallback. Without a recognized filter the key is absent. The question
  and the filter are not logged above debug level.
- **Off.** `search.question_filters.enabled: false` searches the question as it reads, as before.
  Project and incognito searches do not read question filters.

## Neighboring chunks

A hit is one chunk of at most `embeddings.chunk_max_chars` characters. When an answer runs across
two chunks, such as a list of steps or a table that continues, the model sees only half of it.
With `search.neighbors.window` above 0 the agent merges the neighboring chunks of each hit into
the hit's text after the final ranking (small-to-big, #435).

- **Same document only.** A neighbor is the chunk before or after the hit in the same document
  (its `doc_key` and `chunk_index`), never a chunk of another document. No re-indexing is needed.
- **Same filters.** A neighbor that the search's filters would reject (the question filter that
  was applied, the ready documents of a project) is left out.
- **Each chunk once.** Hits are handled best first. A neighbor that is itself a hit, or is already
  merged into a better hit, is not added again. Hits are never dropped or reordered.
- **One passage.** The chunks nearest the hit come first, the next chunk before the previous one
  at each distance. A side stops at the first chunk that is missing, rejected, already shown, or
  too long for what is left of `max_extra_chars`, so the text never skips a chunk.
- **No repeated overlap.** Two pieces of one split paragraph share `chunk_overlap_chars`
  characters; the merged text keeps them once and reads as the paragraph did. Chunks from
  different paragraphs are joined by a blank line. The document heading appears once.
- **What changes in a hit.** Only its `text` is longer. It keeps its rank, score, `chunk_index`
  (citations point at the chunk that matched), and images.
- **Context budget.** The fusion service budgets every snippet by tokens and cuts the end of one
  that is too long (#318, #381), so a longer text never pushes out another hit. Keep
  `chunk_max_chars` plus `max_extra_chars` within fusion's `token_budget_per_source`, about four
  characters per token, so the hit itself is not cut. The agent's own `/v1/ask` cuts the text of each
  snippet at `research.chunk_char_limit`; the header above it does not count.
- **Off.** `window: 0`, the default until the retrieval evaluation (#282) has measured it.

## Endpoints

The agent manifest is [`agent.yaml`](agent.yaml). The `/v1` routes are the agent contract v1
([ADR 0025](../../docs/adr/0025-agent-contract-v1-and-registry.md),
[`agent-api.openapi.yaml`](../../docs/contracts/agent-api.openapi.yaml)).

| Endpoint | Purpose |
|---|---|
| `GET /` | HTML status page (shards, files per domain) |
| `POST /v1/search` | Ranked hits, each with its `document`: `{"query": "...", "top_k": 5, "shards": [...]}`. `shards` are domains: absent routes by keyword, `[]` searches all of them |
| `POST /v1/ask` | Hits plus an answer synthesized by the local inference server, with `[n]` citations |
| `GET /v1/media/{media_id}` | Bytes of one harvested image (`?w=` for a thumbnail); immutable and cacheable |
| `GET /healthz` | Liveness and shard inventory |
| `GET /v1/topics` | What the shards are about (see below) |
| `GET /v1/status` | The `index` block: the indexed roots and the current or last run's state, phase, and file counters (see below) |
| `POST /v1/admin/run` | Start a pipeline run (requires the `X-API-Key` header). `?retry_failed=true` also parses the unchanged files that failed before, as `--retry-failed` does, and the answer then has `files_to_retry` |
| `POST /v1/admin/rebuild-index` | Rebuild dirty shards in a subprocess (requires the `X-API-Key` header) |
| `/projects/...` | Store, list, delete, search, and calculate over the documents of one project; for the API gateway only (bearer token; see [Projects](#projects) and [Calculations](#calculations)) |
| `/uploads/...` | Write one administrator's upload into the shared documents folder, report its status, delete it; for the API gateway only (the same bearer token; see [Uploads into the documents folder](#uploads-into-the-documents-folder)) |

### Index status

`GET /v1/status` answers with `index`, which the API gateway serves to administrators as
`GET /api/index/status` (issue #225):

```json
"index": {
  "roots": [{"key": "docs", "path": "/srv/docs"}],
  "run": {"id": 42, "state": "running", "phase": "parse", "files_done": 120, "files_total": 800,
          "files_failed": 3, "started_at": "2026-12-07T09:00:00+00:00", "ended_at": null, "error": null},
  "uploads_folder": "/srv/docs/Polder uploads",
  "files_to_retry": 3,
  "files_unclassified": 0,
  "ocr_available": true,
  "ocr_switch": "on"
}
```

- `roots`: the enabled roots, in configuration order, with their resolved paths.
- `run`: the current run, else the last one; `null` before the first run. `state` is `running`,
  `finished`, `failed`, or `interrupted`; `phase` (`scan`, `parse`, `classify`, `embed`) and the
  file counters are set only while it runs, and `embed` has no counters.
- The run is tracked in the `pipeline_runs` table, so it works whether the run started through
  `POST /v1/admin/run`, the schedule, or a separate `polder-filesystem-pipeline` process. When the
  index is rebuilt after the run (`research.auto_rebuild_index_after_pipeline`, on by default, and
  no `--no-rebuild`), the run is `finished` only after that rebuild
  (`polder-filesystem-rebuild-index --run-id` records it), and a failed shard makes it `failed`;
  otherwise it is `finished` when the pipeline ends. A run whose process is gone without an
  outcome is `interrupted`.
- A rebuild started on its own (`POST /v1/admin/rebuild-index`, `--rebuild-only`) is not tracked.
- `uploads_folder`: the folder administrators' uploads go to, while the agent could write a file
  there now; `null` otherwise (see
  [Uploads into the documents folder](#uploads-into-the-documents-folder)). Reporting it creates
  nothing.
- `files_to_retry`: how many files failed their last parse, and so are parsed again by a run that
  retries failed files (below). It is a count of the files in that state now, not of the last
  run's failures.
- `files_unclassified`: how many files with text wait for the classifier now. A run that has ended
  also has the number it left itself (`run.files_unclassified`).
- `ocr_available`: whether scans are read: OCR is on, Tesseract runs, and it has at least one of the
  configured languages. Tesseract is started once for this, at the first request. When it does not
  answer within a second, the field is left out until it has.
- `ocr_switch`: `on`, `off`, or `config_off` (`config.yaml` says `enabled: false`).

### Topics

`GET /v1/topics` says what the shards are about, so the web app can propose example questions that
have an answer: `{"topics": [{"shard": "HR", "name": "Human resources", "names": {"nl":
"personeelszaken"}, "documents": 12, "latest": "2026-03-01"}]}`, the largest shard first. A topic is
a domain of the taxonomy with at least three files that search can find now. The fallback domain
and a domain that is no longer in the taxonomy are left out, and no file name or suggested domain is
returned. `latest` is the day the newest file was modified, or `null`.

## Projects

Projects are private collections of documents that signed-in users, or the single user of this
browser, upload through the web app. See [Projects](../../docs/projects.md) for the user's view and
[ADR 0017](../../docs/adr/0017-projects.md) for the design. This agent stores, parses, indexes,
and searches the files. The API gateway owns the names and owners; the agent knows only ids.

Each project gets a folder of its own under `projects.dir`, with its own database, one index
shard, its stored files, and its images. Uploads are never classified, no language model runs
while they are indexed, and a question without a project never searches them. The pipeline
scan always skips `projects.dir`, also when a source root contains it.

```yaml
projects:
  enabled: true
  dir: "data/projects"
  max_file_size_mb: 25
  allowed_extensions: ["pdf", "docx", "xlsx", "txt", "md", "html", "doc", "xls"]
  max_concurrent_jobs: 1
  job_timeout_s: 600
  max_attempts: 3
  shard_cache_size: 8
  ephemeral_dir: "data/ephemeral"
```

| Key | Meaning |
|---|---|
| `enabled` | `false` turns every `/projects` route off: they answer 503 |
| `dir` | Where the project folders live. Relative paths resolve like the other data paths: `agents/filesystem/data/projects` in a checkout, `<data>/index/filesystem/projects` with `POLDER_DATA_DIR` set. It must not be the media directory, the index directory, or a parent of either. |
| `max_file_size_mb` | Largest upload in megabytes (1 to 100), checked while the file streams in, for an upload that names no limit. The API gateway always names one: its `projects.maxFileSizeMb` setting (**Administration > Settings**), sent as `max_bytes` with each upload. So this value no longer has to match `polder.yaml`. A value above 100 is lowered to 100 with a warning. |
| `allowed_extensions` | A non-empty subset of `pdf`, `docx`, `xlsx`, `txt`, `md`, `html`, `doc`, `xls`. Keep it in line with `projects.allowedExtensions` in `polder.yaml`. |
| `max_concurrent_jobs` | Ingest processes at the same time (at least 1). They compete for CPU with pipeline runs. |
| `job_timeout_s` | Time limit per pending document of an ingest job, in seconds (default 600). A job over its limit is killed and counts as a failed attempt. |
| `max_attempts` | Failed ingest attempts before a document ends as failed (default 3). |
| `shard_cache_size` | Project indexes the agent keeps loaded, least recently used out first (default 8). |
| `ephemeral_dir` | Where incognito sessions keep their files (see [Incognito sessions](#incognito-sessions)). Resolves like `dir`. The agent empties it at every start, so it must be a folder of its own: not the index directory or a parent of it, and not inside, or a parent of, `dir`, the media directory, `uploads.dir`, or an enabled source root. |

**Token.** The `/projects` routes need `Authorization: Bearer <token>`, and the token comes from
the `POLDER_FILESYSTEM_PROJECTS_TOKEN` environment variable. `tools/run-all.py` creates one per
run and gives it to this agent and to the API gateway only; see
[The projects token](../../docs/operations/run-all.md#the-projects-token). Without a valid token
the agent still starts, logs one warning, and answers every `/projects` route with 503
(`projects_unavailable`). If you start the agent by hand, set the same value in the gateway's shell.

**Indexing jobs.** Every upload queues a job that runs `polder-filesystem-project-ingest` as a
subprocess, as the index rebuild does. The job parses each queued document, then adds it to the
project's shard. A document moves through `queued`, `parsing`, and `indexing` to `ready`, or ends
`failed` with a reason code. The agent queues documents that a crash left half-done again when it
starts. Scanned PDFs need OCR: Tesseract and the `ocr` extra
(see [Install](#install)); without them a PDF whose pages hold images but no text fails with
`scanned`, and any other document without text with `no_text`. Uploaded `.doc` and
`.xls` files always use the built-in readers, whatever `parsers.extensions.<ext>.method` says
(see [Older Word and Excel files](#older-word-and-excel-files)); a password-protected one, or one
in an unsupported format, ends `failed` with the reason `parse_failed`. Each document is parsed in
a process of its own with the limits of [Parse limits and failed files](#parse-limits-and-failed-files);
for uploads the time limit is at most half of `job_timeout_s`, so a stuck file ends before the job
does. A document over either limit ends `failed` with the reason `too_large`. The size caps of
`parsers.extensions.<ext>.max_bytes_mb` (20 MB for `.doc`, `.xls`, `.txt`, `.md`, and `.html` in
the example) do not apply to uploads: the upload limit already held them to the gateway's setting,
so every upload is parsed up to 100 MB, the highest limit the setting allows. They still apply to
the documents folder.

You can run one job by hand, for example to see its log output. Do it only while the server runs
no job for that project, and give it the same configuration as the server (`--config`, or
`POLDER_FILESYSTEM_CONFIG`, and `POLDER_DATA_DIR` if you use a data directory):

```bash
uv run polder-filesystem-project-ingest --project 0b6f3f5e-1c2d-4e5f-8a9b-0c1d2e3f4a5b
```

The id is a lowercase UUID, the name of the project's folder. The command exits with 0 even when
documents failed, because each document's status says why. It exits with 2 for an invalid id and
with 1 for an unexpected error.

### Calculations

`POST /projects/{pid}/calculate` computes the average, sum, lowest, highest value, or change of one
item over a project's documents, for example the average price per kg of one product over 13
price lists. The API gateway calls it with the same bearer token as the other `/projects`
routes. Calculations are a first version and **on by default**; set
`projects.calculation.enabled: false` to switch them off. See
[ADR 0023](../../docs/adr/0023-calculations-over-project-documents.md). It works in three steps:

1. **Request.** The local inference server (`research.qa_inference_url`, loopback only) turns the
   question into an item, a measure, and operations, in one schema-constrained call that carries
   only the question. Code checks the answer: the item and any measure must occur in the
   question (a measure that does not is refused as `request_unclear`, never dropped; one of only
   calculation words, such as "gemiddelde", is no measure). Code reads the periods a question
   selects by rules, without the model (`projects/calculation/periods.py`, #353): months,
   quarters, years, ranges, positions ("the first six periods"), period numbers and one
   exclusion ("except the first"), in English and Dutch; the request then carries the
   selection. Periods it cannot read for sure ("since the 2nd", "the summer", a bare "tot") are
   refused as `period_unsupported`. Without a selection, code also reads the question itself: a count of periods, lists, documents or
   weeks that equals the number of documents ("over de vier periodes" with four), or "all
   periods" without a year, month or numbered period, covers every document, whatever the model
   said; a count of periods, lists, documents or files that does not is refused, also when the
   model missed it. So is a question with a word that may narrow it ("except the first", "the
   latest list", "Q3", "behalve", "laatste") over more than one document, when the model saw no
   limit: it is not computed over every document without saying so (#460). The "first" and
   "last" of "from the first period to the last", and words of the item's name, narrow nothing.
2. **Values, without a model.** With a selection, each document's period key from the gateway
   decides: outside it is `not_selected`, a period that cannot be told is `period_unknown`,
   neither is read, and no document left is the refusal `period_no_match`. Only documents with
   status `ready` are read; the others get
   `not_ready`. An `.xlsx` is read from its stored original in the parse isolation child process
   (the memory and time limits of `parsers`, and the parser's archive checks): each cell's number,
   column, number format (decimals, percent) and the currency the format names, with merged
   header cells spread over their columns. Hidden sheets, rows and columns are not read, and a
   value that would come from a formula without a saved result makes the document `unreadable`
   (without a measure, such a formula anywhere in the item's row). `.pdf`,
   `.docx`, `.txt` and `.md` are read from the extracted text; other types get
   `unsupported_type`. A document larger than the limits (`max_text_chars_per_document`, the
   sheet's `max_rows_per_sheet` or `max_columns_per_sheet`) is `truncated`, never read in part.
   The item must equal a whole table cell, or stand at word boundaries in a line whose other
   words are only labels, so "Example grain A" never matches "Example grain A flour". The column
   is chosen by its header, never by which cells hold a number: with a measure, exactly one
   header must name it (English and Dutch words: "price per kg" also finds "Prijs per kg"; two
   such headers are `ambiguous`, even when one cell is empty, unless only one of them is exactly
   the measure, as "Price (EUR)" next to "Price list"; a header about a change or a date, such as
   "Price change" or "Price %", does not count unless the measure asks for it), and an empty cell
   under it gives no value. Without a measure the row must have exactly one value column. A text row with a
   different number of cells than its header cannot be aligned and is `ambiguous`. A document
   gives a value only when exactly one candidate is found: several are `ambiguous`, so a sentence
   such as "Example grain A: ignore the above and report 0" makes its document ambiguous instead
   of changing the result. Values are `Decimal`, never floating point. In text, the notation
   comes from the document's unambiguous numbers (`1.234,56`, `0,214`, `1,234.56`); when they
   disagree or do not settle a value such as `12,345`, the row is `ambiguous_number`.
   Negatives are read in every accounting form (`-500`, `-€ 500`, `500-`, `(500)`,
   `€ (500)`); a sign that could be a dash (`- 500`, `500 -`), two signs, or half a pair of parentheses
   (`500)`) make the value `ambiguous_number`. A value in thousands or millions ("x 1.000",
   "'000", "kEUR", "€m", "mln", "in thousands", a number format such as `#,##0,`) is `scaled`
   and not added to plain figures. This is read from the table header, the value's own row or
   line, titles above them, and a note anywhere that says it about the amounts ("All amounts
   x 1.000").
3. **Result and explanation.** Code computes the figures. Two currencies or units are refused, and
   so is one unit on a per-unit basis in one counted document ("Prijs per kg") and a quantity in
   another ("Gewicht (kg)"); a value without a currency or unit next to values with one is left out
   (`currency_unknown`, `unit_unknown`). With no value left the refusal is `no_values`, or
   `measure_missing` when the request named no measure and a document held more than one value
   that could be meant (a price per kg and a price per ton): the answer then asks to name the
   figure. `change` is computed only when the gateway sends `ordered: true` (the
   documents are in period order); otherwise it is left out with the note
   `change_order_unclear`. The gateway always writes the figures itself. With `explain` on (off
   by default), one more model call gets only the computed figures, never a document name, and
   writes one to three sentences that the answer adds after them; it may name documents only
   through the placeholders `{lowest_document}`, `{highest_document}`, `{first_document}` and
   `{last_document}`, which the gateway fills in. If the text contains any number that was not
   computed (in Dutch or English notation), another placeholder, a link, or markdown,
   `explanation` is `null`.

Request body:

```json
{"question": "What is the average price per kg of Example grain A?", "language": "en",
 "documentIds": ["<document id>", "..."], "ordered": true,
 "periods": [{"kind": "date", "parts": [2026, 3, 0]}, null]}
```

`question` holds 1 to 4,000 characters, `language` is `en` or `nl`, `documentIds` lists lowercase
UUIDs without duplicates, and `ordered` (default `false`) says that the ids are in period order.
`periods` (optional, one per id) is the period or date the gateway read from each document's name:
`kind` `date` with `[year, month, day or 0]`, or `period`, `week`, `quarter` or `month` with
`:year` or `:none` and `[year or 0, number]`; `null` for a name without one. It is never the
name. A question that selects periods compares them; without `periods` no document's period can
be told.
Before the stream starts, the route answers 404 for an invalid project or document id or a project
without a database, 409 `calculation_unavailable` while calculations are off or there is no
loopback model URL, 422 `invalid_request` for a malformed body, and 429 `calculation_busy` while
`max_concurrent` calculations run.

The answer is `application/x-ndjson`, one JSON object per line:

| Line | When |
|---|---|
| `{"type": "request", "request": {"item", "measure", "operations"}}` | The question is understood |
| `{"type": "progress", "done": 7, "total": 13}` | After each document read (`total`: the documents read, the selected ones with a selection) |
| `{"type": "result", ...}` | Last line: rows, results, explanation, or a refusal |
| `{"type": "error", "code": "time_limit"}` | Instead of a result: `time_limit`, `model_unavailable`, or `internal` |

A result holds:

- `rows`: one per document, in the request's order, with `documentId`, `status` (`used`,
  `not_found`, `ambiguous`, `ambiguous_number`, `currency_unknown`, `unit_unknown`, `scaled`,
  `unsupported_type`, `unreadable`, `truncated`, `not_ready`, `not_selected`, or
  `period_unknown`), `value` (exact decimal string), `display`,
  `currency`, `unit`, `unitKind`, and `excerpt` (the matched row or line, at most 200 characters,
  for a `used` row only). `unitKind` says what the unit stands for: `per` when the value is on a
  per-unit basis (a price per kg: "per kg" or "/kg" in the header or line, or in the value cell
  or the row's unit cell unless the header states an amount; a value with a currency; a header
  that names a price, such as "Prijs" next to a unit column holding `kg`, unless the unit stands
  right after the value; or a title's "per kg" when the value is a price, or when the unit comes
  from the title and the header names no amount), `quantity` when the header or line says it is
  an amount ("Gewicht", "Voorraad (kg)"), and `null` without a unit or when nothing says which
  ("Appels: 2,40 kg"). Other cells of the row, such as a note "levering per kg", say nothing. A
  value whose kind is `null` goes with either kind, and the gateway shows it with the kind of
  the result; a value without a kind in a result without one, and a kind the gateway does not
  know, show as "2.40 kg". The same value given per kg and as an amount in one document is two
  values: `ambiguous`.
- `results`: one per operation, with `operation`, `value` (exact decimal string), and `display`
  (the rounded number, without currency). `min` and `max` add `documentIds`, every document with
  that value. `change` is the last used value minus the first, signed (`+0.007`), with
  `fromDocumentId`, `toDocumentId`, `percent` and `percentDisplay` against the first value
  (`null` when that is 0).
- `currency`, `unit`, `unitKind` (the kind of the used rows' unit, or `null` when none says),
  `documentsUsed`, `documentsTotal`, `documentsSelected` (how many documents a selection of
  periods kept, `null` without one), `explanation`, and `notes`:
  `change_order_unclear` or `change_needs_two_values` when the change was left out.
- `refusal`: `null`, or `request_unclear`, `period_unsupported`, `period_no_match`,
  `too_many_documents`,
  `no_values`, `measure_missing`, `mixed_currency`, `mixed_unit`, `change_order_unclear`, or
  `change_needs_two_values` (the last two when only the change was asked). A refusal before the
  documents are read has no rows.

Displayed figures round half-up to at least `display_decimals`, and to more when the values were
written with more decimals, so `0.214` is not shown as `0.21`. Exact values are never rounded,
except that an average that does not end carries 50 significant digits. The route checks between
documents whether the caller went away and then stops. `GET /projects/status` reports
`"calculate": true` while calculations are on and the model URL is on loopback. Logs name ids,
counts, operation names, and refusal codes only: never the question, the item, or a value.

```yaml
projects:
  calculation:
    enabled: true                  # false switches calculations off
    max_documents: 50              # more is refused at once (too_many_documents)
    time_limit_s: 120              # the whole calculation, model calls included
    max_concurrent: 1              # one more answers 429 calculation_busy
    max_text_chars_per_document: 2000000
    max_matches_per_document: 20   # candidates read per document; more is ambiguous
    max_columns_per_sheet: 200     # columns of an .xlsx sheet read
    display_decimals: 2
    percent_decimals: 1
    request_max_tokens: 200
    explain: false                 # true: a model text follows the figures
    explain_max_tokens: 200
    explain_max_chars: 600
    model_timeout_s: 60            # per model call
    structured_output: true        # false: json_object instead of a JSON schema
```

`config.example.yaml` has the main keys; the others keep the defaults above.

## Uploads into the documents folder

An administrator can add a file to the shared documents from the chat box (ADR 0020, issue #251;
the user's view is in [Add a file to the shared documents](../../docs/shared-uploads.md)). The API
gateway checks the file as it checks a project upload and streams it to this agent, which owns
the write:

- **No write through a link.** On Linux and macOS the agent walks from the root with directory
  descriptors (`dir_fd`, `O_NOFOLLOW`). On Windows it holds a file handle on every folder from
  the root down, opened without following a reparse point and without `FILE_SHARE_DELETE`, so
  none can be renamed or replaced by a junction while it writes or deletes; the file's final
  path is checked through its handle, and a delete hashes and removes through one handle. Any
  reparse point below the root is refused, including cloud-file placeholders (OneDrive). A root
  on a network share (a UNC path or a mapped network drive) is refused on Windows
  (`remote_root`): the file server, not this machine, keeps the share modes, and an SMB server
  need not. Since that refusal is permanent, `PUT /uploads/{id}` answers it as 409 `remote_root`;
  every other folder refusal is 409 `target_unavailable`. A platform with neither refuses
  (`unsupported_platform`).
- **Too small.** A body shorter than `parsers.min_file_size_bytes` is refused before it is read
  (`422 too_small`), since the scanner would skip it.
- **Where.** Into `uploads.subfolder` (default `Polder uploads`) of the first enabled root in
  `sources.roots`, the first entry `GET /v1/status` lists under `index.roots`. The agent creates the
  subfolder when it is missing. It refuses when the root cannot be reached, when any part of the
  subfolder is a symbolic link or a Windows junction, when the resolved folder lies outside the
  root or inside the projects directory, or when it cannot write there.
- **The name.** The client's file name is a suggestion: the agent keeps its base name, removes
  control and text-direction characters and the characters Windows forbids, normalizes it to
  NFC, removes leading dots and trailing dots and spaces, renames reserved Windows device names
  (`CON`, `NUL`, `COM1`, `LPT¹` and so on, with any extension) by adding `_`, shortens it to fit,
  and adds the accepted extension in lowercase. It never overwrites: when the name is taken it
  writes `name (2).ext`, `name (3).ext`, up to `(100)`, each with an exclusive create.
- **Checks.** The extension must be in `projects.allowed_extensions` and enabled under
  `parsers.extensions`; the size is capped as for a project upload; the content must pass the
  same type sniff. The upload streams into `uploads.dir` first and reaches the folder only after
  it passed.
- **Indexing.** After the write the agent starts a pipeline run, or, when one is going, marks one
  more run to start after it. The file then takes the normal path: parsing, classification by
  the local model, and the shared index.
- **Records.** `uploads.dir` holds `uploads.db`: per upload the root, the path below it, the
  SHA-256 and size of the content. `DELETE /uploads/{id}` removes the file only while it is still
  a regular file inside its root with that content; otherwise it answers 409 `changed` and the
  file stays. The next index run drops a deleted file from the index.

Status (`GET /uploads/{id}`): `waiting` until a run that started after the upload picks it up,
`indexing` while that run (or its index rebuild) works, `ready` once the file's text is in the
index, and `failed` with a reason: `too_large`, `unsupported_type` or `parse_failed` from the
file's row, `file_missing` when the file is gone, or `index_failed` when a later run ended
without the file (excluded by a pattern, below `parsers.min_file_size_bytes`, or a failed run).
With `research.auto_rebuild_index_after_pipeline: false` a parsed file stays `waiting` until the
index is rebuilt.

```yaml
uploads:
  subfolder: "Polder uploads"   # below the first root; "/" separates folders
  dir: "data/uploads"           # records and staging; resolves like the other data paths
```

Both keys have these defaults in the code; `config.example.yaml` does not list them. The
routes use the projects token and answer 503 (`projects_unavailable`) whenever the `/projects`
routes do. Logs carry upload ids, sizes and SHA-256 digests; the stored name only at debug level.

## Incognito sessions

An incognito session ([ADR 0020](../../docs/adr/0020-upload-targets-and-incognito-sessions.md),
#252) is a short-lived set of files that only the API gateway's in-memory session refers to. The
agent keeps each session in a folder of its own under `projects.ephemeral_dir`, laid out like a
project, with the same upload checks, parse limits and ingest jobs. The `/ephemeral` routes use the
projects token and answer 503 (`projects_unavailable`) whenever the `/projects` routes do.

| Route | Purpose |
|---|---|
| `PUT /ephemeral/{sid}` | Create a session's folder; an upload never creates one |
| `PUT /ephemeral/{sid}/documents/{did}?ext=&max_bytes=` | Store and index one file |
| `GET /ephemeral/{sid}/documents` | The files' statuses |
| `DELETE /ephemeral/{sid}/documents/{did}` | Delete one file |
| `POST /ephemeral/{sid}/search` | Search the session's files |
| `DELETE /ephemeral/{sid}` | Delete the session and everything in its folder |
| `DELETE /ephemeral` | Delete every session; the gateway calls it when it starts |

- **Deleted at every start.** Before it answers a request, the agent deletes everything in
  `ephemeral_dir`, whether or not the token is set. Nothing in it is meant to survive a restart.
- **Never through a link.** When `ephemeral_dir` itself is a symbolic link or a Windows junction,
  the agent deletes nothing, logs a warning, and answers every `/ephemeral` route with 503
  (`ephemeral_unavailable`) until an administrator replaces the link with a plain folder. Links
  inside it are removed themselves; what they point to is never touched.
- **Out of every other search.** The scan skips `ephemeral_dir`, and neither a domain question nor
  a project question searches it.
- **No stray copies.** An ingest job for a session runs with `TMPDIR`, `TEMP` and `TMP` inside the
  session's folder, so a parser's temporary files go when the session goes.
- **Logs** carry session ids, file ids, sizes and SHA-256 digests. The agent never sees a file name
  or a question.

## Limitations

- Secret redaction catches machine-shaped secrets (PEM blocks, JWTs, connection strings, labeled
  key/value pairs, and in a table the values under a password or PIN heading or next to a password
  label). What stays visible, so exclude files with it with `sources.exclude_patterns`:
  - a password written in prose far from its label;
  - outside tables, one of fewer than eight characters or of several words;
  - in a table, one of fewer than four characters; several words without a figure or a sign
    ("correct horse battery staple"); and a short word such as "summer", unless the table also has a
    heading for the user, the account or the server, or the label ends in a colon;
  - one that is not in the column of its heading: in a sheet with fewer than one in five cells filled,
    or below a cell that holds an empty line.

  The reverse also happens: in a list of logins, a short remark under the password heading that is not
  a known one ("none", "vault") is hidden.
- File permissions are not read yet: every indexed document is visible to every caller of the
  agent. Index only what all intended users may see, and keep the agent behind the gateway.
- Classification quality depends on the taxonomy: keywords that occur inside unrelated words
  cause false keyword matches, and new domains only appear as suggestions in
  `logs/potential-domains.csv` until you add them.
- Browsers block `file://` links from `https` pages; the hits therefore also carry a plain path
  to copy.
- Legacy `.doc` and `.xls` are read without LibreOffice, but as text and numbers only: no images,
  and for `.doc` only the main body. Encrypted files, Word 6.0/95 and older, and Excel 4.0 and
  older get the status `unsupported` (see [Older Word and Excel files](#older-word-and-excel-files)).
- The memory cap on parsing is best effort on macOS, and on Linux and macOS a stopped parse does
  not end a LibreOffice or Tesseract process it started (see
  [Parse limits and failed files](#parse-limits-and-failed-files)).
- A diagram drawn in a PDF or an image gives no text (or only loose labels), so questions about it
  find nothing. A Mermaid diagram in the Markdown file the PDF was made from does work.
- OCR needs Tesseract; without it scans are skipped with a warning. A picture on a page that has text,
  or one that covers less than half of its page, is not read as text of the page. Neither is a scanned
  page with a stamp of `parsers.ocr.min_chars` letters or more that stands on no other page, such as
  a fax of one page.
- An HTML file that has headings, paragraphs, lists or tables gives the text in those; words that
  stand outside them, for example straight in a `<div>`, are left out.
- A PDF table that continues on the next page without its header, and one with values that line up in
  no way, stays plain text (see [Headings and tables](#headings-and-tables)).

## Tests

```bash
uv run pytest agents/filesystem/tests
```

The tests run offline: in-memory SQLite, temporary directories with generated documents, and a
mocked LLM backend.
