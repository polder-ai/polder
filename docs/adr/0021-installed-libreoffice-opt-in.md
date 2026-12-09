# 0021. An installed LibreOffice as an opt-in

- **Status:** Accepted
- **Date:** 2026-12-09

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
  `soffice --version` once: an argument list, no shell, a private throwaway profile, no
  `PYTHONHOME` or `PYTHONPATH`, a time limit, and the whole process tree ended on timeout. The
  answer must read `LibreOffice <version>`. Only a program that passes is stored.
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

## Consequences

- An administrator who switches LibreOffice on takes responsibility for that installation and its
  security updates. Polder checks that the program is what it says it is, not that it is current.
- The agent trusts what only the owner of the Polder user account can write: the choice file and
  the program. Another user of the computer cannot swap either, on macOS and Linux. On Windows
  the check does not read access control lists.
- Not done yet: a minimum version, reading the version without starting the program (the doctor
  check), re-parsing the `.doc` and `.xls` files that earlier runs stored (the parser version does
  not depend on the reader), seeding the profile with macro security "very high" and link updates
  "never", the Administration and setup wizard screens, and the `--norestore --nolockcheck
  --nodefault` flags on conversions.

## Alternatives considered

- **Write the path into `config.yaml`.** Rejected: it would make setup treat the file as edited
  and need a new pinned digest of the example.
- **Bundle or download LibreOffice.** Rejected in ADR 0019.
- **Accept any executable name or a relative path.** Rejected: the administrator's typed text would
  decide which program runs.
