# Known issues

This page lists limitations of the current `main` branch that we know about and have not fixed. It
describes what the code and the docs say today, and it changes as work lands. Planned work is on
the [roadmap](roadmap.md).

Found something that is not here? Open a "Beta test report" and attach a diagnostics report. See
[Reporting a problem](operations/reporting-a-problem.md). For a message you can see, look in
[Troubleshooting](troubleshooting.md) first.

## Platforms and hardware

- **Only one profile has been run end to end.** The quickstart is verified with the `cpu-16gb`
  profile on macOS (Apple Silicon) and on Windows 11 (x86-64). The `apple-silicon-32gb` profile
  has no measurements yet, and the numbers in `amd-unified-64gb` come from one community machine
  that the maintainers have not verified. See
  [System profiles](https://github.com/polder-ai/polder/blob/main/profiles/README.md).
- **Linux is best effort.** The quickstart has not been verified on Linux. CI runs the Python and
  TypeScript checks there.
- **Hardware detection has open measurements.** An AMD Ryzen AI Max is measured on Windows with a
  UMA frame buffer of 32 GB and of 64 GB. Still to be measured on real machines: other frame
  buffer sizes, the memory that Linux reports there, and whether `--list-devices` reports
  `uma: 1` there on Linux. If `--profile auto` recommends a surprising profile, say so in a
  report. See
  [Hardware detection](operations/hardware-detection.md#measured-uma-frame-buffer-size-on-an-amd-ryzen-ai-max).
- **The launcher and the stop protocol are not verified on Windows.** `polder start` runs under
  `uv run`, which may keep its children in a job that ends when the window closes. If Polder warns
  that it could not start outside the window's job, keep the window open. See
  [ADR 0015](adr/0015-process-model-and-stop-protocol.md) and
  [Troubleshooting](troubleshooting.md#warning-polder-could-not-be-started-outside-this-windows-job-it-may-stop-when-this-window-closes).
- **Owner-only files on Windows have not been checked on real hardware.** The admin token and the
  run file get an owner-only access list through `icacls`, and an interrupted model download
  resumes by file id. Both have tests, and
  [#52](https://github.com/polder-ai/polder/issues/52) tracks the check on Windows 11 and macOS.
- **A download over a network share starts over.** A file system that reports no file id cannot
  resume a model download. See [Model downloads](operations/model-downloads.md).

## Installation

- **There is no installer yet.** You still need Git, Python 3.12, uv, Node.js 24 LTS with
  Corepack, and a C/C++ toolchain for one native Node module. A bundle per operating system is
  tracked in [#49](https://github.com/polder-ai/polder/issues/49).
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

## Indexing

- **Changed chunk settings do not rebuild unchanged files.** The indexer rebuilds a shard when a
  file changed or the embedding version is older. It does not look at `chunk_max_chars`,
  `chunk_overlap_chars`, or `chunk_pack_chars` in the `embeddings` section. After you change one,
  run `uv run polder-filesystem-rebuild-index --force-full` with `POLDER_PROFILE` set. Chunks
  with unchanged text keep their vectors.

## Dependencies

- **`pnpm audit --prod` reports two moderate advisories** in `glob` and `minimatch`, through
  `typeorm`. The fix is a major upgrade of `typeorm`. See the Security notes in the
  [changelog](https://github.com/polder-ai/polder/blob/main/CHANGELOG.md).
