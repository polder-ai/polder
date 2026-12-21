# 0022. LibreOffice runs without network

- **Status:** Accepted
- **Date:** 2026-12-09

## Context

[ADR 0021](0021-installed-libreoffice-opt-in.md) lets an administrator switch an installed
LibreOffice on for `.doc` and `.xls` files, with a hardened profile (macros off, links never
updated). A live test with LibreOffice 26.8.3 showed that this is not enough
([#239](https://github.com/polder-ai/polder/issues/239)). Converting a real Word 97 `.doc` with a
linked image made LibreOffice send `OPTIONS`, `HEAD` and `GET` to the image's URL, and an HTML file
saved as `.doc` fetched its style sheet. A document from a shared folder could therefore make
Polder contact any server it names, and reveal what it reads and when. That breaks Polder's
first rule: no network calls to third parties.

The profile can't fix this on its own. LibreOffice has no setting that turns off every fetch, and
a setting that is missed or renamed in a later version fails open.

## Decision

**LibreOffice is never started without an operating-system block on its network access. Where
Polder can't set up that block, LibreOffice isn't used.** All of this lives in
`polder_sdk.libreoffice` and applies to every start of LibreOffice: the version check, the search
in setup, and each conversion. There are four layers:

1. **Network block: the guarantee.** `confine(argv)` returns the command behind the block, or
   raises (fail closed).
   - **macOS:** `/usr/bin/sandbox-exec -p <profile>`. The profile allows everything else, denies
     `network*`, allows local unix sockets again (for LibreOffice's own single-instance pipe), and
     then denies the resolver: the `/private/var/run/mDNSResponder` socket and the
     `com.apple.dnssd.service` service. Without that last rule, a host name in a document would
     still leave the computer as a DNS lookup. It also denies `lsopen` and `appleevent-send`:
     `open` or an Apple event would start a program outside the sandbox, and that program could
     connect out. The `launchservicesd` lookup stays allowed, because LibreOffice aborts without
     it. `sandbox-exec` replaces itself with the program, so the process group that
     `end_process_tree` ends is unchanged.
   - **Linux:** `bwrap --unshare-net --die-with-parent --bind / / --dev /dev --tmpfs /run`. That
     gives a new, empty network namespace, and an empty `/run` where the system resolver and D-Bus
     sockets live. There is no `--new-session`, so the program stays in the process group that is
     ended on a timeout. `bwrap` must be `/usr/bin/bwrap` or `/bin/bwrap`, owned by root and not
     writable by others. Without a working `bwrap`, LibreOffice isn't used. There is no `unshare`
     fallback.
   - **Windows:** there is no comparable block that needs no installation, so LibreOffice isn't
     used there, just as uploads aren't offered there (#251).
2. **Self-test.** `confinement_status()` runs once per process. It starts `python -I -c` under the
   same block, and that Python program tries to connect to a loopback listener that the parent
   opened. On macOS it also tries the resolver socket and a DNS-SD connection (no query is sent).
   It then asks the sandbox (`sandbox_check`) whether the resolver service, `lsopen` and
   `appleevent-send` are denied. That is a policy question, so nothing is launched or
   registered. The block counts as enforced only if the program ran, every check was refused,
   and the listener has no waiting connection. A tool that is
   missing, a profile that doesn't parse, or a block that lets traffic through all count as "not
   enforced", with the reason.
3. **Input gate.** Before a conversion, the agent copies the file into its private temporary
   folder. The copy goes to LibreOffice, named `document.doc` or `document.xls`, only if it is
   neither RTF, HTML, nor another known text format, and if its compound file holds a
   `WordDocument` stream (`.doc`) or a `Workbook` or `Book` stream (`.xls`). The conversion passes
   `--infilter="MS Word 97"` or `--infilter="MS Excel 97"`, so LibreOffice never guesses another
   format from the content. Anything else goes to the built-in reader, which reads it or says why
   it can't.
4. **Profile keys, as defense in depth.** Under `Inet/Settings`, the profile sets
   `ooInetProxyType` to 1 (manual), sends HTTP and HTTPS to `127.0.0.1` on port 9 (nothing serves
   it), and sets `ooInetNoProxy` to empty. The names and types match the schema in LibreOffice
   26.8 (`xs:int` for the type and the ports).

**What the block is for.** The block stops what document features can make LibreOffice do:
fetch a linked resource, look up a host name, or hand a URL to another program. It is not a
containment for a LibreOffice that an exploit has taken over. Such a process runs as the user and
can still reach unix sockets outside the block, such as an SSH control socket or the Docker
socket, and through them other programs that do have network.

Where the block isn't enforced:

- Switching LibreOffice on (`enable`, the `libreoffice` setup job, Administration) is refused with
  "Polder cannot block LibreOffice's network access on this computer". The search reports each
  installation with that reason instead of a version, because even `soffice --version` isn't
  started.
- A stored choice that is on, or a hand-edited `parsers.libreoffice_path` with
  `method: libreoffice`, falls back to the built-in readers, with one warning per process.
- The `find-libreoffice` result gets an additive field, `confinement: {enforced, method,
  problem?}` (`packages/shared-types`). The gateway checks it field by field and leaves it out
  when run-all doesn't send it. Administration disables the switch and says why. A choice that is
  on is shown as switched on but not used.

## Consequences

- On a Linux computer without bubblewrap, or where unprivileged user namespaces are switched off,
  LibreOffice can't be used until the administrator installs bubblewrap from the distribution's
  packages. Polder never installs it. On Ubuntu 23.10 and later, AppArmor also keeps `bwrap` from
  setting up its network until the administrator allows it with a profile for `bwrap`; Polder
  never changes AppArmor either (#467, see the filesystem agent's README).
- `sandbox-exec` is marked as deprecated by Apple, but it ships with macOS and works on macOS 27.
  If a later macOS removes it or changes the profile language, the self-test fails and LibreOffice
  falls back to the built-in readers. It never runs unprotected.
- Each parse process runs the self-test once (about 30 ms on macOS).
- Files that aren't real Word 97 or Excel compound files no longer reach LibreOffice, even if it
  could have read them (RTF, HTML or flat ODF saved as `.doc`). The built-in readers report them as
  before.
- **Verified live** on macOS 27 with LibreOffice 26.8.3, against a loopback listener and synthetic
  files:
  - Without the changes, the linked image and the style sheet were fetched.
  - Through the conversion path there was no request at all. Real `.doc` and `.xls` files
    converted to the same text as before, and the disguised files didn't reach LibreOffice.
  - The block alone, and the proxy keys alone (LibreOffice sent the requests to the configured
    proxy), each stopped the fetch.
  - The self-test reported enforced.
  - A conversion timeout ended the confined process.
- **Verified live on Linux** (#359): the `bwrap` path with LibreOffice 24.2 in WSL2 (Ubuntu
  24.04), and on Ubuntu 24.04 in a VM with the AppArmor profile from #467. The self-test reported
  enforced, and `.doc` files converted under `bwrap --unshare-net --die-with-parent`.
- **Still to verify live:** whether a BIFF5 workbook (only a `Book` stream) converts with the
  `MS Excel 97` filter. If it doesn't, the built-in reader reads it.

## Alternatives considered

- **Profile settings only.** Rejected: they don't cover every fetch, and they fail open when
  LibreOffice changes.
- **`unshare -n` on Linux when `bwrap` is missing.** Rejected: it needs privileges or user
  namespaces in the same way, without `--die-with-parent`. A second path also means a second thing
  to test.
- **A firewall rule or a proxy that refuses.** Rejected: it needs administrator rights, changes the
  whole computer, and isn't something Polder may install.
- **Windows: a job object, AppContainer, or Windows Firewall rule.** Not done: each needs
  installation or elevation, or is not reliable for an unpackaged program. Windows uses the
  built-in readers.
