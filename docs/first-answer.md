# Tutorial: get your first cited answer

In this tutorial you clone Polder, set it up on one laptop, index eight sample documents, ask a
question about them, and see which document the answer cites. You follow one path and type every
command as shown.

Polder is in beta. This tutorial runs Polder from a Git checkout. If you only want to use it, the
[install guide](install.md) has a download for Windows and macOS instead. The path below has been
verified on macOS with Apple Silicon and on a Windows 11 laptop (x86-64, from a partly warm
install), with Ollama as the document classifier. Since then the classifier runs on the inference
server by default, and no Ollama is needed. That change was verified end to end on Windows 11 with
the `amd-unified-64gb` profile (a fresh data directory, no Ollama installed, the sample corpus
classified and a cited answer); the `cpu-16gb` profile and macOS were not re-verified without
Ollama. Linux has not been verified yet. The page shows the Windows form where it differs and
[Troubleshooting](troubleshooting.md) lists the messages you may meet.

Four terms you will see:

- A **profile** is a small YAML file that tunes Polder for one class of hardware. You use
  `cpu-16gb`: one machine with 16 GB of RAM, no GPU required. See
  [System profiles](https://github.com/polder-ai/polder/blob/main/profiles/README.md).
- An **agent** is a service that reads one kind of data source and answers search requests. You
  use the `filesystem` agent, which reads a folder of files.
- An **index** is a searchable copy of your documents. Polder cuts each document into chunks and
  stores an **embedding** for each chunk: a list of numbers that represents the meaning of the
  text, so Polder can find passages by meaning and not only by exact words.
- A **classifier** sorts each file into a topic while Polder indexes. By default it runs on the
  same local inference server that writes the answers, so you install nothing extra for it.
  [Ollama](https://ollama.com), a program that runs language models on your machine, is an
  optional replacement for it.

## Before you start

Install these first. Each check command prints a version.

| Tool | Minimum | Check |
|---|---|---|
| Git | any recent version | `git --version` |
| Python | 3.12, only to run the setup script | `python3 --version` (Windows: `py -3 --version`) |
| [uv](https://docs.astral.sh/uv/getting-started/installation/) | 0.9 | `uv --version` |
| [Node.js](https://nodejs.org) | 26 LTS (22.22.3+ on the 22 line, or 24.15+, also work) | `node --version` |
| pnpm (or Corepack) | Node.js 26 ships no Corepack: install pnpm with `npm install -g pnpm@<version>`. Corepack ships with Node.js 22 and 24. | `pnpm --version` or `corepack --version` |
| A C/C++ toolchain | for one native Node module (`better-sqlite3`) | see below |

Toolchain: Xcode Command Line Tools on macOS, `build-essential` and Python 3 on Debian and
Ubuntu, Visual Studio Build Tools on Windows.

You do not need Ollama for this tutorial. Two cases still need it: the `apple-silicon-36gb` and
`strix-halo-128gb` profiles, which run no inference server and so keep Ollama as the classifier,
and the optional vision OCR. For those, install Ollama, start it, and add `--with-ollama` to the
setup command in step 2.

You also need an internet connection for step 2. Polder never downloads anything after setup.

### What it costs

Measured on 2026-11-13 on a fresh clone with empty model caches (macOS, Apple Silicon, profile
`cpu-16gb`). Python and Node packages came from warm caches in that run; their sizes are what the
packages take on disk. That run also pulled the Ollama classifier model (`qwen3:4b`, 2.5 GB
download, 2.3 GB in the Ollama model store). The table leaves it out, because the default no longer
needs it. The totals are the measured totals minus that row; nobody has measured a setup without
it yet.

| Kind | What | Download | Disk in the repository | Disk outside the repository |
|---|---|---|---|---|
| GGUF models | `bge-m3-f16` and `Qwen3.5-4B-Q4_K_M` | 3.9 GB | 3.6 GB (`models/`) | none |
| Hugging Face files | reranker (6 files) and the bge-m3 tokenizer (5 files) | 0.5 GB | none | 0.5 GB (Hugging Face cache) |
| llama.cpp | one archive for your platform | 16 MB | 39 MB (`runtime/`) | none |
| Python and Node packages | `.venv/` and `node_modules/` | not measured (the caches were warm) | 1.7 GB | uv and pnpm caches, about 1.9 GB |
| **Total** | | **4.4 GB** of models, plus the packages | **about 5.5 GB** | **about 2.4 GB** |

Memory: with every service running the stack uses about 8 GB, and up to about 13.6 GB while the
classifier model is loaded during indexing (sum of resident memory, which counts shared model
pages more than once). Both figures were measured with Ollama and are not re-measured: the
default classifier shares the model that already runs, so the indexing peak should be lower, but
nobody has measured it. On a machine with exactly 16 GB that is tight; it has not been measured on
one yet. Time: about 14 minutes from clone to first answer on a fast connection, of which about
10 minutes is downloading. That time included the Ollama model, and it is also not re-measured.

GB is 10^9 bytes. Close other heavy programs while Polder runs. For where each part lands, see
[What lives where](what-lives-where.md).

## 1. Get the code

```bash
git clone https://github.com/polder-ai/polder.git
cd polder
git checkout "$(git describe --tags --abbrev=0)"
```

The `main` branch is work in progress. The last command checks out the newest release tag instead
([ADR 0005](adr/0005-trunk-based-development.md)). Git then reports a "detached HEAD". That is
expected. On Windows, run these commands in PowerShell or Git Bash.

## 2. Set up

Make `pnpm` available at the version the repository pins. Node.js 26 ships no Corepack, so
install pnpm with `npm install -g pnpm@<version>`, the version after `pnpm@` in `packageManager`
in `package.json`. Setup and `polder doctor` print the exact command. On Node.js 22 and 24,
`corepack enable` does the same. Then run setup:

```bash
python3 tools/setup.py --profile cpu-16gb
```

On Windows, use `py -3` in place of `python3`.

Setup checks uv, Node.js, and pnpm. If a check fails, it stops before it downloads anything.
Then it installs the Python and Node packages, downloads llama.cpp and the models for `cpu-16gb`
(checked against pinned checksums), and creates `agents/filesystem/config.yaml` from
`agents/filesystem/config.example.yaml`. That file points the agent at the sample corpus in
`examples/corpus/` and sets the classifier to the local inference server.

Setup ends with `done. Next:` and the commands for steps 3, 4, and 6. A failed setup is safe to
run again: each step reuses what is already in place. When something does not work,
`uv run polder doctor` checks what Polder needs and says how to fix it.

## 3. Start Polder

```bash
uv run polder start
```

The command is the same on Windows. Instead of typing it, you can also double-click
`Polder.command` (macOS) or `Polder.cmd` (Windows) in the `polder` folder.

`polder start` checks that the ports Polder needs are free, starts every service in the
background, waits until Polder answers, and opens <http://127.0.0.1:3000> in your browser. It uses
the profile setup recorded for this computer (`cpu-16gb` here). On the first start it builds the
web app and loads the models, which can take a few minutes on a slow machine; it prints a line
every few seconds while it waits. You can close the terminal afterwards: Polder keeps running.

To see what runs, and whether each part answers:

```bash
uv run polder status
```

The `confluence-agent` and `jira-agent` lines say they do not run, because they have no
`config.yaml` of their own. That is expected: this tutorial uses only the `filesystem` agent.

## 4. Index the sample corpus

```bash
uv run polder index
```

This starts the indexing in the background: Polder reads the files, sorts them into topics with
the local inference server, and builds the index. It is the slowest step. Follow it with:

```bash
uv run polder logs --follow
```

First a line that contains `[pipeline] done` appears: the files are read and sorted. Then the
index is built, which ends with a `=== Summary ===` table that lists the number of vectors per
topic. Press Ctrl+C to stop following the log; the indexing itself goes on. If an error appears
instead, see [Troubleshooting](troubleshooting.md).

??? note "For developers: everything in one terminal"

    `python3 tools/run-all.py --profile cpu-16gb` (Windows:
    `uv run python tools/run-all.py --profile cpu-16gb`) runs every service in the foreground and
    prints their output; Ctrl+C stops it. Index in a second terminal with
    `POLDER_PROFILE=cpu-16gb uv run polder-filesystem-pipeline` (PowerShell:
    `$env:POLDER_PROFILE = "cpu-16gb"; uv run polder-filesystem-pipeline`). `uv run polder status`
    and `uv run polder stop` work for that run too.

## 5. Ask a question

Open <http://127.0.0.1:3000>. The API gateway serves the web app there, on the same address as
its API. On loopback the app runs in single-user mode, so there is no sign-in. Type this question, one of the demo questions in the
[sample corpus guide](https://github.com/polder-ai/polder/blob/main/examples/README.md):

> How quickly must the on-call engineer acknowledge a SEV1 page?

The answer says within 10 minutes and that the pager then escalates to the secondary. Under it,
the citation names the document `oncall-runbook.md`. That is the point of Polder: every answer
points back to the file it came from.

Now ask something the documents cannot answer:

> What is the salary range for a senior engineer?

No sample document mentions salaries, so a grounded answer says it found nothing and does not
invent a figure.

## 6. Stop Polder

```bash
uv run polder stop
```

Polder asks every service to shut down cleanly, waits up to 20 seconds, and then says which
services stopped cleanly and which it had to stop hard.

## Where to go next

- To index your own folder, set `POLDER_FILESYSTEM_ROOT` to its absolute path in the terminal
  where you run `uv run polder start` (or in `.env`), start Polder again, and run
  `uv run polder index`. The agent
  indexes the file types enabled under `parsers.extensions` in
  `agents/filesystem/config.yaml`, which includes `.txt` and `.md`.
- If you set Polder up before the classifier moved to the inference server, your
  `agents/filesystem/config.yaml` still uses Ollama. See
  [After an upgrade](troubleshooting.md#after-an-upgrade).
- To find out what Polder put on your disk, and how to remove it, read
  [What lives where](what-lives-where.md).
- If something went wrong, read [Troubleshooting](troubleshooting.md).
- To see how the services fit together, read the [architecture overview](architecture/overview.md)
  and [Running the platform](operations/run-all.md).
