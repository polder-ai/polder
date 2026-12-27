# Known issues

This page lists limitations of the current `main` branch that we know about and have not fixed. It
describes what the code and the docs say today, and it changes as work lands. Planned work is on
the [roadmap](roadmap.md).

Found something that is not here? Open a "Beta test report" and attach a diagnostics report. See
[Reporting a problem](operations/reporting-a-problem.md). For a message you can see, look in
[Troubleshooting](troubleshooting.md) first.

## Platforms and hardware

- **Only one profile has been run end to end.** The quickstart is verified with the `cpu-16gb`
  profile on macOS (Apple Silicon) and on Windows 11 (x86-64). The language models of
  `apple-silicon-16gb`, `apple-silicon-32gb`, `apple-silicon-48gb`, and `apple-silicon-64gb` are
  measured on one 64 GB Mac only. Speed on a Mac with 16, 32, or 48 GB is unverified.
  `amd-unified-64gb`, `cpu-32gb` and `cpu-48gb` are measured on one Windows 11 laptop (Ryzen AI
  Max+ PRO 395, 128 GB), not on Linux. That processor has more memory bandwidth than most
  computers with 32 or 48 GB, so expect the CPU profiles to be slower on yours. `cpu-48gb` has not
  been run on a computer with 48 GB: Polder can take about 40 GB there, so close other large apps.
  A Mac with 8 GB has no serving profile: it falls back to
  `cpu-16gb` with a warning, so use Polder in the browser against a serving machine. See
  [System profiles](https://github.com/polder-ai/polder/blob/main/profiles/README.md).
- **Linux is best effort.** There is no download for Linux, and the quickstart has not been
  verified there. CI runs the Python and TypeScript checks there.
- **Hardware detection has open measurements.** An AMD Ryzen AI Max is measured on Windows with a
  UMA frame buffer of 32 GB and of 64 GB. Still to be measured on real machines: other frame
  buffer sizes, the memory that Linux reports there, and whether `--list-devices` reports
  `uma: 1` there on Linux. If `--profile auto` recommends a surprising profile, say so in a
  report. See
  [Hardware detection](operations/hardware-detection.md#measured-uma-frame-buffer-size-on-an-amd-ryzen-ai-max).
- **Polder may stop when you close its window on Windows.** `polder start` can run inside a job
  that ends its children when the window closes, for example under `uv run` or a tool that keeps
  its children in a job. The launcher and a clean stop passed on Windows 11 in a checkout and in a
  bundle, but this case is not verified on every setup. If Polder warns that it could not start
  outside the window's job, keep the window open. See
  [ADR 0015](adr/0015-process-model-and-stop-protocol.md) and
  [Troubleshooting](troubleshooting.md#warning-polder-could-not-be-started-outside-this-windows-job-it-may-stop-when-this-window-closes).
- **Owner-only files on Windows were checked on one machine.** On a Windows 11 test machine, the
  admin token, the run file, and the data folders grant only your account, and an interrupted model
  download resumes. On other machines, and for later changes, only the tests cover them. See
  [#52](https://github.com/polder-ai/polder/issues/52) and
  [#49](https://github.com/polder-ai/polder/issues/49).
- **A download over a network share starts over.** A file system that reports no file id cannot
  resume a model download. See [Model downloads](operations/model-downloads.md).

## Installation

- **The downloads are not signed.** Windows warns you the first time you open Polder, and Smart
  App Control can block it outright. On macOS you must remove the quarantine mark with one
  Terminal command before the first start. The [install guide](install.md) shows how. Signing is
  planned: see the [roadmap](roadmap.md) and
  [ADR 0014](adr/0014-signing-and-distribution.md).
- **No Microsoft Defender scan of the Windows bundle has been recorded.** The Windows test of the
  Node.js 26 bundle ran on a machine where Defender was not the active antivirus. If your antivirus
  blocks or quarantines a file in the install folder, say which file in a report. See
  [#164](https://github.com/polder-ai/polder/issues/164).
- **There is no installer, and no download for Linux.** A bundle is a ZIP that you extract and
  start, for Windows 11 (x86-64) and macOS on Apple silicon. On Linux, and for development, you
  still need Git, Python 3.12, uv, Node.js 26 LTS with pnpm (`npm install -g pnpm@<version>`;
  Node.js 22 and 24 can use Corepack instead), and a C/C++ toolchain for one native Node module.
- **After setup, the profile and the models cannot be changed in the browser.** Stop Polder,
  remove `state.json` in the data folder and start again; the [setup wizard](operations/setup-wizard.md)
  opens. A profile change does not warn that the index must be rebuilt.

## Answers and sources

- **A small model sometimes answers without a citation.** With the default 4B-parameter model,
  fusion can end up with an answer that cites no source. The web app marks such an answer with a
  note to check it before you rely on it. `tools/eval_citations.py` measures how often this
  happens on your own questions. See the
  [fusion service](https://github.com/polder-ai/polder/blob/main/services/fusion/README.md).
- **The sources panel shows the file's path on the machine that indexed it.** For file-share
  answers the panel shows the path with a copy button. Unless you map it, that is the server's own
  directory layout. Set `links.path_map` in the filesystem agent's `config.yaml` to show the share
  path your users know.
- **A diagram in a PDF or an image is not read.** Polder reads the text layer of a PDF, so a
  diagram drawn in it gives no text or only loose labels. When the PDF was made from a Markdown
  file with a Mermaid diagram, add that file next to it. See [Diagrams in answers](diagrams.md).

## Indexing

- **Scans are read with limits.** The release bundle reads scans in Dutch and English (OCR). It reads
  a PDF this way only when none of its pages has text, and then the first 10 pages: a scanned page
  between pages with text is not read, and neither is a picture in a PDF that has text. Tables in a
  scan become plain lines. See [Scanned PDFs](projects.md#scanned-pdfs).
- **After an update from 0.1, scans are read as English until you choose the documents folder
  again.** An update keeps the documents agent's configuration, and that of 0.1 names only English.
  [Install](install.md#update) says how to add Dutch before the first indexing run.
- **Changed chunk settings do not rebuild unchanged files.** The indexer rebuilds a shard when a
  file changed or the embedding version is older. It does not look at `chunk_max_chars`,
  `chunk_overlap_chars`, `chunk_pack_chars`, `chunk_diagram_max_chars`, or `chunk_context` in the
  `embeddings` section. After you change one, run `uv run polder-filesystem-rebuild-index --force-full` with
  `POLDER_PROFILE` set. That embeds every chunk of every shard again, which can take long on a CPU.
- **A changed embedding model does not start a rebuild on its own.** After you change
  `embeddings.model`, run the `rebuild-index` command of each agent with `--force-full`, for example
  `uv run polder-filesystem-rebuild-index --force-full`. Until then the agent logs a warning when it
  loads a shard of the previous model, and its search results are unreliable. A shard last written
  by 0.1.0 or older does not name its model, so there is no warning for it. The index of a project
  is rebuilt at its next upload, but not when 0.1.0 or older wrote it last: make such a project
  again.
- **Older Word and Excel files give text and numbers only.** The built-in readers for `.doc` and
  `.xls` extract no images, and for a `.doc` only the main body. Password-protected files, Word
  6.0/95 and older, and Excel 4.0 and older get the status `unsupported`. The old LibreOffice
  conversion, which also harvested images, is still available as an opt-in: an installed
  LibreOffice can be found, checked, and switched on under Administration > Settings > Older
  Office files, or with `python -m polder_sdk.libreoffice` (the next indexing run reads the stored
  `.doc` and `.xls` files again when you switch). See the
  [filesystem agent README](https://github.com/polder-ai/polder/blob/main/agents/filesystem/README.md#older-word-and-excel-files)
  and [ADR 0021](adr/0021-installed-libreoffice-opt-in.md).

## Projects

- **Text files in a project must be UTF-8.** A `.txt`, `.md`, or `.html` file in another encoding,
  including UTF-16, is refused with "The content of the file does not match its file type".
  Save the file as UTF-8 and upload it again. See [Projects](projects.md).
- **Project files are not read again.** A scan that you added before Polder could read it, or while
  OCR was switched off, stays failed: add the file again. See
  [Scanned PDFs](projects.md#scanned-pdfs).
- **Deleting a project has not been checked on Windows.** Windows refuses to delete a folder
  while a program holds a file in it. The agent keeps its database connections short and retries
  the removal, but nobody has run it on real hardware yet. If a delete fails there, try it again
  and report it.
- **OCR and embedding quality are not measured for projects.** The tests run offline with
  generated documents, so how well your own scans and languages index is untested.
