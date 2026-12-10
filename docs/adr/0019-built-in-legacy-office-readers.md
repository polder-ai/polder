# 0019. Built-in readers for legacy Word and Excel files

- **Status:** Accepted
- **Date:** 2026-12-07

## Context

The filesystem agent read the legacy `.doc` and `.xls` formats only through LibreOffice. It started
`soffice` headless, converted the file to `.docx` or `.xlsx`, and parsed the result. This had
three problems.

- **A default install could not read these files.** LibreOffice is not part of Polder. Nothing
  checked for it up front, and the code default for `parsers.libreoffice_path` is empty. On a
  computer without LibreOffice, each `.doc` and `.xls` failed on its own.
- **Failed files were retried on every run.** A failed parse became an `error` row without a parser
  version, so every run parsed the file again and logged the same warning. An encrypted file or a
  Word 95 file can never succeed, so a folder with a few hundred of them filled the log on every run.
  The agent README said such files were "skipped with a warning". They were error rows.
- **Projects could not accept them.** An upload comes from any signed-in user over the network.
  [ADR 0017](0017-projects.md) left `.doc` and `.xls` out because they needed LibreOffice, and
  Polder does not run an office suite on uploaded files.

We considered shipping LibreOffice in the bundle so that these files work everywhere. The reasons
against it:

- **Size.** We estimate about 300 to 350 MB to download and about 1 GB installed, for each operating
  system and architecture. This is an estimate, not a measurement. Each runtime in the bundle today
  is 25 to 80 MB.
- **License.** LibreOffice is MPL-2.0, with LGPLv3+ parts and many bundled libraries. Redistribution
  is allowed, but every notice would go into the license manifest, and the copyleft parts would
  need a review under the dependency rules of [ADR 0002](0002-apache-2-license-and-dco.md).
- **Security releases.** An office suite that parses untrusted files has a steady stream of
  vulnerabilities. Bundling it makes each LibreOffice security release a Polder release, on every
  target.
- **macOS.** Notarization needs every Mach-O binary signed with the hardened runtime. Re-signing
  the many LibreOffice binaries would make Polder the signer of their code
  ([ADR 0014](0014-signing-and-distribution.md)).

A maintainer also pointed out that some installations already have LibreOffice, and that an
administrator could switch it on.

## Decision

Polder reads `.doc` and `.xls` with **built-in, pure-Python readers**. It does not bundle or
download LibreOffice.

**The readers**

- **`.doc`:** Word 97 and newer. `olefile` (BSD-2-Clause) opens the compound file, and a small
  reader in `processor/legacy_office.py` walks the Word piece table. It returns the text of the
  main body only: no headers, footers, footnotes, comments, or text boxes. Like the `.docx` route,
  it leaves out the text of tracked deletions and keeps hidden text. It does not read styles, so a
  character style that marks deletion is not seen. If the formatting tables are damaged, it keeps
  all text, deleted text included, instead of dropping the document.
- **`.xls`:** Excel 5.0 and newer (BIFF5 and BIFF8). A reader of Polder's own, on top of `olefile`,
  makes one pass over the workbook records. It reads shared strings, numbers, cached formula
  results (text, number, boolean, and error), and dates in the 1900 and 1904 date systems with
  built-in and custom date formats, and it handles BIFF5 code pages. It skips the records it does
  not need (hyperlinks, cell notes, drawing objects, defined names, and charts) without parsing
  them. The text has the same layout as the `.xlsx` reader's output: `[sheet: name]` blocks.
- **Text and numbers only.** The readers harvest no images and run no OCR on embedded pictures.
- **`olefile` is the only new dependency** of the filesystem agent. It is pure Python and small. Its
  license is listed in `THIRD-PARTY-LICENSES.md`.
- **The input is untrusted.** The reader checks every size, count, and offset it takes from the file
  before it allocates or loops, runs `olefile` in strict mode, stops after a time limit, and turns
  anything malformed into a parse error. It never starts another program.
- **Hard limits refuse hostile files.** A compound file may hold at most 8192 directory entries,
  a workbook at most 4096 sheets, and a worksheet at most 5,000,000 cells, counted as the cells
  it keeps (present in the file and within the row cap), not as a padded grid. Overlapping worksheets and malformed or truncated
  records, including records that run past the end of the stream, count as damage. Cells beyond
  column 255 are skipped, and a number format longer than Excel's own limit of 255 characters is
  read as "not a date" without being examined. The text of one document or workbook is cut at
  10 million characters. The example configuration caps `.doc` and `.xls` files at 20 MB.
- **The own reader is bounded by its own limits.** Polder's code does all the parsing, so the limits
  above and a deadline that every loop over file-controlled counts checks cover the whole parse.
  No third-party parsing code runs on the workbook records.
