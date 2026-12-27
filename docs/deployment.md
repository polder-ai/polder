# Deployment

This guide takes a Polder checkout from `git clone` to running services on one machine: the
bootstrap, the llama.cpp runtime, models and their licenses, system profiles, and the inference
tiers with their hardening checklist for Linux, Windows, and macOS.

To start and supervise the whole platform on one machine after setup, see
[Running the platform](operations/run-all.md). For a first run on a laptop, follow the
[first-answer tutorial](first-answer.md) instead; this page is the reference behind it.

Polder is local-first. Every service binds to loopback, the services never download anything at
runtime, and the only network access happens when you run the setup tools (or confirm the download in the
[setup wizard](operations/setup-wizard.md)), which fetch pinned, checksum-verified files from github.com and huggingface.co (and the Ollama registry, if you
choose the optional Ollama backend).

## Processes and ports

| Process | Default address | Notes |
|---|---|---|
| Filesystem, Confluence, Jira agents | `127.0.0.1:7777`, `:8888`, `:9999` | `server.port` in each agent's config |
| Fusion | `127.0.0.1:8001` | grounded answers with citations |
| Rerank | `127.0.0.1:8004` | cross-encoder, needs the `model` extra |
| Document tools | `127.0.0.1:8007` | |
| API gateway | `127.0.0.1:3000` | the only process that may bind elsewhere, and then only with TLS |
| Web app | served by the API gateway on `127.0.0.1:3000` | `127.0.0.1:4200` only with `run-all.py --dev` (Angular dev server) |
| Strict inference tier | `127.0.0.1:8005` | `llama-server`, offline consumers |
| General inference tier | `127.0.0.1:8006` | `llama-server`, consumers with network access |
| Shared embedding server | `127.0.0.1:8010` | `llama-server` with bge-m3 (`embeddings.service_url`) |
| Ollama (optional) | `127.0.0.1:11434` | filesystem classifier with `classifier.backend: ollama`, optional vision OCR |

