# Troubleshooting

Each heading below is a message you can see, quoted from the code or the web app. Find your
message, read the cause, and run the one command that fixes it. Setup messages start with
`[setup] ERROR:` and run-all messages with `[run-all]`. Run the commands from the repository root.
On Windows, use `py -3` in place of `python3` for setup and the other tools, but start run-all
with `uv run python tools/run-all.py`: on Windows run-all does not switch to the project's own
Python by itself.

For the steps these messages come from, see the [first-answer tutorial](first-answer.md). If your
message is not here, [report the problem](operations/reporting-a-problem.md) with a diagnostics
report: `uv run python tools/diagnostics.py`.

## Setup

### Ollama is installed but not running (nothing answers at http://127.0.0.1:11434)

Setup was started with `--with-ollama`, and Ollama is installed, but its background service is
not running. Setup checks this before it downloads anything. Start the Ollama app, or run this
command in a separate terminal and leave it open:

```bash
ollama serve
```

Then run setup again.

### Ollama is not installed and nothing answers at http://127.0.0.1:11434

Ollama is missing. Install it from <https://ollama.com>, start it, and run setup again. The
file-share agent uses Ollama to sort files into topics, and the tutorial needs it.

### uv not found (POLDER_UV_BIN, PATH, ~/.local/bin)

uv is not installed, or not on `PATH` in this terminal. Install it from the page the message
names (<https://docs.astral.sh/uv/getting-started/installation/>), open a new terminal, and check:

```bash
uv --version
```

The related message `uv X is too old; install 0.9 or newer` means the same fix with a newer
version.

### Node.js not found. Install Node.js 24 LTS (https://nodejs.org).

Node.js is missing or not on `PATH`. If you manage Node.js with fnm or nvm, activate a version in
this terminal first. Check:

```bash
node --version
```

The message `Node.js X is too old; install 24 LTS (or 22.22+)` means the same fix with a newer
version.

### neither pnpm nor corepack found. Run `corepack enable` (ships with Node 24).

Setup found neither `pnpm` nor Corepack. Corepack ships with Node.js 24 LTS, but some Node.js
packages leave it out. Install pnpm with npm instead, then run setup again:

```bash
npm install --global pnpm
```

If Corepack is present, `corepack enable` is the other fix.

### `huggingface_hub` cache-system uses symlinks by default (Windows)

Setup up to 0.1.0-alpha.3 printed this warning on Windows with Developer Mode off, while it
downloaded the reranker and tokenizer files through the Hugging Face library. It is harmless: the
library copies the files into the snapshot folder instead of linking them. Setup now downloads
these files itself; where it cannot create links, it moves each file into the snapshot folder,
without a warning and without a second copy. On an older release, set `HF_HUB_DISABLE_SYMLINKS_WARNING` to `1` in the terminal you run setup from
(PowerShell: `$env:HF_HUB_DISABLE_SYMLINKS_WARNING = "1"`) to hide it.

## Starting Polder

### pnpm not found on PATH.

run-all prints this when `pnpm` is not available in the terminal, for example because Corepack is
not enabled. Run:

```bash
corepack enable
```

Then start run-all again.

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
python3 tools/setup.py --profile cpu-16gb --with-ollama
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

The same message for `confluence-agent` or `jira-agent` is expected. Those agents need credentials
and stay off until you configure them. The web app may then show "Confluence skipped" and "Jira
skipped" while it answers.

### ollama skipped: 127.0.0.1:11434 is already listening

Nothing is wrong. Ollama already runs, from its app or as a service, so run-all leaves it alone.

### filesystem-agent: port 7777 is already in use. Is an earlier instance still running?

The message names a service and its port; this one shows the `filesystem-agent` and port 7777. A
process from an earlier run, or another program, holds the port. Find the process:

```bash
lsof -i :7777
```

On Windows, use `Get-NetTCPConnection -LocalPort 7777 | Select-Object OwningProcess` in
PowerShell. Stop that process, then start run-all again. Read
[Leftover processes](operations/run-all.md#leftover-processes) for more.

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

## Asking questions

### No relevant information was found in the connected sources. Try rephrasing your question.

The agents returned no passages for your question. Either the corpus does not contain the answer
(the second tutorial question is built that way), or nothing is indexed yet. If you have not run
the pipeline since you changed the folder, run it:

```bash
uv run polder-filesystem-pipeline
```

Remember to set `POLDER_PROFILE` in that terminal first.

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

### All sources were skipped or returned an error. Try again shortly.

Shown under the title "No answer available". Every agent failed or timed out. Look at the
output in the run-all terminal, which names the failing service, and see the messages above.