- **No process-level backstop yet.** The limits above live in the reader. A hard time and memory
  limit per parse, for every parser, is
  [#244](https://github.com/polder-ai/polder/issues/244).
- **A `.doc` or `.xls` that is really a `.docx` or `.xlsx`** goes to the OOXML parser.

**A status for files Polder cannot read**

- **New file status `unsupported`,** for files that are intact but in a format the readers do not
  handle: password-protected (encrypted) `.doc`, `.xls`, `.docx`, and `.xlsx`; Word 6.0/95 and
  older; Excel 4.0 and older; and RTF or HTML saved with a `.doc` or `.xls` extension.
- **Stored with the parser version,** like a parsed file. The agent tries the file again only when
  the file or the parser version changes. A file that was indexed and becomes unsupported leaves the
  index, and its earlier archived versions (used by rollback) and image references are removed, so
  no old text or images of it stay available.
- **One summary line per run,** at INFO level, with counts by reason and no file names, instead of
  one warning per file. The `Pipeline done` line ends its partition with `, N unsupported`.
- **A damaged file stays an `error`,** as before.

**LibreOffice stays available as an opt-in**

- `parsers.extensions.doc.method` and `parsers.extensions.xls.method` default to `native`. The
  value `libreoffice` keeps the old pre-conversion, which also harvests images. It needs
  `parsers.libreoffice_path`. If that path is empty or not found, the agent logs one warning per
  process and uses the built-in reader.
- `method` accepts only `native` and `libreoffice`.
- Polder does not detect LibreOffice by itself. Detection, validation and an administrator switch
  are in [ADR 0021](0021-installed-libreoffice-opt-in.md)
  ([#239](https://github.com/polder-ai/polder/issues/239)).

**Projects**

- **`doc` and `xls` join the project file types** (`PROJECT_DOCUMENT_EXTENSIONS` in
  `@polder-ai/shared-types`). This amends the allow-list of [ADR 0017](0017-projects.md).
- **Uploads never use LibreOffice.** Projects always parse with the built-in readers, whatever
  `method` says.
- **The gateway checks the content.** A `.doc` must be a compound file with a `WordDocument`
  stream, and an `.xls` one with a `Workbook` or `Book` stream. A `.doc` that is really a `.docx`
  is refused at upload. The agent runs the same check.
- **An unsupported upload ends `failed`** with the reason `parse_failed`.
- **The default list grows** to `pdf, docx, xlsx, txt, md, html, doc, xls`. A configuration that
  sets `projects.allowedExtensions` itself keeps its list until the administrator adds `doc` and
  `xls`, with one exception (#306): exactly the list that beta.1 and beta.2 shipped, in the same
  order, counts as unchanged and gets the new default, because first setup copied it into every
  install.

**Parser versions** of `doc` and `xls` go from 5 to 6.

## Consequences

- A default install indexes `.doc` and `.xls` offline on Windows, macOS, and Linux, without
  installing anything.
- Output changes for these files. They lose the image markers of the LibreOffice route, and a
  `.doc` holds the main body only. On upgrade, every existing `.doc` and `.xls` is parsed once
  more. An installation that used LibreOffice and wants its images keeps `method: libreoffice` in
  its own `config.yaml` before the first run after the upgrade; the example configuration now says
  `native`.
- Unreadable files no longer fill the log on every run, and they cost no parse time after the
  first. The cost is a new status that tools reading the `files` table must know; the agent's
  statistics count unsupported files separately from errors.
- Encrypted files stay unreadable with either method, because LibreOffice does not open them
  without the password. For the other reasons, the summary line says that LibreOffice may read
  the files. We did not verify that for every format.
- Polder ships no LibreOffice code and no extra security release duty. An administrator who sets
  `method: libreoffice` takes responsibility for that installation.
- Two small parsers handle untrusted input in the agent process pool. Their limits are constants in
  the module. The offline tests use small synthetic files, so files written by many real Office
  versions are not verified.
- Changing `method` does not bump the parser version. Files that did not change keep the text of
  the earlier method until the next parser version or a change to the file.

## Alternatives considered

- **Bundle LibreOffice.** Rejected for the size, license, security-release, and macOS signing
  reasons above.
- **Keep LibreOffice as the only reader.** Rejected: a default install cannot read these files, and
  projects can never accept them.
- **Download LibreOffice when needed.** Rejected: the network policy allows models that the user
  fetches through setup, not an office suite
  ([ADR 0008](0008-network-policy-and-model-provisioning.md)).
- **Detect an installed LibreOffice and switch it on from the settings.** Deferred to
  [#239](https://github.com/polder-ai/polder/issues/239), where it is an opt-in on top of the
  built-in readers, with its own validation and hardening.
- **Read `.xls` with `xlrd`.** Considered and dropped. Part of its code carries an old four-clause
  BSD license, with an advertising and acknowledgment clause that the project's dependency review
  does not allow. A security review also found parsing costs inside `xlrd` that the reader's own
  limits could not bound. Polder reads the workbook itself instead.
- **Skip `.doc` and `.xls` and ask users to convert them.** Rejected: the common case, text and
  numbers, is covered by small pure-Python readers.