The filesystem classifier calls the strict inference tier on `:8005` by default. Run Ollama only
for `classifier.backend: ollama` (the `apple-silicon-36gb` and `strix-halo-128gb` profiles set it)
or for vision OCR, and keep it on loopback too: set `OLLAMA_HOST=127.0.0.1:11434` for its
service. `tools/run-all.py` starts Ollama only when a configured component needs it, with
`OLLAMA_NO_CLOUD=1` so Ollama makes no connection to ollama.com on its own (see
[Ollama and the network](operations/run-all.md#ollama-and-the-network)). An Ollama you start
yourself keeps its own cloud setting.

## 1. Bootstrap

Prerequisites: [uv](https://docs.astral.sh/uv/) 0.9 or newer, Node.js 26 LTS (22.22.3+ on the 22
line, or 24.15+, also work), and pnpm. Node.js 26 ships no Corepack: install pnpm with
`npm install -g pnpm@<version>`, the version after `pnpm@` in `packageManager` in
`package.json`. Setup prints the exact command. On Node.js 22 and 24, `corepack enable` is the
alternative. uv installs Python 3.12+ for you.

```bash
python3 tools/setup.py --profile cpu-16gb
```

`tools/setup.py` uses only the standard library, so it runs before any environment exists. Its
phases, each skippable with `--skip-<phase>` or selectable with `--only`:

| Phase | What it does |
|---|---|
| `prereqs` | checks uv, Node.js, and pnpm or Corepack |
| `python` | `uv sync --all-packages`, plus each `--extra NAME` |
| `profile` | validates the profile and adds the extras it recommends (`profile.setup.extras`) |
| `node` | `pnpm install` (through `corepack pnpm` if pnpm is not on PATH) |
| `llama` | `tools/setup-llama.py`: download, verify, and unpack llama.cpp |
| `models` | `tools/download-models.py download --profile <id>` |
| `ollama` | `tools/setup-ollama.py`, only with `--with-ollama` and a running Ollama daemon; optional, and not needed for the default classifier |

Useful flags: `--dry-run` prints the commands without running them; `--locked` fails when
`uv.lock` or `pnpm-lock.yaml` is out of date; `--accept-license` and `--allow-unpinned` are passed
on to the download tools. Without a profile, the models phase is skipped.

Optional extras (`--extra`): `classifier` (Ollama client for the filesystem agent; only the `ollama` backend uses it), `ocr`
(Tesseract bindings; also install the Tesseract binary), `local-models` and `local-embeddings`
(torch and sentence-transformers for in-process models), and `model` (the rerank service's
cross-encoder). The `pdf-fallback-agpl` extra installs PyMuPDF, which is AGPL-3.0 licensed, so it
is never added for you. The file-share agent needs it only to harvest the images inside PDFs. OCR of
scanned PDFs works without it. The release bundle contains the `ocr` extra and Tesseract with Dutch
and English; an administrator can switch OCR off, because it makes indexing slower
([Settings](operations/settings.md#scanned-documents-ocr)).

The `model`, `local-models`, and `local-embeddings` extras pull in PyTorch and the packages that
go with it (transformers, sentence-transformers). On Linux, `torch` also brings the NVIDIA CUDA
wheels (`nvidia-*`, `cuda-*`) and `triton`, several gigabytes in total, and the NVIDIA wheels are
distributed under NVIDIA's own license terms rather than an open-source license. On macOS and
Windows the wheels are smaller and carry no NVIDIA packages. Install these extras only when you run
the models in-process; the default setup uses the shared inference and embedding servers instead.
`THIRD-PARTY-LICENSES.md` lists every package each extra adds, with its license.

## 2. The llama.cpp runtime

The repository holds no binaries. `tools/llama.yaml` pins one llama.cpp release: for each OS,
architecture, and backend, the archive name, its size, and its SHA256 as published by GitHub for
the release asset.

```bash
uv run python tools/setup-llama.py                    # detect OS/arch; backend from the profile
uv run python tools/setup-llama.py --backend vulkan   # explicit backend
uv run python tools/setup-llama.py --list             # show the pinned assets
```

The tool downloads only over HTTPS from github.com, verifies the checksum before it extracts
anything, rejects archive entries that would land outside the target directory, and installs into
`runtime/llama.cpp/<version>-<os>-<arch>-<backend>/` (gitignored). `runtime/llama.cpp/active.json`
records the active install; on Linux and macOS `runtime/llama.cpp/current` links to the directory
that holds `llama-server`.

- **Air-gapped machines:** copy the release archive over and pass `--archive <file>`. The same
  checksum check applies.
- **Unpinned assets:** an entry with `sha256: null` is refused. `--allow-unpinned` installs it
  anyway with a loud warning and prints the computed hash so you can pin it.
- **Upgrading:** update `version` and every asset entry from the release page, then re-run your
  evaluation set; a new build can change outputs and embedding vectors.

## 3. Models and licenses

`tools/models.yaml` lists every model the committed configs and profiles use:

| Model | Kind | Used by | License |
|---|---|---|---|
| `bge-m3-f16` (GGUF) | `gguf` | shared embedding server | MIT |
| `bge-m3` | `hf` | in-process embeddings | MIT |
| `qwen3.5-4b-q4_k_m` (GGUF) | `gguf` | inference tiers (answer synthesis) | Apache-2.0 |
| `mmarco-mminilmv2-l12-h384` | `hf` | rerank service | Apache-2.0 (see the training-data note) |
| `qwen3:14b`, `qwen3:4b` | `ollama` | filesystem classifier, only with the `ollama` backend | Apache-2.0 |

```bash
uv run python tools/download-models.py list                         # inventory and licenses
uv run python tools/download-models.py download --profile cpu-16gb  # fetch what the profile needs
uv run python tools/download-models.py verify                       # check the pinned files
uv run python tools/setup-ollama.py --profile cpu-16gb              # optional: pull the Ollama models
```

- `gguf` files are fetched at a pinned repository revision and checked against their SHA256 pin;
  a mismatch deletes the download. The inference units run `verify` before every start.
  `tools/run-all.py` (macOS, the bundle, and `polder start`) checks the pin too, and refuses to
  start a llama-server whose model does not match, whose entry has no pin, or when
  `tools/models.yaml` cannot be read. A model that no entry covers (your own file) starts with a
  warning. To keep large models fast, run-all hashes a file once and then keeps a stamp beside it
  (`.<file>.verified.json`: pin, size, modification and change time, inode, device); it hashes
  again when the stamp is missing or differs. The stamp is a speed-up, not a signature: whoever
  can write the models folder can write the stamp. The check runs at every start by run-all,
  also when the restart policy brings a crashed server back: a model that changed meanwhile is
  refused, and the service stays down until the model is replaced and Polder is started again or
  its configuration is reloaded (a model that cannot be read at that moment goes through the usual
  backoff).
- `hf` snapshots go into the Hugging Face cache at a pinned revision, file by file, each checked
  against the SHA256 its `files:` list pins. Downloads contact only an allow-list of Hugging
  Face hosts and resume after an interruption; a machine without internet imports an offline
  model pack instead ([Model downloads and packs](operations/model-downloads.md)).
- `ollama` tags are pulled by `tools/setup-ollama.py`, which reads the agents' effective
  configuration (base config plus profile overlay) to find the models in use. The default
  classifier uses the GGUF model of the inference tier instead, so a default setup pulls no
  Ollama model.
- **License gating:** both tools print each model's license. A model with a `license_warning`
  (non-commercial or otherwise restricted terms) is refused unless you pass
  `--accept-license <license-id or model name>` after reading the terms. If you change a model in
  a config, check its model card and add it to `tools/models.yaml` with its license.

`tools/cleanup-models.py` reports model files and llama.cpp installs that are no longer referenced,
and deletes them only with `--apply`.

## 4. System profiles

A system profile is a small overlay that tunes the agents for a hardware class: classifier model
and concurrency, embedding device and batch size, whether the shared embedding server is used. See
`profiles/README.md` for the rules and the available profiles. Set the profile machine-wide so
every process uses it:

```bash
export POLDER_PROFILE=cpu-16gb      # Linux/macOS shells; see profiles/README.md for services
```

## 5. Inference tiers

Answer synthesis runs on an OpenAI-compatible `llama-server`. Polder runs two instances, both on
loopback, with the same model and the same hardening:

| Tier | Address | Consumers |
|---|---|---|
| **strict** | `127.0.0.1:8005` | consumers that work on local data only and never reach the network: the agents' `/v1/ask` (`research.qa_inference_url`) and fusion (`fusion.inferenceUrl`). This is the default for every consumer. |
| **general** | `127.0.0.1:8006` | consumers that also talk to the network, for example an agent with a remote API sync enabled |

**Why two tiers.** An inference server keeps prompt (KV) cache state between requests. A consumer
that has network access is the one most exposed to compromise, and a compromised consumer that
shares a server with the offline consumers could probe that cache through response timing and
learn about their prompts, which carry your sensitive documents. Two separate processes mean no
cache state can be shared, whatever the server's cache settings become in a future release. If no
consumer of yours has network access, the strict tier is all you need.

The tiers serve only on loopback. Do not change `--host`; expose answers through the API gateway,
which carries authentication, rate limits, and TLS.

**The API key.** Like the servers `run-all` starts, the installed tiers answer only a request that
carries their API key; `/health` alone needs none. The key is in one file, for both tiers:
`/etc/polder/llama-api-key` on Linux and macOS, `runtime\llama-api-key` in the checkout on
Windows. `tools/llama-key.py` creates it and starts llama-server with it, and starts nothing when
the file is missing, holds no key, or is open to other accounts. The agents and fusion read the
same file, and run-all uses its key for the servers it starts itself. The key keeps out web pages in
a browser and other accounts on the computer. It is no boundary between programs of an account
that may read the file. Clients send the key to whatever answers on the port, so an account that
takes the port of a stopped tier can collect it: when you suspect that, make a
[new key](#6-linux-systemd). See [ADR 0026](adr/0026-api-key-of-the-installed-inference-tiers.md).

The shared embedding server (`:8010`) needs the same treatment: loopback only, a verified model,
no egress, and the same API key, by starting it through `tools/llama-key.py run --`.

### Checklist

Tick these off on every machine that runs the tiers.

**Topology**

- [ ] The strict tier listens on `127.0.0.1:8005` only and the general tier on `127.0.0.1:8006`
      only. Check with `ss -ltnp` (Linux), `lsof -nP -iTCP -sTCP:LISTEN` (macOS), or
      `Get-NetTCPConnection -State Listen` (Windows).
- [ ] Offline consumers point at `:8005`; consumers with network access point at `:8006`.

**API key**

- [ ] The key file exists, and only the accounts that need it can read it: `ls -l
      /etc/polder/llama-api-key` shows `-rw-r-----`, owner `root` and the group you chose;
      `icacls runtime\llama-api-key` shows Administrators, SYSTEM, the account of the tasks, and
      the account that runs Polder.
- [ ] A request without the key is refused:
      `curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8005/v1/models` prints 401, and the
      same command for `/health` prints 200. In PowerShell, write `curl.exe` and `-o NUL`.

**Model integrity**

- [ ] Every `gguf` entry in `tools/models.yaml` has a `sha256` pin.
- [ ] `download-models.py verify --only <name>` runs before each start (`ExecStartPre=` on Linux,
      the task's command on Windows), and the model path in the server command is that entry's
      `target_path`.
- [ ] A failed verification stops the start: run `verify --only <name>` against a corrupted copy
      (point `--config` at a test `models.yaml`) and confirm it exits non-zero.

**Isolation**

- [ ] The servers run as an unprivileged account (`polder`), never as root or an administrator.
- [ ] Linux: the unit's hardening set is in place (`systemd-analyze security polder-inference@strict`).
- [ ] Egress is denied: on Linux `IPAddressDeny=any` with only loopback allowed; on Windows the
      outbound block rule for `llama-server.exe`; on macOS a `pf` rule for the service account.
      Test it: `sudo systemd-run --pty --uid=polder -p IPAddressDeny=any -p IPAddressAllow=127.0.0.0/8 curl -sS https://example.com`
      must fail.

**Resource caps**

- [ ] `--ctx-size` and `--n-predict` are set (8192 and 2048 by default), so no request can
      expand the context or generate without bound.
- [ ] Consumers bound their prompts: `top_k` and `chunk_char_limit` in the agents,
      `tokenBudgetPerSource`, `contextBudgetTokens` and `maxTokens` in fusion, and `projects.topK` and
      `projects.maxSources` in the gateway.

**Prompt text**

- [ ] `llama-server` runs with `--no-chat-input-special`, so chat-template markup in a message stays
      plain text.

**Logging hygiene**

- [ ] `llama-server` runs with `--log-disable`, so prompts and answers never reach the journal or
      an event log. After a representative chat,
      `journalctl -u 'polder-inference@*' --since -1h | grep -ciE 'prompt|content|message'`
      should print 0.

**Health endpoint**

- [ ] `GET /health` answers `{"status":"ok"}` with HTTP 200 once the model is loaded (503 while it
      loads). Don't wrap it with model paths, GPU details, or build flags: anything on loopback can
      read it.

**Failure handling**

- [ ] The server restarts after a crash and stops retrying in a crash loop (`Restart=on-failure`
      with `StartLimitBurst=5` in 60 s on Linux; 5 restarts on Windows).
- [ ] Consumers time out and report an error instead of hanging: `qa_inference_timeout_s` in the
      agents, `inferenceTimeoutS` in fusion, and `api.services.fusion.timeoutMs` in the gateway.

**Upgrades**

- [ ] llama.cpp and model pins come from the upstream release page or repository listing, and
      every upgrade re-runs the evaluation set before it reaches users.

## 6. Linux (systemd)

`deploy/systemd/polder-inference@.service` is a template unit: the instance is the tier, and
`/etc/polder/inference-<tier>.env` holds the port, the model, and the caps. It runs as `polder`,
verifies the model in `ExecStartPre=`, and applies the hardening set (no new privileges, read-only
system, no home directories, private `/tmp` and devices, restricted address families and system
calls, no capabilities) plus `IPAddressDeny=any` with only loopback allowed. It starts llama-server
through `tools/llama-key.py`, which gives it the [API key](#5-inference-tiers).

```bash
sudo useradd --system --no-create-home --shell /usr/sbin/nologin polder
cd /opt/polder
sudo UV_PYTHON_INSTALL_DIR=/opt/polder/runtime/python uv sync --all-packages
sudo uv run --no-sync python tools/setup-llama.py
sudo uv run --no-sync python tools/download-models.py download --only qwen3.5-4b-q4_k_m
sudo install -m 0644 deploy/systemd/polder-inference@.service /etc/systemd/system/
sudo install -d -m 0755 /etc/polder
sudo install -m 0644 deploy/systemd/inference-strict.env deploy/systemd/inference-general.env /etc/polder/
sudo uv run --no-sync python tools/llama-key.py create --group polder
sudo systemctl daemon-reload
sudo systemctl enable --now polder-inference@strict polder-inference@general
```

- `UV_PYTHON_INSTALL_DIR` keeps the interpreter out of `/root`, which `ProtectHome=true` hides.
- For a Vulkan build, add a drop-in with `PrivateDevices=false`,
  `DeviceAllow=/dev/dri/renderD128 rw`, and `--n-gpu-layers` on the command line. A drop-in that
  replaces `ExecStart=` must keep its first line, `… tools/llama-key.py run --`: llama-server on
  its own starts without a key.
- Run the agents and platform services with `POLDER_PROFILE` set in their units, or under the
  `tools/run-all.py` supervisor described in [Running the platform](operations/run-all.md). With
  the tiers installed, start it with `--skip inference`: the strict tier has the port already.
- **Accounts.** The agents, fusion, and run-all must be able to read the key: run them as `polder`,
  or add their account to the group with `sudo usermod -aG polder <account>` and sign in again.
  That account can then read everything the group `polder` may read.
- **Update of an existing installation.** After the new code is in place, the installed unit keeps
  running as it was, without a key, until you repeat the install steps for the key and the unit:

  ```bash
  cd /opt/polder
  sudo uv run --no-sync python tools/setup-llama.py      # the unit needs the pinned version
  sudo uv run --no-sync python tools/llama-key.py create --group polder
  sudo install -m 0644 deploy/systemd/polder-inference@.service /etc/systemd/system/
  sudo systemctl daemon-reload
  sudo systemctl restart polder-inference@strict polder-inference@general
  ```

  Then restart Polder. Until you do, its services send the old key and the tiers answer 401. Check
  that a request without the key gets 401 ([checklist](#checklist)); `/health` looks the same with
  and without a key.
- **A new key.** `create` keeps the key that is there and sets the permissions again. To replace the
  key, add `--rotate`, then restart the tiers and Polder.
- **A key per tier.** Only useful when the consumers of the general tier run under an account of
  their own, outside run-all (which gives all its services one key). Create a second key file with
  `sudo POLDER_LLAMA_API_KEY_FILE=/etc/polder/llama-api-key-general uv run --no-sync python
  tools/llama-key.py create --group <group>`, for a group that holds that account and `polder`. Set
  the same variable in `/etc/polder/inference-general.env` and in the units of those consumers. They
  send that key to every local llama-server they use, so an embedding server they call must be
  started with the same key file.

`deploy/systemd/README.md` has the details.

## 7. Windows

`deploy/windows/install-as-task.ps1` registers one scheduled task per tier. Each task runs the
model verification and then `llama-server` on loopback. By default the tasks start at boot with
the S4U logon type (no stored password, no network credentials), and the script adds a Windows
Firewall rule that blocks outbound traffic for `llama-server.exe`; loopback traffic is not
filtered, so local consumers still connect. Like the systemd unit, the tasks pass `--no-slots`,
`--no-ui`, `--no-cors-credentials`, and `--no-chat-input-special`, as `tools/run-all.py` does, and
start llama-server through `tools/llama-key.py` with the [API key](#5-inference-tiers), which the
script creates.

```powershell
$env:UV_PYTHON_INSTALL_DIR = "$PWD\runtime\python"
$env:UV_LINK_MODE = "copy"
uv sync --all-packages --managed-python
uv run python tools/setup-llama.py
uv run python tools/download-models.py download --only qwen3.5-4b-q4_k_m
# elevated PowerShell:
powershell -ExecutionPolicy Bypass -File deploy\windows\install-as-task.ps1 -User polder
Start-ScheduledTask -TaskName Polder-Inference-Strict
```

- Prefer a dedicated local account without administrator rights for `-User`. Windows starts a task
  of a domain account at boot only while it can reach a domain controller.
- When `-User` names an account other than the one that runs the script, the script asks for its
  password each time you run it; Windows does not store it, so keep it. An everyday account counts
  as another one when you elevate as a different administrator. The script also gives the account
  the right **Log on as a batch job**, without which the tasks do not run; a domain group policy
  that sets this right can override that, and **Deny log on as a batch job** wins over it. When you
  remove the tasks, take the right away in `secpol.msc` (Windows Home does not have it) under
  **Local Policies** > **User Rights Assignment**. With `-AtLogOn` the script needs no password and
  grants no right.
- By default uv puts Python in your profile and links the packages to its cache there, which
  another account cannot read. The first three lines above avoid both. With an existing `.venv`,
  stop Polder and the tasks, delete `.venv`, then run them. Keep the checkout outside your user
  profile. The script stops before it changes anything when `-User` cannot read Python, the
  packages or the model, and gives that account read access to the llama.cpp build. Set both
  variables before every later `uv sync` too, or the packages it installs are linked again.
- `-ConsumerUser <account>` names the account that runs Polder, so it may read the key. The default
  is the account that runs the script: set it when you elevate as another administrator.
- **Update of an existing installation:** set the two variables above, run
  `uv run python tools/setup-llama.py`, then the script again with the same parameters. Then
  restart the tasks (`Stop-ScheduledTask`, then `Start-ScheduledTask`), and then Polder. Until
  Polder restarts, its services send the old key and the tiers answer 401. A task you do not
  install again keeps running as it was, without a key.
- **Once, for a task installed by 0.1.0 or earlier:** `Stop-ScheduledTask` leaves its llama-server
  running. After you run the script, stop the task, end the `llama-server.exe` that still listens
  on port 8005 or 8006, start the task, and then restart Polder.
  `Get-NetTCPConnection -State Listen -LocalPort 8005,8006` shows its process ID as `OwningProcess`.
- **Check the restart:** `curl.exe -s -o NUL -w '%{http_code}' http://127.0.0.1:8005/v1/models` must
  print 401. If it prints 200, a `llama-server.exe` from before still has the port: end it and start
  the task again. `/health` looks the same with and without a key.
- The script keeps the key that is there; `-RotateKey` makes a new one, with the same restarts.
- The key is in the checkout. After you move the checkout, clone it again, or remove `runtime\`,
  repeat the steps above; without the key the tasks do not start llama-server.
- With the tasks installed, start run-all with `--skip inference`: the strict tier has the port
  already.
- Re-run the script after a llama.cpp upgrade: the binary path, and with it the firewall rule,
  changes.
- Set the profile machine-wide with `setx POLDER_PROFILE <id> /M`.

## 8. macOS

macOS has no per-service network sandbox like systemd's, and its built-in application firewall
filters inbound traffic only. Rely on the loopback binding and run the servers under a dedicated
account:

- Run `llama-server` from a `launchd` daemon (`/Library/LaunchDaemons/`) with `UserName` set to
  the service account, `ProgramArguments` running `download-models.py verify --only <name>` before
  `.venv/bin/python tools/llama-key.py run -- runtime/llama.cpp/current/llama-server --host
  127.0.0.1 --port 8005 ...` (for example through `/bin/sh -c "... && exec ..."`), and `KeepAlive`
  with `SuccessfulExit` set to false so it restarts after a crash. Pass the same flags as the
  systemd unit, `--no-chat-input-special` included.
- Create the [API key](#5-inference-tiers) first, with `sudo uv run --no-sync python
  tools/llama-key.py create --group <group>`, for a group that holds the service account and the
  account that runs Polder. An update and a new key work as on [Linux](#6-linux-systemd).
- To deny egress, add a `pf` anchor that blocks outbound traffic for that account:
  `block drop out quick proto { tcp udp } from any to ! 127.0.0.0/8 user <account>`.
- For interactive use on a laptop, `launchctl setenv POLDER_PROFILE <id>` makes the profile
  visible to launchd and GUI processes.
- Apple Silicon builds use Metal; the `apple-silicon-36gb` profile runs embeddings in-process on
  MPS, so no embedding server is needed there.
