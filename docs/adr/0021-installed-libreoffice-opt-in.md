# 0021. An installed LibreOffice as an opt-in

- **Status:** Accepted, amended by [0022](0022-libreoffice-runs-without-network.md)
- **Date:** 2026-12-09

> **Amended:** a live test showed that the profile settings alone don't stop LibreOffice from
> fetching what a document links to. LibreOffice now runs only behind an operating-system network
> block, and only for real Word 97 and Excel files; where Polder can't set up the block (Windows,
> Linux without bubblewrap), LibreOffice isn't used. See
> [ADR 0022](0022-libreoffice-runs-without-network.md).

## Context

[ADR 0019](0019-built-in-legacy-office-readers.md) gave Polder built-in readers for `.doc` and
`.xls` and kept LibreOffice as an opt-in that needs a hand-edited `parsers.libreoffice_path`. A
LibreOffice reads more than the built-in readers: images, Word 6.0/95, some more damaged files.
Nothing detected it or checked the path
([#239](https://github.com/polder-ai/polder/issues/239)). The reasons against shipping it
(size, license, security releases, macOS signing) still hold.

## Decision

**Polder never ships or downloads LibreOffice. It uses an installed LibreOffice only when an
administrator switches it on, after detecting and validating it, never for uploads, and in a
per-process profile.**

- **Detection** reads file metadata only, in the standard places of the operating system:
  `/Applications` and `~/Applications` on macOS, `Program Files` on Windows, `PATH`,
  `/usr/lib/libreoffice`, `/usr/lib64/libreoffice` and `/opt/libreoffice*` on Linux. A typed path
  is the fallback. Relative `PATH` entries are skipped.
- **Validation** (`polder_sdk.libreoffice`). The path must be absolute and lead, after links are
  resolved, to an executable regular file named `soffice`, `soffice.exe` or `soffice.bin`, not on a
  network share. On macOS and Linux the file and its folder must belong to root or the user, the
  file must not be writable by its group or others, and the folder not by others. Then Polder runs
  `soffice --version` once: an argument list, no shell, a private throwaway profile with the
  hardening settings below, an allowlisted environment, a time limit, and the whole process tree
  ended on timeout. The answer must read `LibreOffice <version>`. Only a program that passes is
  stored. The name check applies to the real file as well as to the path that was typed, so a link
  called `soffice` to another program is refused.
- **Hardening of every run** (the version check and each conversion):
  - The profile gets `user/registrymodifications.xcu` before first use (one helper,
    `write_profile_settings`): macro security level 3 (very high), macro execution disabled,
    untrusted referer links blocked, link updates in Writer and Calc set to "never", and formula
    recalculation on load set to "never" for OOXML and ODF files. The conversion rewrites the file
    before every use.
  - The program gets an allowlisted environment: `PATH`, `HOME`/`USERPROFILE`, `APPDATA`,
    `LOCALAPPDATA`, `TMP`/`TEMP`/`TMPDIR`, `LANG`, `LANGUAGE`, `LC_*`, `SystemRoot`,
    `SystemDrive`, `WINDIR`, `PATHEXT`. No `HTTP_PROXY`, `HTTPS_PROXY`, `ALL_PROXY` or
    `NO_PROXY`, no tokens, no `PYTHONHOME` or `PYTHONPATH`.
  - Conversions pass `--headless --norestore --nolockcheck --nodefault --nologo`, run from the
    private temporary folder, and have a 120 s limit (`CONVERT_TIMEOUT_S`).
  - The program starts in its own session (POSIX) or process group (Windows). On a timeout the
    whole tree is ended (`end_process_tree`: the process group on POSIX, `taskkill /T /F` on
    Windows), so a `soffice.bin` child cannot outlive the conversion.

    > **Update (2026-12-27):** On macOS and Linux the program now starts in its own process group
    > inside the agent's session, so the cleanup of
    > [ADR 0016](0016-cleanup-after-a-supervisor-crash.md) finds it after run-all was killed
    > ([#459](https://github.com/polder-ai/polder/issues/459)). The timeout still ends exactly
    > that group. An agent command run from a terminal still gives LibreOffice a session of its
    > own: a program that shares a terminal can type into it, and so start something outside the
    > network block of [ADR 0022](0022-libreoffice-runs-without-network.md). The cleanup does not
    > cover runs from a terminal anyway. Finding LibreOffice by a run marker instead was
    > rejected: it needs a second way to recognize a process, next to the session.
- **The choice is stored next to the agent's `config.yaml`,** in `libreoffice.json`, not in
  `config.yaml`. Setup recognizes an untouched agent config by its bytes
  (`tools/setup_jobs.py`), so an edit would make the documents-folder step refuse the file, and
  the example's digest would need pinning again. `enabled: true` makes the agent use LibreOffice
  for `doc` and `xls`; `enabled: false` makes it use the built-in readers whatever `config.yaml`
  says; no file leaves `config.yaml` in charge, so `parsers.libreoffice_path` and
  `parsers.extensions.<ext>.method` keep working. A damaged file is ignored with a warning.
- **The agent checks the program again before every conversion** (the static part of the
  validation, without starting it). A program that was replaced, moved or made writable after the
  choice is refused, and the built-in reader runs after one warning per process. The same check
  applies to a hand-edited `parsers.libreoffice_path`; a bare `soffice` is still looked up on
  `PATH`.
- **A failed conversion falls back to the built-in reader,** which reads the file or names why it
  cannot (encrypted, Word 95).
- **Uploads never use LibreOffice,** as ADR 0019 says: the project parsers always use `native`.
- **The setup jobs** `find-libreoffice` (read-only) and `libreoffice` (`enabled`, `path`) run
  through run-all and restart the documents agent; `python -m polder_sdk.libreoffice` does the same
  from a command line.
- **The gateway and the Administration screen** reach those jobs through
  `POST /api/setup/libreoffice/find` and `POST /api/setup/libreoffice`, with the same guards as
  every setup route: single-user mode only (404 under sign-in), loopback Host and trusted Origin,
  the admin cookie, JSON only. The gateway parses the body strictly (`enabled` is a boolean; a
  `path` only with `true`, absolute, at most 1024 characters, named `soffice`, `soffice.exe` or
  `soffice.bin`) and cuts the job results down to the contract in `packages/shared-types`, so a
  path or a version that breaks the rules never reaches the page. The job validates the program
  again. **Administration > Settings > Older Office files** lists what the search found, turns
  the choice on or off, and says whether the agent restarted; a failed restart fails the job
  (`progress.step: restart`) while the choice is saved. Under sign-in the section is not shown.
  The setup wizard's documents step only points to that section in one line; it neither
  searches nor switches.

## Consequences

- An administrator who switches LibreOffice on takes responsibility for that installation and its
  security updates. Polder checks that the program is what it says it is, not that it is current.
- The agent trusts what only the owner of the Polder user account can write: the choice file and
  the program. Another user of the computer cannot swap either, on macOS and Linux. On Windows
  the check does not read access control lists.
- Not done yet: a minimum version, reading the version without starting the program (the doctor
  check), re-parsing the `.doc` and `.xls` files that earlier runs stored (the parser version does
  not depend on the reader), and sweeping stale `fsagent-lo-profile-*` folders that a killed
  worker leaves in the temporary folder (the agent
  has no start-up hook that knows no other worker is still using one).
- The registry key names in the profile settings come from the documented LibreOffice
  configuration schema and were not verified against a live LibreOffice run, and no network
  monitor has watched a conversion of a document that links to a remote resource. **Still to do by
  hand before the opt-in is called safe:** convert a `.doc` with a macro, a `.xls` with an external
  link and a remote image, with a network monitor on the machine, and confirm that no connection
  is opened and no macro runs. The network part is answered by
  [ADR 0022](0022-libreoffice-runs-without-network.md), which was verified live.

## Alternatives considered

- **Write the path into `config.yaml`.** Rejected: it would make setup treat the file as edited
  and need a new pinned digest of the example.
- **Bundle or download LibreOffice.** Rejected in ADR 0019.
- **Accept any executable name or a relative path.** Rejected: the administrator's typed text would
  decide which program runs.
