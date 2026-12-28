# 0029. The release bundle ships Tesseract, compiled from pinned source

- **Status:** Proposed
- **Date:** 2026-12-27

## Context

Many letters and invoices are scans. A source checkout can read them with Tesseract and the `ocr`
extra, but the release bundle has neither, so a scanned file ends as failed
([#472](https://github.com/polder-ai/polder/issues/472)). The user of a bundle installs nothing
else and uses no terminal, so "install Tesseract yourself" is no answer there.

Not everyone wants OCR: it costs processor time while files are indexed. The question was therefore
also whether OCR should be optional, as a second download or as an add-on.

What limits the choice:

- Polder downloads nothing at run time, apart from the model setup the user starts
  ([ADR 0008](0008-network-policy-and-model-provisioning.md)).
- Everything in a bundle is pinned by a hash and has its license text with it.
- The Tesseract project releases source code only.
- OCR reads files that other people made, so the program must be small and easy to update.

Size decides between one and two downloads, so it was measured. This is the Linux x86-64 build of
2026-12-27 (Tesseract 5.5.6, GCC 13.3):

| Part | Unpacked (bytes) | In the ZIP (bytes) |
|---|---|---|
| The program, with its libraries inside | 3,333,944 | 1,623,160 |
| English language data | 4,113,088 | 1,977,229 |
| Dutch language data | 6,050,296 | 3,000,669 |
| License texts and one configuration file | 19,392 | 7,225 |
| **Total** | **13,516,720** | **6,608,283** |

The language data is the same file on every system. The program will differ in size on Windows and
macOS, which are not measured yet; the build log of each bundle prints its own total. The Python
package that starts the program (`pytesseract`) adds less than 0.1 MB.

## Decision

**There is one download per operating system, and it contains OCR. An administrator can switch OCR
on and off.** The switch is in **Administration > Settings**. It is stored next to the agent's
`config.yaml` (`ocr.json`), as the LibreOffice choice is
([ADR 0021](0021-installed-libreoffice-opt-in.md)). Unlike that choice it never overrules the
config: `parsers.ocr.enabled: false` keeps OCR off.

- **Compiled by the bundle build.** `tools/build-bundle.py` compiles zlib, libpng, Leptonica, and
  Tesseract with CMake and the compiler of the build machine. The result is one program with these
  libraries linked in.
- **Pinned to commits.** `tools/bundle.yaml` names each source by commit, size, and SHA-256, and
  says how each hash was obtained. The language data comes from `tessdata_fast` in the same way.
- **Only what Polder uses.** The program has no network code (libcurl), no archive reader
  (libarchive), no debug window, no training tools, and no engine from before LSTM. PNG is the only
  compressed image format it reads. Polder decodes a picture itself and passes it on as a PNG.
- **No code for one processor only.** The program selects faster instructions when it runs.
- **Only from the bundle.** Polder starts the program and reads the language data at the paths that
  `bundle.json` names. `parsers.ocr.tesseract_path` still comes first, for an administrator who
  wants another Tesseract. The Jira and Confluence agents and the document tools look in the same
  order (`polder_sdk.tesseract`), each with a path setting of its own.
- **The build checks the result.** It stops when `tesseract --version` differs from the pins or
  names another library, or when the program needs a library that is not part of the operating
  system. It also stops when the bundled Python cannot read a generated English and Dutch scan,
  each with only the data of its own language.

The licenses allow this: Apache-2.0 (Tesseract and the language data), BSD-2-Clause (Leptonica),
libpng-2.0, and Zlib. The texts come out of the verified source archives and ship in
`runtime/tesseract/licenses/`.

## Consequences

- Scans in English and Dutch are read without a further step. Another language needs its data in
  `tools/bundle.yaml`, and so a new release.
- A bundle is about 6.6 MB larger, also for people who switch OCR off.
- The project now compiles C and C++ for each bundle. The build machine needs CMake and a compiler,
  which the GitHub runner images have. The compile took between one and just over two minutes on
  four cores here.
- Security fixes in four C and C++ projects become ours to follow. Tesseract 5.5.2 to 5.5.6 fixed
  many memory errors, so the pins must move with new releases.
- The upstream projects publish no hash for these downloads. The contents were compared with the
  git history of each commit. Signatures on the tags were not checked.
- The same commit gives the same Tesseract only with the same compiler version. Two Linux builds in
  different folders gave the same bytes. `runtime/sources.json` records the compiler.
- On Windows the Microsoft C++ runtime is linked into the program, as it is into CPython. The
  bundle already passes on Microsoft's conditions for that code, in CPython's `LICENSE.txt`.
- The macOS program is one more file to sign ([ADR 0014](0014-signing-and-distribution.md)).
- **Verified on Linux x86-64:** the program needs only the C and C++ runtime libraries of the
  system. Polder's own PDF reader read all 56 words of a generated Dutch page, and all 56 of an
  English one, both with noise, a slight rotation, and JPEG compression. Expect less from real
  scans.
- **Still to verify:** the Windows and macOS builds. They run for the first time in the Bundle
  workflow.

## Alternatives considered

- **Two downloads, with and without OCR.** Rejected: it saves 6.6 MB, while the models that setup
  fetches take several gigabytes. Every release would have twice as many bundles to build, test,
  sign, and explain, and a user would have to choose before knowing whether they have scans. Someone
  who chose wrong would have to install again. A switch gives the same choice, and it can be
  changed.
- **An add-on that is fetched later.** Rejected: it adds a second moment at which Polder uses the
  network, or a file that an administrator carries to a computer without internet. It also needs
  code to download, check, install, update, and remove a program, and that code can go wrong or be
  attacked. That is a lot for 6.6 MB. It can be looked at again when Polder offers many languages,
  because their data adds up.
- **Ask the user to install Tesseract.** Rejected for the bundle: it takes a separate installer and
  the right language data, and each computer would read scans with another version. It stays the way
  for a source checkout.
- **Take a program that someone else built** (conda-forge, Homebrew, or a Windows installer).
  Not chosen: these come with a set of shared libraries, including ones Polder leaves out on
  purpose. conda-forge stays the fallback if a build from source cannot be kept working on one of
  the systems.
