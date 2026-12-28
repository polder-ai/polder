# Troubleshooting

Each heading below is a message you can see, quoted from the code or the web app. Find your
message, read the cause, and run the one command that fixes it. Setup messages start with
`[setup] ERROR:` and run-all messages with `[run-all]`; the `polder` command's messages are
plain sentences. Run the commands from the repository root. When you do not know where to start,
run `uv run polder doctor`: it checks what Polder needs and says how to fix each problem.
On Windows, use `py -3` in place of `python3` for setup and the other tools, but start run-all
with `uv run python tools/run-all.py`: on Windows run-all does not switch to the project's own
Python by itself.

For the steps these messages come from, see the [first-answer tutorial](first-answer.md). If your
message is not here, [report the problem](operations/reporting-a-problem.md) with a diagnostics
report: choose **Collect diagnostics** in the menu of the Polder icon, or run
`uv run polder diagnostics` in a checkout.

## Setup

The two Ollama messages below appear only when you start setup with `--with-ollama`, which you
need only for the Ollama classifier backend or for a profile that keeps Ollama (see
[After an upgrade](#after-an-upgrade)). The default setup does not look for Ollama.

### Ollama is installed but not running (nothing answers at http://127.0.0.1:11434)

Setup was started with `--with-ollama`, and Ollama is installed, but its background service is
not running. Setup checks this before it downloads anything. Start the Ollama app, or run this
command in a separate terminal and leave it open:

```bash
ollama serve
```

Then run setup again.

### Ollama is not installed and nothing answers at http://127.0.0.1:11434

Ollama is missing, and you asked for it with `--with-ollama`. The file-share agent needs Ollama
only when `classifier.backend` is `ollama`, which is the case for the `apple-silicon-36gb` and
`strix-halo-128gb` profiles and for a `config.yaml` made before the default changed. If you need
it, install it from <https://ollama.com>, start it, and run setup again. If you do not, run setup
again without `--with-ollama`: the tutorial does not need Ollama.

### uv not found (POLDER_UV_BIN, PATH, ~/.local/bin)

uv is not installed, or not on `PATH` in this terminal. Install it from the page the message
names (<https://docs.astral.sh/uv/getting-started/installation/>), open a new terminal, and check:

```bash
uv --version
```

The related message `uv X is too old; install 0.9 or newer` means the same fix with a newer
version.

### Node.js not found

Setup prints `Node.js not found. Install Node.js 26 LTS (https://nodejs.org).` when Node.js is
missing or not on `PATH`. If you manage Node.js with fnm or nvm, activate a version in
this terminal first. Check:

```bash
node --version
```

The message `Node.js X is too old or unsupported; install Node.js 26 LTS (22.22.3+ or 24.15+ also
work)` means the same fix with a newer version. Node.js 23 and any version below
22.22.3 or 24.15 are unsupported.

### neither pnpm nor corepack found

Setup found neither `pnpm` nor Corepack. Node.js 26 ships no Corepack, and some Node.js
packages for older versions leave it out too. Install pnpm with npm, then run setup again. Use
the version after `pnpm@` in `packageManager` in `package.json`; setup prints the exact command:

```bash
npm install --global pnpm@<version>
```

On macOS and Linux, an `EACCES` error from `npm -g` means Node.js was installed system-wide. Use
fnm or nvm to install Node.js in your home folder instead.

On Node.js 22 and 24, `corepack enable` is the other fix.

### `huggingface_hub` cache-system uses symlinks by default (Windows)

Setup up to 0.1.0-alpha.3 printed this warning on Windows with Developer Mode off, while it
downloaded the reranker and tokenizer files through the Hugging Face library. It is harmless: the
library copies the files into the snapshot folder instead of linking them. Setup now downloads
these files itself; where it cannot create links, it moves each file into the snapshot folder,
without a warning and without a second copy. On an older release, set `HF_HUB_DISABLE_SYMLINKS_WARNING` to `1` in the terminal you run setup from
(PowerShell: `$env:HF_HUB_DISABLE_SYMLINKS_WARNING = "1"`) to hide it.

### `doctor` or setup says the models do not fit

Setup prints this before it downloads the models:

```text
[setup] WARNING: the models of profile <id> do not fit in this computer's <pool> (<pool>: X GB needed, Y GB available) ...
```

`uv run polder doctor` shows `[warning]` under the profile check, with advice that ends "Use a
profile with a smaller model, or one meant for this computer."

Polder added up what the profile's language models need (the model files, the memory for their
context, on the processor a second copy of part of the model that llama.cpp makes at load, and an
allowance for the rest of Polder and the operating system) and found that this computer has less.
The pool is the system memory, or the graphics memory when the profile runs the models on the
graphics processor. A warning does not stop anything: setup goes on with the download, and Polder
still starts. But models that do not fit make the computer move memory to disk, or make llama.cpp
keep part of the model on the processor, so answers come slowly.

`cpu-48gb` needs about 43 GB and `cpu-32gb` about 18 GB. If you chose one by hand on a smaller
computer, this warning can appear after an update, because older versions did not count that second
copy. Use the next smaller one there: `cpu-32gb`, or `cpu-16gb`.

Choose a profile with a smaller model, or one meant for this computer. First see which one Polder
recommends:

```bash
uv run python -m polder_sdk.profile select
```

Then, in a checkout, run setup with that profile (`py -3` instead of `python3` on Windows):

```bash
python3 tools/setup.py --profile <id>
```

In an installed Polder, stop Polder, delete `state.json` in your Polder data folder, and start
Polder again. The setup wizard opens, and model files that are already there are not downloaded
again (see [Setup wizard](operations/setup-wizard.md#changing-things-after-setup)). The wizard
does not show this check yet; run `doctor` after you finish it.

To check a profile before you choose it, or for another computer, use `profile fit`
(see [Checking whether a profile fits](operations/hardware-detection.md#checking-whether-a-profiles-models-fit)).
The numbers are estimates, and on macOS `doctor` compares against the total memory, not against
the part Metal may use, so it can say "fits" where the model is still too big. If a profile that
you think should fit gets this warning, [report it](operations/reporting-a-problem.md) with the
output of `uv run python -m polder_sdk.profile fit <id> --json`.

## Starting Polder

### "Polder did not start:", `Killed: 9`, "Polder stopped unexpectedly (signal 9)", or "macOS stopped the Python"

This happens on macOS with the downloaded bundle, not with a checkout. The extracted files still
carry the quarantine mark that macOS puts on downloads. Check the checksum of the ZIP, remove the
mark from the install folder, and start Polder again. The steps and the `/usr/bin/xattr` command
are in [macOS: Gatekeeper and quarantine](install.md#macos-gatekeeper-and-quarantine).

`Polder.command` checks for the mark before it runs the Python, for every command except `stop`.
If the mark is there, it does not start the Python: the window begins with "Polder did not
start:", explains the mark, and prints the command for your install folder, but only when the
folder holds nothing but Polder's own files. If it says Polder is not in a folder of its own, it
prints no command: extract the ZIP into a new, empty folder and start it from there. When macOS
stops the Python anyway, the window says "macOS stopped the Python that
comes with Polder" with the same command. If the window shows only "Polder stopped unexpectedly
(signal 9)", it did not print the command: follow the Gatekeeper section and run the command on
the folder that contains `Polder.command`, after you check the checksum. `Killed: 9` appears in
older builds and when you run the bundled Python from a terminal. Polder never runs the command
for you.

### Dialogs say Apple could not verify a library, or `doctor` reports "library load disallowed by system policy"

The install folder still carries the quarantine mark. **Open Anyway** approves one file only. On
macOS 27, the Python then runs, and macOS blocks each native library (`.so`, `.dylib`, `.node`)
with its own dialog; the services stay down. Do not click through these dialogs. Stop Polder,
check the checksum of the ZIP, and remove the mark from the install folder as described in
[macOS: Gatekeeper and quarantine](install.md#macos-gatekeeper-and-quarantine). Then start Polder
again. While the install folder still carries the mark, `./Polder.command` and
`./Polder.command doctor` explain it instead of starting the Python.

### pnpm not found on PATH.

run-all prints this when `pnpm` is not available in the terminal. Run the
`npm install -g pnpm@<version>` command that run-all prints; the version is the one after
`pnpm@` in `packageManager` in `package.json`. On Node.js 22 and 24, you can run this instead:

```bash
corepack enable
```

Node.js 26 ships no Corepack, so there the npm command is the only fix. Then start run-all
again.

### PyYAML is missing.

You started `tools/run-all.py` with a Python that has no Polder environment. This happens on
Windows, where run-all does not switch to the project environment by itself. Start it through uv:

```bash
uv run python tools/run-all.py --profile cpu-16gb
```

### missing prerequisites detected:

run-all lists what it cannot find, such as `node_modules missing`, a missing llama.cpp binary, or
`model missing (models/...)`. Setup has not finished. Run it again; it reuses what is in place:

```bash
python3 tools/setup.py --profile cpu-16gb
```

### error while loading shared libraries: libgomp.so.1 (Linux)

llama-server needs the OpenMP library of your distribution, and a minimal installation does not
have it. The systemd unit shows this message in `journalctl -u polder-inference@strict`. Install
the library, then start Polder or the unit again:

```bash
sudo apt install libgomp1    # Debian, Ubuntu
sudo dnf install libgomp     # Fedora, RHEL
```

### web app: the build failed (rc=1); nothing is started

run-all builds the web app before it starts the services, and that build stopped with an error.
The build's own output just above this line says why. After a `git pull` the Node packages are
often out of date. Install them, then start run-all again:

```bash
pnpm install
```

### not serving the web app: …/index.html does not exist

The API gateway prints this, with the `[api]` prefix, when it finds no web build. It then serves
only its API, and <http://127.0.0.1:3000> answers `Cannot GET /`. This happens when you start
run-all with `--skip-build` before the first build, or start the gateway on its own. Build the
web app, then restart run-all:

```bash
pnpm --filter @polder-ai/web build
```

### Nothing answers at http://127.0.0.1:4200

The API gateway serves the web app at <http://127.0.0.1:3000>. Port 4200 is the development
server, which run-all starts only with `--dev`.

### filesystem-agent skipped: agents/filesystem/config.yaml does not exist

run-all starts an agent only when it has its own `config.yaml`. Setup creates the file for the
`filesystem` agent, so you see this when setup did not finish, or when you removed the file.
Create it again:

```bash
cp agents/filesystem/config.example.yaml agents/filesystem/config.yaml
```

On Windows, use `copy` in place of `cp`. Then restart run-all.

With a data directory (`POLDER_DATA_DIR`, as in an installed bundle), the message names the file
under that directory instead (`<data>/config/agents/filesystem/config.yaml`), and `polder status`
and `polder doctor` name it too. Copy the example there, using the full paths from the message.
In PowerShell:

```powershell
New-Item -ItemType Directory -Force "<data>\config\agents\filesystem" | Out-Null
Copy-Item "<polder folder>\agents\filesystem\config.example.yaml" "<data>\config\agents\filesystem\config.yaml"
```

In bash:

```bash
mkdir -p "<data>/config/agents/filesystem"
cp "<polder folder>/agents/filesystem/config.example.yaml" "<data>/config/agents/filesystem/config.yaml"
```

Then restart run-all.

The same message for `confluence-agent` or `jira-agent` is expected. Those agents need credentials
and stay off until you configure them. The web app may then show "Confluence skipped" and "Jira
skipped" while it answers.

### ollama skipped: 127.0.0.1:11434 is already listening

Nothing is wrong. Ollama already runs, from its app or as a service, so run-all leaves it alone.

### ollama skipped: not started: no configured service uses it (classifier.backend: ollama or vision OCR)

Nothing is wrong. run-all starts Ollama only when a configured component uses it, and none does.
The message lists the settings it checked. To use Ollama, set one of them (for example
`classifier.backend: ollama` in `agents/filesystem/config.yaml`) and start again. Naming `ollama`
in `--only` starts it even when nothing uses it, but only alongside the other services you name:
`uv run python tools/run-all.py --only ollama` starts Ollama alone.
See [When run-all starts Ollama](operations/run-all.md#when-run-all-starts-ollama).

### ollama skipped: not installed; only needed for `classifier.backend: ollama` or vision OCR (optional)

Nothing is wrong. The `ollama` service in `tools/run-all.yaml` is `optional`: when the
`ollama` binary is missing, run-all prints this notice, skips the service, and starts the rest. It is
an error only for a service that is not optional. Install Ollama only if you use
`classifier.backend: ollama` or vision OCR. `uv run polder doctor` shows the same state as an OK
line: "not installed; only needed for `classifier.backend: ollama` or vision OCR".

### filesystem-agent: port 7777 is already in use. Is an earlier instance still running?

The message names a service and its port; this one shows the `filesystem-agent` and port 7777. A
process from an earlier run, or another program, holds the port. Find the process:

```bash
lsof -i :7777
```

On Windows, use `Get-NetTCPConnection -LocalPort 7777 | Select-Object OwningProcess` in
PowerShell. Stop that process, then start run-all again. Read
[Leftover processes](operations/run-all.md#leftover-processes) for more.

### Port 3000 is taken by node (pid 4242); api needs it.

`polder start` checks every port before it starts anything, and stopped because another program
holds one. The message names the program and its process id when it can; the port and the service
differ per case. When it is an earlier Polder, stop that one first:

```bash
uv run polder stop
```

If that says `Polder is not running.`, the program is a leftover of a run that ended without
cleaning up, or something else entirely.

On macOS and Linux, a run that `polder start` began and that ended in a crash, a `kill -9`, or a
Force Quit of run-all leaves its services running. Polder finds them again from the run file:
`uv run polder stop` stops them, and `uv run polder start` stops them by itself, says which it
stopped, and goes on. It signals only processes of your own user, in the session that the dead run-all led, and only
when the run file records a service group in it and its boot value matches this boot. `polder
status` and `polder start` name each group by its service and by the process name of its leader.
A port
held by any other program still stops `polder start`, as above. If some of them survive the stop,
`polder start` prints `Polder did not start.`; see
[Still running](#still-running) below.

Do it by hand only when Polder cannot: the run was started in a terminal with
`tools/run-all.py`, the run file is gone, or the process is not yours. End the program with
Activity Monitor (macOS), Task Manager (Windows), or `kill 4242` (Linux, macOS), then run
`uv run polder start` again.

### Polder is not running. A run file from an earlier run (pid …) was left behind

Polder ended without removing its run file `run.json`, for example after a crash, a forced quit,
or a restart of the computer. Nothing is wrong: `uv run polder start` and `uv run polder stop`
remove it. You can also delete the file yourself; the message names where it is.

On macOS and Linux the services of that run may still be running. `polder status` then says
`An earlier Polder (pid …) was stopped without stopping its services; these still run:` and the
names. Run `uv run polder stop`, or
simply `uv run polder start`: either one stops the leftovers first and removes the file after
they are gone. If some survive, the file stays, and a second `uv run polder stop` finds them
again. Delete the file yourself only after you checked that no service of the run is left. For the
details, see
[Leftover processes](operations/run-all.md#leftover-processes).

### Polder does not use …/run.json: … refusing it

`polder` found a run file it did not write, or one that other users can read: its owner is someone
else, its mode is not 600, it is a link, or the gateway address in it is not on `127.0.0.1`.
Somebody may have put it there to make `polder` open something else, so `polder` neither uses nor
removes it. Look at the file named in the message. If Polder is not running and you did not
expect it, delete it, then run `uv run polder start` again. If it is Polder's own file with a
loosened mode (for example after copying the data directory), `chmod 600` it on macOS and Linux.

On Windows, 0.1.0-rc.1 and earlier also refuse a run file (`… is not owned by you`) that a
Polder started with "Run as administrator" left behind, for example because the computer was shut
down while Polder ran. Restart the computer, so that no Polder runs, delete `run.json`, and start
Polder the normal way. Later versions recognize that file as yours, unless its permissions also
let in another account: then the message stays the same, and so does the remedy. You never need to
run Polder as administrator.

### … is also open to …

Windows only. Polder keeps its data directory and the folders in it (`config`, `models`, `index`,
`db`, `logs`) to your account alone. Python 3.12.4 and later give a private folder they create an
access list for SYSTEM, the Administrators group, and OWNER RIGHTS; setup creates the data
folders that way when it runs before the project's Python environment exists, and so did earlier
versions of Polder. Run-all, and the model download in setup, repair a folder whose access list is
exactly that one (with or without your own account) by themselves, when the folder is yours: the
data directory, its folders, and the folders under `config` (such as `config/agents/filesystem`).
They never repair a folder that is a link or junction, or one another account owns. Anything
else, such as `Users`, an entry inherited from the folder above, or a deny entry, Polder only
reports: setup, run-all, and `uv run polder doctor` name each folder and the accounts.

When the message names only SYSTEM, Administrators, and OWNER RIGHTS, it ends in `to leave it to
you alone, run:` and one command. Run it in PowerShell or Command Prompt. It looks like this, with
your own folder and your account's SID (`whoami /user` shows it):

```powershell
icacls "$env:LOCALAPPDATA\Polder" /grant:r "*S-1-5-21-…-1001:(OI)(CI)F" /remove:g *S-1-5-18 *S-1-5-32-544 *S-1-3-4
```

It gives your account full control first, then removes the three other accounts from that one
folder; the files and folders that inherit from it follow. It does not work through the folders
below (no `/T`): `icacls /T` would also follow a junction into a folder elsewhere. A folder below
with an access list of its own is named in a message of its own, with its own command.

When the message names another account or an inherited entry too, it lists the steps, separated
by ` ; `: first the command above, then `icacls "<folder>" /remove:g *<SID>` for the other
accounts, and `icacls "<folder>" /inheritance:r` for the entries inherited from the folder above.
Run them in that order: the first one gives your account its own entry. You can also remove any
account, including one Polder cannot name, in the folder's Properties, on the Security tab. When
the folder's path holds `$`, a backtick, `%`, or a typographic quote (`“`, `”`, `„`), which a
shell would change, the message gives no command: use the Security tab, or type the commands
yourself with the path in single quotes in PowerShell.

Run `uv run polder doctor` again: the data directory line ends in `only you can change it`. An
administrator can still take ownership of the folder and then open it: the access list keeps
other accounts out, not the computer's administrators.

When the message says `… is not owned by you`, another account owns the folder: Polder does not
repair it. A folder made by a Polder started with "Run as administrator" belongs to the
Administrators group. 0.1.0 and earlier report every such folder. Later versions accept it when
you are a member of that group and its permissions let in only you.

If the message stays, first make sure that you recognize the folder and what is in it: someone
else may have put it there. If it is the folder your own start as administrator made, open
PowerShell with "Run as administrator", with the same Windows account: `whoami /user` must show
your own SID there. Then run these two commands for each folder the message names, with your SID:

```powershell
takeown /F "<folder>"
icacls "<folder>" /grant:r "*S-1-5-21-…-1001:(OI)(CI)F" /remove:g *S-1-5-18 *S-1-5-32-544 *S-1-3-4
```

Do not add `/R` to `takeown`: it can follow a junction into a folder elsewhere. In every other
case, move your data to a folder you created.

When the message says `could not read the permissions of …` or `… has permissions Polder cannot
check`, look at the folder with `icacls "<folder>"`: every line should name your account only.

### apps in a Windows sandbox may change …

Windows only, a warning of `polder doctor` about the install folder or a folder above it. Its
permissions have an entry for an app sandbox (a SID that starts with `S-1-15-2-` or `S-1-15-3-`),
not for an account. Some apps add such an entry, often to your whole user folder. It gives no
other account access, but a sandboxed app that runs as you, and that the entry is for, could
change the files Polder runs.

If you know the app and trust it, you can leave the entry. If not, remove it from the folder the
message names: open the folder's Properties, then Security, then Advanced. An inherited entry is
removed at the folder it comes from, which the same window shows.

### Still running: …

macOS and Linux. `uv run polder stop` or `uv run polder start` tried to stop the services a crashed
run left behind, and some of them did not end. Polder prints `Still running:` with the names,
says that it keeps the run file, and says that `stop` can try again. `polder start` then adds
`Polder did not start.` and exits with code 1. Polder keeps the run file on purpose: it is the
record that lets the next attempt find the processes. Run the command again first.

If a process still runs, stop it by hand. The processes must be yours; Polder never signals
another user's processes, and neither should you. The names are services (such as `api`) or
`process group N`. List the session of the run, where `<sid>` is the pid in the earlier message
`An earlier Polder (pid …) was stopped without stopping its services`:

```bash
pgrep -l -s <sid> -u "$(id -u)"
```

Ask each process to stop, and wait a few seconds:

```bash
kill <pid>
```

Only when one is still there, use `kill -9 <pid>`. Then run `uv run polder stop` once more, which
removes the run file when nothing is left. You can also delete the file yourself, once you have
checked that no process of the session is left.

Polder cannot always see what a run left behind. When the process table cannot be read,
`polder stop` keeps the run file and says why, `polder start` warns and goes on, and
`polder status` adds a line. Look for the processes yourself, as above.

### Warning: Polder could not be started outside this window's job; it may stop when this window closes.

Windows only. The window `polder start` runs in keeps its programs in a job that ends them when
the window closes, and does not let Polder leave it. Keep the window open while you use Polder,
or start Polder from a PowerShell window you keep open, and report it: this is not verified on
every Windows setup yet.

### Polder stopped while starting (exit code 1). The last lines it wrote:

The supervisor ended before the gateway answered. The lines below the message are its own
output; the other headings on this page explain the usual ones, such as a failed web build or a
missing model. The message names the full log. Fix the cause, then run `uv run polder start`
again.

### The gateway cannot start

`polder start` stops waiting and prints `The gateway (api) could not start (restarting). Its last
error:`, followed by the last error line the gateway printed. Polder keeps running without the
gateway: run-all tries it a few more times and then reports `stays down`. `uv run polder status`
shows the same error under the `api` line, and `uv run polder doctor` reports it as a problem.

The error usually names a setting. For example, a `polder.yaml` without the `identity` section
stops the gateway with:

```text
[cause]: Error: identity.keycloak.enabled is not true, which leaves /api/* unauthenticated and keys every thread and rate limit on a browser-supplied cookie or header. Enable Keycloak sign-in, or set identity.allowAnonymousIdentity: true to run single-user on loopback.
```

For one person on this computer, with the gateway on `127.0.0.1`, add this to `polder.yaml`
(`<data>/config/polder.yaml` with a data directory, otherwise `polder.yaml` in the checkout):

```yaml
identity:
  allowAnonymousIdentity: true
```

Then restart Polder:

```bash
uv run polder stop
uv run polder start
```

`uv run polder logs` shows everything the gateway printed, for an error that the last line does
not explain.

### Polder is still starting after 600 s and keeps going in the background.

The first start builds the web app and loads the models, which can take long on a slow machine.
Polder keeps starting. See what is up, and what it prints:

```bash
uv run polder status
uv run polder logs --follow
```

Open <http://127.0.0.1:3000> once `status` shows `answers yes` for `api` and for the services
`polder start` waits for: `fusion` and `rerank` (`start_waits: true` in `tools/run-all.yaml`).

### Cannot index: no agent that can index runs in this Polder

`polder index` indexes through the filesystem agent, and that agent does not run. Either it has no
`config.yaml` (see [filesystem-agent skipped](#filesystem-agent-skipped-agentsfilesystemconfigyaml-does-not-exist)),
or Polder was started with `--only` without it. `uv run polder status` lists the services that do
not run and why. When the agent is listed but cannot start, `polder index` prints one line for it,
`Cannot index filesystem-agent: <why>`. While no index run has started, the
[setup wizard](operations/setup-wizard.md#indexing-and-restarts) offers the indexing step after
every restart.

## Indexing

### Embedding model 'BAAI/bge-m3' cannot be loaded from the local Hugging Face cache

The indexer prints this line, ending with `no shard was touched.`, and then one command. The
indexer wanted to load the bge-m3 model in its own process and could not find it offline. With the
`cpu-16gb` profile it should use the embedding server on port 8010 and needs only the tokenizer
files, so one of three things is true:

- `POLDER_PROFILE` is not set in this terminal. The printed command then contains
  `<your-profile>`. Set it (`export POLDER_PROFILE=cpu-16gb`; PowerShell:
  `$env:POLDER_PROFILE = "cpu-16gb"`) and run the pipeline again.
- The embedding server is not ready. The log says `is not usable`. Wait for it, check
  `curl http://127.0.0.1:8010/health`, and run the pipeline again.
- The tokenizer files were never downloaded. Run the command the indexer prints:

```bash
uv run python tools/download-models.py download --profile cpu-16gb
```

The message `Embedding model '...' failed to load: ...` is a different problem, such as a broken
install or too little memory. Set `logging.level` to `DEBUG` in
`agents/filesystem/config.yaml` to see the traceback.

### Skipped N file(s) with an unsupported extension (no enabled parser)

The agent found files it cannot read and left them out. The line ends with the extensions and how
many files each had, for example `rtf (2), zip (1)`; `(none)` means files without an extension.
The agent reads the extensions listed under `parsers.extensions` in
`agents/filesystem/config.yaml`. Convert the files to a listed type, such as `.txt`, `.md`,
`.pdf`, or `.docx`. If the type is listed with `enabled: false`, set it to `true`. Then run the
pipeline again:

```bash
uv run polder-filesystem-pipeline
```

The sample corpus contains only supported files, so you see this line only with your own folder.

### Polder cannot block LibreOffice's network access on this computer (bwrap did not run the check …)

Linux only. Polder starts LibreOffice for `.doc` and `.xls` only behind `bwrap --unshare-net`,
and the check that the block works failed, so the built-in readers read these files. When the
reason ends in `bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted`, `bubblewrap` is
installed but AppArmor stops it from setting up its private network. This is the default on
Ubuntu 23.10 and later. An administrator can allow `bwrap` with an AppArmor profile for that one
program; see
[LibreOffice on Ubuntu 23.10 and later](https://github.com/polder-ai/polder/blob/main/agents/filesystem/README.md#libreoffice-on-ubuntu-2310-and-later-apparmor).
When the message says that bubblewrap is not installed, install the `bubblewrap` package from
your distribution.

## After an upgrade

### Classification still uses Ollama

New setups classify documents on the local inference server (`classifier.backend: openai`). An
existing `agents/filesystem/config.yaml` keeps what it has: a file that sets `backend: "ollama"`,
or that has no `backend` key, keeps using Ollama. Setup copies `config.example.yaml` only when
`config.yaml` does not exist, so it never rewrites your file.

To switch, open `agents/filesystem/config.yaml` and set the backend under `classifier:`:

```yaml
classifier:
  backend: "openai"
```

Then start Polder and run `uv run polder index`. The inference server must answer while the
pipeline runs; check it with `curl http://127.0.0.1:8005/health`.

Every document is classified again once, because the classification cache key includes the model
name. Expect the first run after the switch to take longer than the runs that follow. A different
classifier can also place a few files in another domain, which moves them to another index shard.
Compare the two on your own files first with the
[classifier eval](https://github.com/polder-ai/polder/blob/main/agents/filesystem/eval/README.md).

The `apple-silicon-36gb` and `strix-halo-128gb` profiles run no inference server, so their profile
overlay keeps `ollama` as the backend. Leave those on Ollama.

### Keycloak sign-in fails after an upgrade: the token algorithm is not allowed

This applies only when you sign in through Keycloak (`identity.keycloak.enabled: true`). Since
0.1.0-beta.2, the gateway accepts a token only when it is signed with an algorithm listed in
`identity.keycloak.tokenAlgorithms`. The default is `[RS256]`, Keycloak's realm default. A realm
that signs with another algorithm fails at sign-in, and the gateway log says:

```text
token exchange or verification failed: token is signed with "ES256", which identity.keycloak.tokenAlgorithms (RS256) does not allow; add the realm's algorithm to that list
```

Add the realm's algorithm to `polder.yaml` and restart Polder. Only asymmetric algorithms are
accepted:

```yaml
identity:
  keycloak:
    tokenAlgorithms: [ES256]
```

The gateway also requires an `exp` claim on every token and allows 30 seconds of clock skew
(`identity.keycloak.clockToleranceSeconds`, 0 to 300). `polder.example.yaml` lists both keys.

## Asking questions

### No relevant information was found in the connected sources. Try rephrasing your question.

The agents returned no passages for your question. Either the corpus does not contain the answer
(the second tutorial question is built that way), or nothing is indexed yet. If you have not run
the pipeline since you changed the folder, run it:

```bash
uv run polder-filesystem-pipeline
```

Remember to set `POLDER_PROFILE` in that terminal first.

Right after setup, run `uv run polder doctor` (bundle: `./Polder.command doctor` on macOS,
`.\Polder.cmd doctor` on Windows). If no index run has started since the setup, it warns:

```text
No index run has started since the setup: questions find nothing until the documents are indexed.
```

Start Polder if it does not run, then index the documents: `uv run polder index` (bundle:
`./Polder.command index` or `.\Polder.cmd index`). Once an index run has started, `doctor` prints
`an index run started at <time>`. The warning checks only that a run started, not that it
finished: `uv run polder logs --follow` shows the progress. The chat does not show a skipped
"gateway" source for this case.

### None of the sources could be reached.

The web app could not reach any agent. The `filesystem-agent` is not running, perhaps because
run-all skipped it (see above), or run-all is not running at all. Start run-all again:

```bash
python3 tools/run-all.py --profile cpu-16gb
```

### The local answer model is not available.

The inference server on port 8005 or the fusion service is not running yet. The model can take a
while to load after start. Check:

```bash
curl http://127.0.0.1:8005/health
```

`{"status":"ok"}` means ready. Ask again when it answers.

The message also appears right after a start, before the fusion service answers, and while
fusion restarts. Wait a moment and ask again.

A question sent straight to `POST /api/ask` in that window gets HTTP 503 `fusion_unavailable`
("Polder is still starting, or the answer model is not running. Try again in a moment.").

### inference 401 (the server refused the API key; restart Polder if the key changed)

A log line of an agent or of fusion. The inference server on this computer needs an API key, and the
service sent none or an old one. This concerns [installed inference
tiers](deployment.md#5-inference-tiers):

- The tiers were installed again or got a new key while Polder was running. A service reads the key
  when it starts: restart Polder.
- The account that runs Polder may not read the key file. run-all then also warns `the installed
  inference tiers have an API key Polder cannot use` and says why. On Linux, add the account to the
  group of the file and sign in again; on Windows, run `deploy\windows\install-as-task.ps1` again
  with `-ConsumerUser <account>`. Then restart Polder.

### Could not use …; this answer may be incomplete

A line under an answer. The source it names did not answer in time, or failed, and the answer was
made from the other sources. "The files of this chat" are the files you added to the chat. A count or a total can be too low. In a question that searches every
source:

- Once one source has returned hits, the others get `api.sources.extraWaitMs` more (30 seconds by
  default). The first search after a start may take longer, because it loads the embedding model.
- When `api.sources.pauseAfterTimeouts` different questions in a row (3) time out, the source is
  skipped at once for `api.sources.pauseMs` (5 minutes), as long as another source works. Then one question tries it again. An answer from the source
  ends the pause.

What to do:

- To search the source anyway, pick it with `@` in the chat box. Polder then waits for it, up to
  `agents.<id>.timeoutMs`, and an answer also ends the pause.
- Look for the name of the agent in the log (`uv run polder logs`). When its searches hang, restart
  Polder.
- When the source is healthy but slow, for example during an index run, raise
  `api.sources.extraWaitMs` in `polder.yaml` and restart Polder. With `extraWaitMs: 0` and
  `pauseAfterTimeouts: 0`, every question waits for every source.

An agent that has not run since the gateway started, such as Jira before you configure it, is not
named.

### All sources were skipped or returned an error. Try again shortly.

Shown under the title "No answer available". Every agent failed or timed out. Look at the
output in the run-all terminal, which names the failing service, and see the messages above.
