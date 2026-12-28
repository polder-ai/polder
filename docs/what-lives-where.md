# What lives where

This page lists what setup and the first run put on your machine, where each part lands, and how
to remove everything again. Sizes are in one table: see
[What it costs](first-answer.md#what-it-costs). The kind names below match that table.

Polder runs in one of two modes, and one environment variable, `POLDER_DATA_DIR`, picks the mode:

- **Checkout mode**: `POLDER_DATA_DIR` is not set. This is how a Git checkout runs, including the
  [quickstart](first-answer.md). Polder keeps every file it creates inside the repository folder,
  except two model stores and the package caches of the tools it uses. Git ignores everything
  Polder creates inside the repository, so none of it can end up in a commit.
- **Data-directory mode**: `POLDER_DATA_DIR` names a folder. Everything Polder writes while it
  runs (configuration, models, indices, databases, logs) goes into that one folder. The
  installation itself (the code, `.venv/`, `node_modules/`, the web build, llama.cpp) stays where
  it is. In a [downloaded bundle](install.md) the launcher sets the variable for you. In a Git
  checkout it never does: you set it yourself.

## The data directory

A bundle uses the per-user folder your operating system intends for application data:

| OS | Data directory |
|---|---|
| macOS | `~/Library/Application Support/Polder` |
| Windows | `%LOCALAPPDATA%\Polder`, which is `AppData\Local\Polder` in your user folder |
| Linux | `$XDG_DATA_HOME/polder`, or `~/.local/share/polder` when `XDG_DATA_HOME` is not set |

The folder name stays `Polder` (`polder` on Linux) whatever the product is called. You can point
`POLDER_DATA_DIR` at any other folder; the value must be an absolute path, and a relative one
stops setup, run-all, the services, and the gateway with an error. On Windows that means a drive
letter followed by a backslash, or a network share (`\\server\share`); a path such as `C:Polder`
or `\Polder` is refused too. `~` and `~/` stand for your home folder. Spaces and non-ASCII
characters in the path are fine. Set the variable in every terminal that runs Polder: a process
without it reads and writes the checkout.

Setup and run-all create the data directory and its folders so that only you can open them: mode
700 on macOS and Linux, and on Windows an access list that grants your account alone (not
SYSTEM, the Administrators group, or OWNER RIGHTS). They warn when `config/` or the models folder
belongs to someone else or other users can write to it, and on Windows when its access list lets
in any other account; `uv run polder doctor` checks the data directory and its folders the same
way. On Windows, a folder of the Administrators group counts as yours when you are a member and
its access list lets in only you: a first start with "Run as administrator" leaves it that way.
On a network share, that group is the one of the other computer: its administrators can open the
folder too.
On Windows, run-all (and the model download in setup) repairs a data folder you own, or a
folder under `config`, whose access list is exactly the one Python itself gives a private folder
(SYSTEM, Administrators, and OWNER RIGHTS, with or without your account), as setup leaves it when
it runs before the project's Python environment exists; it skips links and junctions. Polder
changes no other permissions of a folder that already exists: the warning names the `icacls`
commands that leave it to you (see [Troubleshooting](troubleshooting.md)). An administrator can
still take ownership of a folder and then open it: the access list keeps other accounts out, not
the computer's administrators.

## Where each part lands

| Part | Created by | Checkout mode | Data-directory mode | Kind in the cost table |
|---|---|---|---|---|
| The Python environment | `tools/setup.py` (`uv sync --all-packages`) | `.venv/` | `.venv/` in the installation | Python and Node packages |
| The Node.js packages | `tools/setup.py` (`pnpm install`) | `node_modules/` | `node_modules/` in the installation | Python and Node packages |
| The built web app, which the API gateway serves on <http://127.0.0.1:3000> | `tools/run-all.py`, on the first start and after the web app's sources change | `apps/web/dist/` | `apps/web/dist/` in the installation | none (about 2 MB, with the compressed copies) |
| The llama.cpp build for your OS, and `active.json`, which records the active install | `tools/setup.py` (`tools/setup-llama.py`) | `runtime/llama.cpp/` | `runtime/llama.cpp/` in the installation | llama.cpp |
| `bge-m3-f16.gguf` and `Qwen3.5-4B-Q4_K_M.gguf` | `tools/setup.py` (`tools/download-models.py`), or `tools/model-pack.py import` | `models/` | `<data>/models/` | GGUF models |
| `models--BAAI--bge-m3` (tokenizer files only) and `models--cross-encoder--mmarco-mMiniLMv2-L12-H384-v1` (the reranker) | `tools/setup.py` (`tools/download-models.py`), or `tools/model-pack.py import` | the Hugging Face cache (see [outside the repository](#outside-the-repository)) | `<data>/models/huggingface/hub/` | Hugging Face snapshots |
| The platform configuration, `polder.yaml`, a copy of `polder.example.yaml`; edit it to change the platform settings | you, optionally, in checkout mode; `tools/setup.py` in data-directory mode, unless `POLDER_CONFIG` is set or the checkout has a `polder.yaml` | `polder.yaml` | `<data>/config/polder.yaml` | none |
| The filesystem agent's configuration, a copy of `config.example.yaml`; edit it to change what the agent indexes | `tools/setup.py` | `agents/filesystem/config.yaml` | `<data>/config/agents/filesystem/config.yaml` | none (a few kilobytes) |
| `filesystem.db` (extracted text), one `fsdocs_<DOMAIN>.faiss` index file per topic with a metadata file and a keyword index (`fsdocs_kw_<DOMAIN>.sqlite`) beside it, and `media/` for images | `uv run polder-filesystem-pipeline` | `agents/filesystem/data/` | `<data>/index/filesystem/` | grows with your corpus |
| Projects: one folder per project, named by its id (a UUID), with `project.db` (the documents' status and extracted text), `files/` (the uploads, stored as `<document id>.<extension>`), `index/` (the project's search index) and `media/` (images read from the documents; Polder never shows them) | the filesystem agent, when you upload the first document into a project | `agents/filesystem/data/projects/<id>/` | `<data>/index/filesystem/projects/<id>/` | grows with your uploads |
| `filesystem.log` and the `potential-domains` files | the filesystem agent | `agents/filesystem/logs/` | `<data>/logs/filesystem/` | grows with use |
| The Confluence and Jira agents' database, index files, media, and exports, once you configure them | their pipelines | `agents/<id>/data/` and `agents/<id>/exports/` | `<data>/index/<id>/` | grows with your corpus |
| Their log files | the agents | `agents/<id>/logs/` | `<data>/logs/<id>/` | grows with use |
| `state.json`: the chosen system profile and a fingerprint of the hardware it was chosen for (OS, CPU and GPU names, memory) | `tools/setup.py`, after a successful run with a profile (`python -m polder_sdk.profile record`) | `data/state.json` | `<data>/state.json` | none (under a kilobyte) |
| `index-state.json`: when run-all last started an index run (`index_started_at`); the setup wizard and `polder doctor` read it | `tools/run-all.py`, when an index request starts an agent or finds one running; never on a refused request | `data/index-state.json`, next to `state.json` | `<data>/index-state.json` | none (under a kilobyte) |
| `threads.db` (chat threads, roles, saved settings, audit log, ratings of answers, and the names, owners, and document names of projects) | the API gateway, on first start | `data/` | `<data>/db/` | grows with use |
| `threads-before-update-<number>.db` in `before-update/`: a copy of `threads.db` from before an update changed it, readable only by you; the last three stay, and they also hold chats you deleted since (see [Go back to the previous version](install.md#go-back-to-the-previous-version)) | the API gateway, on the first start of a version that changes the database | `data/before-update/` | `<data>/db/before-update/` | at most three times `threads.db` |
| `admin-token` (single-user mode only; see [Settings and the admin token](operations/settings.md)) | the API gateway, on first start | `data/` | `<data>/admin-token` | none (a few bytes) |
| The uploaded logo: one folder with a random name, holding the logo and its icons as PNG files (see [The logo](operations/settings.md#the-logo)); a new upload replaces it | the API gateway, when an admin uploads a logo | `data/branding/` | `<data>/branding/` | none (at most about 8 MB) |
| `logo-<id>.ico`: the uploaded logo as a Windows icon, for the status icon and the Start menu shortcut; `.\Polder.cmd shortcut` removes the ones of earlier logos | the launcher (Windows), when the status icon starts or `.\Polder.cmd shortcut` runs while a logo is uploaded | none | `<data>/launcher/` | none (under 50 KB each) |
| `api.log`, only after you set `observability.logRotation.enabled` to `true`: ids, sizes, codes, and error types, and with sign-in the user names (see [Security and privacy](security.md)), never a question, an answer, a file name, or document text | the API gateway | `data/` | `<data>/logs/api/` | grows with use |
| run-all's daily log | `tools/run-all.py` | none, unless you pass `--log-dir <dir>` (see [Running the platform](operations/run-all.md#logs)); under `polder start`, `data/logs/run-all/` | `<data>/logs/run-all/`, unless you pass `--log-dir` or set `logging.dir` | grows with use |
| `run-all.console.log`: what run-all prints before its daily log is open (at most 1 MB, readable only by you), overwritten on every start | `uv run polder start` | `data/logs/run-all/` | `<data>/logs/run-all/` | none (a few kilobytes) |
| `run.json`: the port and token of run-all's control channel, readable only by you (mode 600 on Linux and macOS, an owner-only access list on Windows); on macOS and Linux it also records the process groups of the services, so `polder` can stop the leftovers of a crashed run; removed when run-all exits, and a leftover is removed by the next `polder start` or `polder stop` | `tools/run-all.py`, while it runs | `data/run.json`, next to `state.json` | `<data>/run.json` | none (under a kilobyte) |
| `tray.lock`: an empty lock file that the running macOS menu bar icon holds, so only one icon runs per user and installation; the file stays after the icon ends | the status icon (macOS) | `data/tray.lock`, next to `run.json` | `<data>/tray.lock` | none (empty) |
| `tray.json`: whether the Windows status icon shows notifications; without the file it does | the status icon (Windows), when you choose "Show notifications" in its menu | `data/tray.json`, next to `run.json` | `<data>/tray.json` | none (under a kilobyte) |
| `tray.log`: errors of the macOS menu bar icon, never document contents (at most 256 KB, plus one older copy) | the status icon (macOS) | `data/logs/tray/` | `<data>/logs/tray/` | none (under 512 KB) |

`<data>` is the data directory and `<id>` an agent: `confluence` or `jira`.

In a bundle, the Python and Node.js runtimes are in `runtime/python/` and `runtime/node/` of the
install folder in place of `.venv/` and `node_modules/`, and llama.cpp is in `runtime/llama.cpp/`.
The gateway's own packages are in `apps/api/node_modules/` and the web build is in
`apps/web/dist/web/browser/`. The models come from the setup wizard, and they land in
`<data>/models/`.

In checkout mode the paths come from the files that configure them. The agent paths come from
`agents/<id>/config.yaml`: relative paths resolve against the folder of that file. The gateway
paths come from `polder.example.yaml` (`threads.databasePath`, `observability.logRotation.file`)
and resolve against the repository root. The models come from `target_path` in
`tools/models.yaml` and `model` in `tools/run-all.yaml`, relative to the repository root.

## Projects

The documents you upload into a [project](projects.md) live in a folder of their own for each
project, under the `projects.dir` setting of the filesystem agent (`data/projects` by default).
In the table above that is the Projects row. These rules follow from it:

- **The shared file index never includes them.** The pipeline scan always skips the projects
  folder, even when a source root contains it, for example when you index your home folder and
  the data directory is inside it. Project uploads are never classified into the shared domains,
  and a question asked without a project never searches them.
- **Files of a chat live there too.** A file added to a [chat](chat-files.md) is stored in a
  hidden project folder of its own, and stays until the chat is deleted. A backup or a sync
  service that holds the data directory includes it. The extracted text is stored in `threads.db`
  as the snippets of the answers.
- **The gateway keeps the names.** The project name, its owner, and the display name of each
  document are in `threads.db`. The filesystem agent only knows ids. Deleting a project in the
  web app removes both sides. If you delete a project's folder by hand, the project stays in the
  list and its documents show as failed with "The stored file is missing on the server".
- **Files without a name stay.** After you put an older `threads.db` back, the files of newer projects
  have no name in it. Polder 0.2.0 and later do not show those projects and do not delete them; version
  0.1.1 and older can delete them at their start (see [Go back to the previous
  version](install.md#go-back-to-the-previous-version)). At each start the
  gateway logs their ids ("the agent has projects this database does not know"). The uploads are in
  `files/` in the folder with that id. When you do not need them, stop Polder and delete the folder.

Everything in the project folder is plain, so keep the data directory private to your operating
system account.

## What a backup holds

`polder backup <folder>` makes a new folder `polder-backup-<date>-<time>` in the folder you name, which
only you can open, and copies there what Polder cannot make again: `threads.db`, the configuration, the
uploaded logo, the project folders without their search index, and `uploads.db`, the list of files that
Polder put in your documents folder. In a checkout that includes `.env`, `polder.yaml`, and the
`config.yaml`, `domains.yaml`, `libreoffice.json`, and `ocr.json` of each agent. A configuration file
that a variable names, such as `POLDER_CONFIG` in the shell or in `.env`, goes to
`config/from-environment/<variable>/`. The other folders are always those of the data directory. The
databases are written again for the copy, so the text of chats and documents you deleted is not in it.

It never holds the models, the logs, the search indexes and databases of the agents, incognito
sessions, `admin-token`, `state.json`, or the copies in `before-update/`. The backup is not encrypted.
The command refuses a folder that Polder indexes: a backup there would be searchable.
See [Back up your data](install.md#back-up-your-data) for the command and the way back.

## Ratings of answers

When an administrator has turned on [ratings of answers](security.md#ratings-of-answers), they are in
`threads.db`, next to the chats:

- **A private rating** is deleted with its chat, also when Polder deletes the oldest chats
  (`threads.lastN`).
- **A shared rating** also holds a copy of the question and the titles of the cited documents. It is
  deleted when the user deletes the chat. When Polder deletes the chat because of `threads.lastN`,
  the copy stays, without the user and the chat, until an administrator removes it.
- **Turning ratings off deletes nothing.** They are there again when you turn them on.

An export of shared ratings is a file in the download folder of the administrator's browser. Polder
keeps no copy and does not delete it.

## How data-directory mode finds and moves files

**Configuration.** Each component looks for its configuration in the data directory before the
repository, and an explicit choice still wins:

- `polder.yaml`: `POLDER_CONFIG`, then `<data>/config/polder.yaml`, then `polder.yaml` in the
  repository, then `polder.example.yaml` there.
- An agent: its `--config` option, then its variable (for example `POLDER_FILESYSTEM_CONFIG`),
  then `<data>/config/agents/<id>/config.yaml`, then `agents/<id>/config.yaml`, then the
  example. run-all starts an agent when either `config.yaml` exists.

**Relative paths of writable files.** The same configuration files work in both modes. In
data-directory mode a relative path to something Polder writes moves into the data directory,
and its first folder names the checkout folder it replaces:

| Configured path | Checkout mode | Data-directory mode |
|---|---|---|
| `data/filesystem.db` in an agent configuration | `agents/filesystem/data/filesystem.db` | `<data>/index/filesystem/filesystem.db` |
| `data` (an agent's `embeddings.index_dir`) | `agents/filesystem/data/` | `<data>/index/filesystem/` |
| `exports` in an agent configuration | `agents/jira/exports/` | `<data>/index/jira/exports/` |
| `logs/filesystem.log` in an agent configuration | `agents/filesystem/logs/filesystem.log` | `<data>/logs/filesystem/filesystem.log` |
| `data/threads.db` (`threads.databasePath`) | `data/threads.db` | `<data>/db/threads.db` |
| `data/api.log` (`observability.logRotation.file`) | `data/api.log` | `<data>/logs/api/api.log` |
| `models/Qwen3.5-4B-Q4_K_M.gguf` (`tools/models.yaml`, `tools/run-all.yaml`) | `models/Qwen3.5-4B-Q4_K_M.gguf` | `<data>/models/Qwen3.5-4B-Q4_K_M.gguf` |

Absolute paths never move. A relative path that would climb out of its folder, such as
`data/../../x`, stops the component with an error: write an absolute path for a location outside
the data directory. Relative paths to files Polder only reads, such as an agent's source
folders, its taxonomy file, or a local model of the research mode, resolve against the agent's
folder in the installation, where the example configuration and `domains.example.yaml` are. That
is why the copied example still indexes `examples/corpus`. Use absolute paths for folders of your
own.

**Hugging Face cache.** run-all and `tools/download-models.py` set `HF_HOME` to
`<data>/models/huggingface`, so the reranker and the tokenizer load from the data directory. An
`HF_HOME` that is already set in your environment wins, and `HF_HUB_CACHE` overrides both, as
Hugging Face documents.

**Unfinished downloads and model packs.** An interrupted download leaves `<file>.part` and a small
`<file>.part.json` record next to the GGUF file, or in the `blobs/` folder of the Hugging Face
cache; the next download continues from there. `tools/model-pack.py import` puts the files of an
offline model pack in the same places as a download. See
[Model downloads and packs](operations/model-downloads.md).

## Moving the models to another disk

The models take most of the space. To keep them elsewhere, in either mode, set an absolute path
as `paths.modelsDir` in your `polder.yaml`.

Start from a copy of `polder.example.yaml`, never from an empty file. Once a `polder.yaml`
exists, the services read it instead of the example, without merging the two, and every setting
it leaves out falls back to the default in the code. Some of those defaults are closed: without
`identity.allowAnonymousIdentity: true` the gateway refuses to start until you configure sign-in.
In data-directory mode `tools/setup.py` creates the copy for you as
`<data>/config/polder.yaml`; in checkout mode copy `polder.example.yaml` to `polder.yaml`
yourself. Then change the one key in that copy, and leave the rest as it is:

```yaml
# In your copy of polder.example.yaml: only this value changes (it was "").
paths:
  modelsDir: /Volumes/Models/polder
```

On Windows use a full path that starts with a drive letter. The GGUF files then live in that
folder and the Hugging Face files in its `huggingface/` subfolder. Download them there with
`tools/setup.py` (or `tools/download-models.py download`), or move the existing files yourself. A
relative value is an error.

Choose a folder only you can write to. llama.cpp parses the model files it loads, so anyone who
can replace a file there can feed the servers a file of their choosing; that is why the
downloads are pinned to a checksum. `tools/download-models.py` creates a missing folder
owner-only and warns about a folder other users can write to. It also leaves a `.polder-models`
file in the folder, which marks it as Polder's for the cleanup tool (see below).

## Outside the repository

| Where | Holds | Kind in the cost table |
|---|---|---|
| The Hugging Face cache: `~/.cache/huggingface/hub`, or the folder `HF_HUB_CACHE` names, or `HF_HOME/hub`. In data-directory mode, or with `paths.modelsDir`, the cache is in the models folder instead (see above). | `models--BAAI--bge-m3` (tokenizer files only) and `models--cross-encoder--mmarco-mMiniLMv2-L12-H384-v1` (the reranker) | Hugging Face snapshots |
| The Ollama model store | Only if you use the Ollama backend: the `qwen3:4b` model that `setup.py --with-ollama` pulled. A default setup does not create it. | none (the table lists only what a default setup downloads) |
| The uv and pnpm caches | Downloaded packages | Python and Node packages |

On Windows, `~` is your user folder (`$HOME` in PowerShell). Ollama decides where its store
lives; this repository does not set it. The default is `.ollama/models` in your user folder, and
the `OLLAMA_MODELS` variable overrides it. To see where uv and pnpm keep their caches, run
`uv cache dir` and `pnpm store path`.

## Remove everything

Stop Polder first (`uv run polder stop`, or Ctrl+C in the run-all terminal). For a bundle, see
[Uninstall](install.md#uninstall).

**Inside the repository.** The simplest way is to delete the `polder` folder. To keep the
checkout and remove only what setup and the first run created, list what Git ignores, then delete
it:

```bash
git clean -ndX    # dry run: lists every ignored file and folder that would go
git clean -fdX    # deletes them
```

This also deletes ignored files you made yourself, such as `.env`, `polder.yaml`, or an edited
`agents/filesystem/config.yaml`. Read the dry-run list before you run the second command.

**The data directory.** In data-directory mode, delete the folder `POLDER_DATA_DIR` names. That
removes your configuration, the models (unless `paths.modelsDir` put them elsewhere), the
indices, the chat threads, and the logs at once. On macOS and Linux:

```bash
rm -rf "${POLDER_DATA_DIR:?}"    # stops with an error when the variable is not set
```

In Windows PowerShell:

```powershell
Remove-Item -Recurse -Force "$env:POLDER_DATA_DIR"
```

**Outside the repository.** Remove the models Polder downloaded. If you never pulled an Ollama
model (the default), skip the `ollama rm` line:

```bash
ollama rm qwen3:4b
rm -rf ~/.cache/huggingface/hub/models--BAAI--bge-m3 ~/.cache/huggingface/hub/models--cross-encoder--mmarco-mMiniLMv2-L12-H384-v1
```

In Windows PowerShell:

```powershell
ollama rm qwen3:4b
Remove-Item -Recurse -Force "$HOME\.cache\huggingface\hub\models--BAAI--bge-m3", "$HOME\.cache\huggingface\hub\models--cross-encoder--mmarco-mMiniLMv2-L12-H384-v1"
```

If you set `HF_HUB_CACHE` or `HF_HOME`, use that folder in place of `~/.cache/huggingface/hub`.
In data-directory mode the two Hugging Face folders went with the data directory, so only
`ollama rm` is left. Other programs may share the Hugging Face cache, so remove only these two
folders. To clear the package caches, run `uv cache clean`. The pnpm store keeps packages for
other projects too, so `pnpm store prune` removes only packages no project uses.

To find model files Polder no longer references after an upgrade, run
`uv run python tools/cleanup-models.py`. It reports them and deletes nothing unless you add
`--apply`. It looks in the models folder of the active mode and only ever deletes regular
`.gguf` files there, never a folder or a link. It refuses a models folder that is your home
folder or the root of a drive, and in a models folder outside the repository it deletes without
asking (`--apply -y`) only when the `.polder-models` file is there.
