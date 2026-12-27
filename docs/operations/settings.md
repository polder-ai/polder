# Settings and the admin token

Some settings can be changed in the web app, under **Administration > Settings**, without a restart:
the product name, the logo, the four brand colors, whether the cow is shown, the assistant's name
and gender, the language of the answers the gateway writes itself and of the instructions for the
answer model, and the largest file people can add to a project. Ratings of answers have
[a page of their own](#answer-feedback) next to it. This page explains who may change
them, where the admin token of a single-user installation lives, and how to lock the settings.

## Where a value comes from

Each setting has three sources. The first one that has a value wins:

1. a value saved in the web app (stored in the gateway's database, `data/threads.db` by default);
2. `polder.yaml`: the `branding` section, the `assistant` section, the top-level `language`,
   `projects.maxFileSizeMb`, and `feedback.enabled`;
3. the built-in default (product name "Polder AI", assistant "Berta").

Saving a field in the web app overrides the file for that field only. The gateway uses a saved
value from the next request on. It also sends a saved language to the fusion service with each
question, so fusion's prompt and its "nothing found" answer follow it without a restart. A saved
language wins over `fusion.language`. A `fusion.language` that differs from the top-level
`language` stops the gateway at startup, so the two never disagree.

## Branding: product name and colors

The product name appears in:

- page titles and the chat header;
- the text alternatives of the logo and the start-up screen;
- the text beside the mark, when you set a name other than "Polder AI" and no logo of your own;
- the sign-in texts, and the error messages that say the product is still starting.

The assistant's name appears in the question field and in the label above each answer.

Each theme, light and dark, has two brand colors:

- the **accent**: links, primary buttons, citation markers, and the keyboard focus ring;
- the **secondary** color: dots and rules of notices.

The page background, panels, borders, and gray text take the accent's hue at a low saturation,
so a blue brand gets blue-gray surfaces instead of the default green-gray ones. With the default
accent they keep their original values. The colors for success, errors, and warnings never
change.

### The cow on the start screen

A Holstein cow, the one from the Polder logo, stands on the question field of a new chat. She
leaves when the first question is sent. `branding.mascot` turns her off for everyone, in
`polder.yaml` or on the settings page. Everyone can also hide her in their own browser, with
**Hide the cow** on the start screen. There is nothing else to set: her looks are fixed and do not
follow the brand colors.

### The contrast check

Colors must stay readable for everyone, including people with low vision. The settings page and
the gateway refuse to save a theme whose colors changed unless it reaches the
[WCAG 2.2](https://www.w3.org/TR/WCAG22/) level AA contrast:

| Check | Minimum |
|---|---|
| The accent as text on the page background, a panel, and a highlighted row | 4.5:1 |
| The text on an accent button (white or a near-black, whichever passes) | 4.5:1 |
| The focus ring (the accent) against the page background | 3:1 |
| The secondary color as text on the page background | 4.5:1 |

The backgrounds in these checks are the ones derived from that theme's accent, so the check
measures what the browser paints. Under each color the page lists its checks with the measured
ratio. A color that fails gets a button **Use the nearest passing tone**: it keeps the hue and
changes only the lightness (in the OKLCH color space) to the closest value that passes, and it
shows the ratio before and after. A preview per theme shows text on the page, the accent as a
link, the secondary color, an accent button, and the focus ring, while you edit.

If you save anyway, the page says why it did not save. The gateway checks again: `PUT
/api/settings` answers 400 `invalid` with a reason per failing color in `fieldErrors`, for
example `fails the WCAG 2.2 AA contrast in the light theme: 3.83:1 as text on the page
background (needs 4.5:1)`. Because the backgrounds follow the accent, a changed accent can make
the theme's secondary color fail; that color is then named even though you did not change it.

Values from `polder.yaml` and `branding.json` are not refused: the gateway starts with them, the
browser logs a warning, and the settings page shows their contrast and the nearest passing tones.
A change to a name or the language saves even while a stored color fails.

### The logo

Under **Logo**, choose a PNG file (at most 10 MB and 8192 pixels on a side). One logo serves both
themes, so pick one that reads on a light and a dark background. The browser does the image work;
the gateway never decodes an image:

- It makes the files the app needs: the logo itself, at most 1024 pixels on its longest side,
  and square icons with the logo centered: favicons of 16 and 32 pixels, an apple-touch icon of
  180 pixels, app icons of 192 and 512 pixels, and a maskable icon of 512 pixels that keeps the
  logo inside the circle a launcher may cut it to. The apple-touch and maskable icons get a white
  background, or a near-black one for a light logo.
- It shows a preview, and **proposed colors** for both themes: taken from the logo and moved to
  the nearest tone that passes [the contrast check](#the-contrast-check). **Use the proposed
  colors** fills in the four color fields; **Save** applies them as any other change.

**Use this logo** uploads the files. The logo, the favicon, and the app icons change at once, in
this browser and on the next page load in every other one. **Back to the default logo** removes
the upload. Both are recorded in the audit log, and both are refused while the settings are
[locked](#lock-the-settings).

On Windows, the status icon in the taskbar shows the new logo within a minute, and the Start menu
shortcut shows it after you run `.\Polder.cmd shortcut` again (see
[Install](../install.md#windows-start-polder-from-the-start-menu)). The icon of `Polder.app` on
macOS does not change: Polder never modifies its own app, which a signature would forbid.

Without an upload, the app uses the logo files that `branding.json` points to. The default files
spell out "Polder AI". So with another product name, the app shows the mark with your name as text
beside it instead.

The gateway checks every file again and refuses the whole upload (HTTP 400 `invalid_logo`, with
a reason per file) unless each one is a plain PNG of the expected size:

- the PNG signature, the header, and a valid checksum on every part of the file;
- exactly the pixel size of each icon, and at most 1024 pixels for the logo;
- no animation (APNG), no text or Exif metadata, no unknown or repeated parts, a color profile
  of at most 64 KB, and nothing after the end of the image;
- a size cap per file (16 KB for the smallest favicon, 4.5 MB for the logo). SVG and other formats
  are never accepted.

It stores the files under a random name in `data/branding/` (in a checkout) or
`<data>/branding/` (see [What lives where](../what-lives-where.md)), readable only by you on
Linux and macOS, and keeps one set: a new upload replaces the old files once it is saved. Anyone
may fetch the current files from `/api/branding/assets/<id>/<file>.png`, because the favicon is
needed before anyone signs in; they are served from memory as `image/png` with
`X-Content-Type-Options: nosniff` and a Content-Security-Policy that allows nothing, at most 600
requests a minute per client address. The web app manifest,
`/api/branding/manifest.webmanifest`, is written by the gateway from the current product name,
colors, and icons.

### No flash of the default brand

The web app remembers the last product name, colors, and logo the gateway reported in the
browser's local storage (`polder.branding`; the logo as its id, never as an address). On the next
visit it applies them before anything is painted, so a rebranded app never shows the default
name, colors, favicon, or start-up image first. Without local storage (blocked or in a private
window) the defaults show until the gateway answers.

## Files: the largest upload

**Largest file (MB)** is the largest file people can add to a project: a whole number from 1 to
100, 25 by default (`projects.maxFileSizeMb` in `polder.yaml`). The gateway checks uploads against
it and sends it to the filesystem agent with each file, so the agent's own `config.yaml` value no
longer has to match. A larger file needs much more memory to read than its size. The documents
folder and document analysis of a PDF in the chat keep their own limits. See
[The largest file](../projects.md#the-largest-file) for the details. The size and type limits also
apply to [files in a chat](../chat-files.md), and `threads.lastN` pruning deletes a pruned chat's
files with it.

`PUT /api/settings` takes the value as a string of digits, like every other key, and answers 400
`invalid` with `must be a whole number of megabytes from 1 to 100` for anything else.

## Answer feedback

**Administration > Answer feedback** lets users rate answers. It is off by default
(`feedback.enabled` in `polder.yaml`), and a change applies at once. Turning it off keeps the ratings
that exist. The page also lists the ratings that users chose to share, and exports them as questions
for the [citation check](evaluation.md#questions-from-your-own-users). With `settings.locked` the
switch is read-only; the list and the export keep working. What a user shares and what you never see
is in [Ratings of answers](../security.md#ratings-of-answers).

## Scanned documents (OCR)

**Administration > Settings > Read scanned documents (OCR)** turns text recognition off and on. It is
on by default. OCR makes indexing slower, so turn it off when you have no scans. What it reads and
where it stops is in [Scanned PDFs](../projects.md#scanned-pdfs).

- **Turned on:** the next indexing run also reads the files that OCR can add text to: scans and files
  that failed for lack of text, files with a picture without text, and files with a picture that
  were read while OCR was off. Scans in a project must be added again.
- **Turned off:** nothing is read again, and text that was already read stays, also after an update
  that reads all files of that type again. It goes when the file itself changes.
- The section shows the state that the documents agent reports: **On**, **On** but without a usable
  Tesseract (possible in a source checkout), or **Off**. The agent looks for Tesseract once, when it
  starts: restart Polder after you install one, and the next indexing run reads the earlier scans.
  `parsers.ocr.enabled: false` in the agent's `config.yaml` always wins: the section then says so and
  has no switch.

The switch runs a setup job through the gateway: `POST /api/setup/ocr` with `{"enabled": true}` or
`{"enabled": false}`. The job stores the choice in `ocr.json` next to the agent's `config.yaml` and
restarts the agent. As with the section below, it exists in **single-user mode only**. With sign-in,
the operator sets `parsers.ocr.enabled` in `config.yaml` instead. An `ocr.json` left from
single-user mode still counts: delete it, or run `tools/setup_jobs.py ocr --on` with Polder's Python.

## Older Office files: an installed LibreOffice

Polder reads `.doc` and `.xls` files with its own readers, which extract text and numbers. An
installed LibreOffice reads more of them (images, some Word 6.0/95 files). **Administration >
Settings > Older Office files** switches it on or off. Polder never ships or downloads
LibreOffice, and the section never installs anything: you install LibreOffice yourself, and you
keep it up to date. Uploads to projects and to [incognito chats](../incognito.md) never use it:
the built-in readers always read them.

- The section shows the current state: **Off** (the built-in readers), or **On** with the version
  and the path of the program.
- **Search for LibreOffice** looks in the standard places of your operating system (`Program
  Files` on Windows, `/Applications` and `~/Applications` on macOS, `PATH`, `/usr/lib/libreoffice`,
  and `/opt/libreoffice*` on Linux) and lists each program with its version, or with the reason it
  cannot be used. **Turn on with this one** switches on a program from the list. The search runs
  when the page opens, and **Search again** repeats it.
- **Path of the LibreOffice program** takes the full path of `soffice`, `soffice.exe`, or
  `soffice.bin`, for a LibreOffice that is not in a standard place. The browser and the gateway
  check the file name and that the path is absolute; the setup job then checks what the path leads
  to (a regular, executable file, not on a network share, not writable by other users on macOS and
  Linux) and runs `soffice --version` once. A path that fails shows its reason, and nothing is
  saved.
- **Turn off** makes the built-in readers apply again.
- **No network for LibreOffice.** Polder starts LibreOffice only behind a network block from the
  operating system, so a document can't make it contact a server: `sandbox-exec` on macOS, and
  `bwrap` on Linux (install `bubblewrap` from your distribution's packages; on Ubuntu 23.10 and
  later, AppArmor also has to allow it, see
  [LibreOffice on Ubuntu 23.10 and later](https://github.com/polder-ai/polder/blob/main/agents/filesystem/README.md#libreoffice-on-ubuntu-2310-and-later-apparmor)).
  Where that isn't possible, on Windows or on Linux without a working `bwrap`, the section says
  so and can't switch LibreOffice on. A switch that is already on is then not used, and the
  built-in readers read the files. Only real Word 97 and Excel files reach LibreOffice. See
  [ADR 0022](../adr/0022-libreoffice-runs-without-network.md).
- The page then says whether Polder restarted its documents agent, which reads the setting when it
  starts. If the restart failed, the setting is saved and you restart Polder to apply it.

A change applies at the next indexing run. The documents agent remembers how it read `.doc` and
`.xls` files; when the way changed, it reads all of them again at that run, also the ones that
could not be read before. Other files are not touched. See the
[filesystem agent README](https://github.com/polder-ai/polder/blob/main/agents/filesystem/README.md#older-word-and-excel-files).
When LibreOffice cannot read a file, the built-in reader tries it.

The section runs setup jobs through the gateway: `POST /api/setup/libreoffice/find` (read-only; the
installations found and the stored choice) and `POST /api/setup/libreoffice` with `{"enabled":
true, "path": "..."}` or `{"enabled": false}`. Like every setup route, they exist in
**single-user mode only**: with sign-in through an identity provider they answer 404, the section
is not shown, and the operator uses `python -m polder_sdk.libreoffice` instead. They need the
admin cookie, and they need Polder to have been started by `polder start` (otherwise 503). The
path is validated again by the gateway and by the job. A search that succeeded in the last five
minutes is answered again until the setting changes. See
[ADR 0021](../adr/0021-installed-libreoffice-opt-in.md) for the checks and for how every
conversion is hardened.

## Who is an admin

**With sign-in on** (`identity.keycloak.enabled: true`), members of `identity.keycloak.adminGroup`
are admins, as for roles and permissions. The admin token does not exist in this mode.

**Single-user mode** (sign-in off, the quickstart) is meant for a single-user machine: it has
no accounts, so the gateway creates an admin token at its first start. Anyone who can read that
token can become the admin, and the admin manages these settings and also roles and permissions
(the access administration). Signing in works with a one-time link:

1. Start the platform. On a loopback address the gateway logs where the token lives, never the
   token itself:

    ```text
    admin token: /path/to/polder/data/admin-token; run `python3 tools/admin-url.py` for a sign-in link
    ```

    An installed Polder (the per-OS download) says how to get the link there instead, because
    `tools/admin-url.py` does not work in it:

    ```text
    admin token: /path/to/Polder/data/admin-token; start Polder again with Polder.command (macOS) or Polder.cmd (Windows): it opens a sign-in link
    ```

2. Get a sign-in link. How depends on how you run Polder:

    - **Installed Polder** (the per-OS download): double-click `Polder.command` (macOS) or
      `Polder.cmd` (Windows) again. While Polder runs, this opens a sign-in link in your browser
      and does not print it. Do not rely on a system `python3` there: on a clean Mac,
      `/usr/bin/python3` only offers to install developer tools.
    - **Developer checkout:** from the project root, print a link:

        ```bash
        python3 tools/admin-url.py
        ```

    - **Advanced, installed Polder:** run the bundled Python on the tool, with
      `POLDER_DATA_DIR` set to your data folder (the defaults are in
      [Where your data lives](../install.md#where-your-data-lives)). Use your own value if you
      set `POLDER_DATA_DIR` yourself. On macOS, from the install folder:

        ```bash
        POLDER_DATA_DIR="$HOME/Library/Application Support/Polder" ./runtime/python/bin/python3 -I tools/admin-url.py
        ```

        On Windows, in PowerShell in the install folder:

        ```powershell
        $env:POLDER_DATA_DIR = "$env:LOCALAPPDATA\Polder"; .\runtime\python\python.exe -I tools\admin-url.py
        Remove-Item Env:POLDER_DATA_DIR
        ```

        The `$env:` assignment stays set for the rest of that PowerShell window. The last line
        removes it, so a later `Polder.cmd` in the same window uses its own default again.

    The tool prints `http://127.0.0.1:3000/admin/claim?code=…` (the port of `api.port`; `https://`
    when the gateway serves TLS or `identity.requireHttps` is on) on standard output, and
    nothing else there. A link made from the token file comes with a one-line note on standard
    error: the link does not work while the gateway keeps its token in memory (see
    [Where the token lives](#where-the-token-lives)). The code in
    the link is derived from the token, not the token itself; it works **once** and only for
    **five minutes**. Without a token (the gateway has not started yet, or keeps its database in
    memory) the tool explains why and exits with status 1. In a developer checkout it needs only
    Python's standard library.

3. Open that link in the browser you use for Polder. The gateway sets an admin cookie and sends
   you to the start page: `/` on the gateway itself when it serves the web app (the default), or
   the development server on `web.port` when you run `ng serve`. The gear icon in the header now
   opens the administration. A used or expired link says so and how to get a new one: run the
   tool again in a checkout, or start the installed Polder again.

The admin cookie is valid for 12 hours (`settings.adminSessionMaxAgeMs`). **Sign out of
administration** on the Settings page ends the admin session in every browser at once (the
gateway remembers this across restarts) and clears the cookie in yours.

The token never appears in a URL or a log. The request log also censors claim codes and any
`token` or `code` parameter, and a redirect never repeats one: with `identity.requireHttps` on,
a sign-in link opened over plain `http://` gets an error instead of a redirect. Single-user mode
never listens on another address than loopback: the gateway refuses to start that way.

## Where the token lives

The gateway (`apps/api/src/admin/admin-token.ts`) and `tools/admin-url.py` both follow this
table; it is the one documented place for the rule.

| Situation | Token location |
|---|---|
| `POLDER_ADMIN_TOKEN` is set | That variable (at least 32 characters, each a letter, a digit, `_` or `-`); no file is written |
| `POLDER_DATA_DIR` is set | The file `admin-token` in that directory |
| Otherwise | The file `admin-token` next to the threads database (`threads.databasePath`, or `POLDER_THREADS_DATABASE_PATH`): `data/admin-token` by default |
| The threads database is `:memory:` and neither variable is set | Memory only: no file, no sign-in link; set one of the variables |
| The token file cannot be checked or kept private (see below) | Memory only for this run, with a `SECURITY:` warning in the log; the file is not used and no sign-in link works |

Relative paths resolve like the gateway resolves them: `POLDER_DATA_DIR` against the working
directory, the database path against the project root.

In an installed Polder, the launcher sets `POLDER_DATA_DIR` to the per-user data folder, so the
token is the file `admin-token` there (see
[Where your data lives](../install.md#where-your-data-lives)).

The token is only ever used from a file that only you can read:

- **Linux and macOS.** The gateway creates the file with permissions `0600` (only your user can
  read it) in a directory it creates with `0700`. It opens an existing file without following a
  symlink and refuses a file that belongs to another user.
- **Windows.** The gateway identifies you by your account's SID, not by name, and starts no
  program but Polder's own Python, once per check: no PowerShell, `whoami`, or `icacls`. Node.js
  cannot give a file its permissions when it creates it, and no tool that comes with Windows
  prints a file's owner without a script host, so Polder's Python does this work through the
  Windows API: it reads your SID and whether you are a member of the Administrators group from
  the process itself, and writes and checks the token file (`<POLDER_PYTHON> -I -m
  polder_sdk.winacl write|replace|read <file>`) and its data folders (`mkdir|folder <folder>`, see
  below). `tools/run-all.py`, which `polder start` runs, sets
  `POLDER_PYTHON` to its own Python for the gateway only (for a development start, see
  **Development start on Windows** below); the gateway accepts only an absolute
  path with a drive letter, starts it without a shell and with no environment but `SystemRoot`,
  and passes a new token on its standard input, never on the command line. To write a token,
  Python creates a temporary file next to the token file that is yours and readable by you only
  from the moment it exists (an access list that grants only you, set at creation, and no
  sharing), checks that, writes the token, and renames the file into place through the same open
  file, so no other account can open it at any moment, and the file that was checked is the one
  that ends up in place. A new token never overwrites a file that appeared meanwhile; the gateway reads that
  one instead. Before it reads an existing file, which is every start after the first, Python
  opens the file itself, without following a symbolic link or junction there (it refuses one),
  and reads its owner and permissions through that open file. The gateway reads the token only
  from the same file: same volume serial number and file ID as the file the gateway saw before
  the check and the file it then opens. The owner must be you, or the Administrators group
  when you are a member of it (files an elevated run wrote belong to that group, also when the
  gateway runs without elevation later), else the gateway refuses to start. A folder the gateway
  creates for its data (the folder of the token file and that of the threads database, and any
  missing folder above them) is created by the same Python (`mkdir`) private to you from the
  moment it exists: you are its owner, and its permissions give you alone full control, passed
  on to what is made in it, and nothing inherited from the folder above. So no other account can
  create the folder first or change it before it is made private: when something is already in
  its place, the gateway leaves it as it is and only checks it. Folders are created and checked
  on a path with a drive letter or on a network path (`\\server\share\…`), never at a drive or
  share root; the token file itself is written and read only on a path with a drive letter (on a
  network path it lives in memory, see **Fail closed**).
  A gateway started without a usable `POLDER_PYTHON` cannot write or check the file and keeps the
  token in memory (see **Fail closed**). One case this cannot cover: an account with Full Control
  on the folder above the data folder can delete or rename the data folder, and an account with
  Full Control on the data folder can delete or replace any file in it, the token file included,
  so keep the data folder in your profile (the gateway warns about a data folder others can
  read).
- **Development start on Windows.** `pnpm --filter @polder-ai/api dev` or `start` does not set
  `POLDER_PYTHON`. Set it yourself to Polder's Python first, for example after `uv sync` in the
  repository root: `$env:POLDER_PYTHON = "$PWD\.venv\Scripts\python.exe"`. Without it the
  gateway cannot create a new data folder private to you, so it does not open the threads
  database in a folder it would have to create: the boot stops with a `SECURITY:` error. To open
  it anyway in a folder that keeps the permissions of the folder above, set
  `persistence.allowUnlimitedDataFolder: true` in `polder.yaml` (or
  `POLDER_PERSISTENCE_ALLOW_UNLIMITED_DATA_FOLDER=true`); the gateway then creates it with a
  `SECURITY:` warning. The default, `false`, also stops the boot when Polder's Python is
  set but cannot make the folder private, for example on a drive without permissions (FAT32 or
  exFAT). An existing data folder is never refused, only checked (see below).
- **The built-in Administrator.** Windows writes the computer's built-in Administrator (and
  Guest) in permissions as an alias (`LA`, `LG`), not by SID. This does not matter: Polder's
  Python compares SIDs, for the token file and for the data folder, also on a domain controller.
- **A token others could read is replaced.** When an existing file can be read by other users
  (Linux and macOS: any group or other permission bit; Windows: any permission for another
  account, including inherited ones), the gateway writes a new token in its place and logs a
  `SECURITY:` warning. The old token, and every admin cookie issued under it, stops working; run
  `python3 tools/admin-url.py` in a checkout, or start the installed Polder again, for a new
  link. On Windows the replacement can fail while another program holds the old file open:
  the warning says `EBUSY` for a sharing violation, or shows Windows error 5 (access denied),
  which an open file causes as well as permissions that refuse the rename. Close that program,
  or fix the folder's permissions, and restart the gateway.
- **Fail closed.** When the gateway cannot make a new file private, cannot replace an exposed
  one, or cannot read an existing file's owner and permissions (for example because Polder's
  Python is blocked by AppLocker or WDAC, or `POLDER_PYTHON` is not set), it does not use the
  file. It logs a
  `SECURITY:` warning and keeps a token in memory for that run only; sign-in links from the tool
  do not work then. On Windows a warning before it shows what Polder's Python printed: each step
  with its Windows error code, and the permissions of the temporary file as read back (account
  SIDs only, never the token). Fix the folder's permissions (or allow Polder's Python), or set
  `POLDER_ADMIN_TOKEN`.

What the Windows owner rule does not cover:

- **Another administrator or a Backup Operator.** Because a file owned by the Administrators
  group is accepted when you are a member, any other member of that group (another administrator
  account, or a program running elevated as one) can put a token file of its own in your data
  folder, and the gateway will use a token that account knows. A Backup Operator, and an
  administrator, can go further: the restore privilege writes any file with any owner, yours
  included. This gives such an account nothing it does not already have: the backup privilege
  lets it read your real token file anyway.
- **A volume formatted elsewhere.** The owner recorded on an NTFS volume is only as trustworthy
  as the computer that last wrote it. On a USB drive, an attached virtual disk (VHD or VHDX), or
  any volume someone prepared on another computer, the owner and permissions of a file can be set
  to anything, your SID included. Keep the data folder on a fixed local drive of this computer,
  or set `POLDER_ADMIN_TOKEN`.

`data/` is ignored by Git, and so is any file named `admin-token`. At each start the gateway also
warns when the folder of the threads database can be read by other users. On Windows that check
is Polder's Python (`folder`), which never changes an existing folder; it follows a link or
junction to the folder it leads to and ignores entries for SYSTEM, Administrators, and CREATOR
OWNER. The gateway logs a `SECURITY:` warning when that folder can be read by other accounts,
when it belongs to another account than you (or Administrators, when you are a member), when a
link or junction in its place belongs to another account (which can point it elsewhere), or when
the check cannot run (for example without `POLDER_PYTHON`).

Anyone who can read this file can change the settings and the roles and permissions, so treat
it like a password: do not copy it, or a sign-in link, into tickets, chats, or screenshots.

## Rotate the token

1. Stop the gateway. In an installed Polder, run `./Polder.command stop` (macOS) or
   `.\Polder.cmd stop` (Windows) in the install folder.
2. Delete the token file (`data/admin-token`, or the one in `POLDER_DATA_DIR`). In an installed
   Polder, that is `admin-token` in the data folder.
3. Start the gateway. It creates a new token. In a checkout, `python3 tools/admin-url.py` prints
   a new link. In an installed Polder, starting Polder with `Polder.command` or `Polder.cmd`
   opens a new link in the browser.

Every admin cookie issued under the old token stops working at once. With `POLDER_ADMIN_TOKEN`,
set a new value and restart instead. The gateway also rotates the token by itself when it finds
a token file that other users could read (see [Where the token lives](#where-the-token-lives)).

## Lock the settings

When the configuration is managed outside the web app, for example from a deployment tool, set:

```yaml
settings:
  locked: true
```

The settings page then shows the values read-only with a note, and the gateway refuses every
change (HTTP 409 `locked`). Values saved earlier stay in effect, a saved language that reaches
fusion included; to drop them, unlock, reset the fields, and lock again.

## Requests the gateway refuses

The settings API (`GET` and `PUT /api/settings`, `POST` and `DELETE /api/settings/logo`), the
access administration
(`/api/access-admin/…`), the sign-in link, and the sign-out only accept requests whose `Host`
header is `127.0.0.1`, `localhost`, or `[::1]` with the gateway's port, and whose `Origin`, when
the browser sends one, is the gateway itself. Only while the gateway does not serve the web app
itself (development with `run-all --dev`, where the `ng serve` dev server runs on another port)
are the origins of `api.corsOrigins` accepted too. A write must send JSON (else HTTP 415); the
logo upload must send `multipart/form-data` with only the expected files.
With sign-in on and `api.publicUrl` set, the public address is accepted too. This stops other
websites from changing your settings through your browser, including through DNS rebinding.
The `Host` rule applies to every other gateway route as well, as does the `Origin` rule to every
write (any method but `GET` and `HEAD`): such a request gets HTTP 403 `untrusted_request`. The
agents and the fusion, rerank, and document-tools services answer a `Host` header that is not
`127.0.0.1`, `localhost`, or `[::1]` with HTTP 400.
Every change is recorded in the gateway's audit log with who made it and the old and new values.
