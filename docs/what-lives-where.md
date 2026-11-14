# What lives where

This page lists what setup and the first run put on your machine, where each part lands, and how
to remove everything again. Sizes are in one table: see
[What it costs](first-answer.md#what-it-costs). The kind names below match that table.

Polder keeps every file it creates inside the repository folder, except two model stores and the
package caches of the tools it uses. Everything inside the repository is ignored by Git, so none of
it can end up in a commit.

## Inside the repository

| Path | Created by | Holds | Kind in the cost table |
|---|---|---|---|
| `.venv/` | `tools/setup.py` (`uv sync --all-packages`) | The Python environment | Python and Node packages |
| `node_modules/` | `tools/setup.py` (`pnpm install`) | The Node.js packages | Python and Node packages |
| `apps/web/dist/` | `tools/run-all.py`, on the first start and after the web app's sources change (`pnpm --filter @polder-ai/web build`) | The built web app, which the API gateway serves on <http://127.0.0.1:3000> | none (about 1 MB) |
| `models/` | `tools/setup.py` (`tools/download-models.py`) | `bge-m3-f16.gguf` and `Qwen3.5-4B-Q4_K_M.gguf` | GGUF models |
| `runtime/llama.cpp/` | `tools/setup.py` (`tools/setup-llama.py`) | The llama.cpp build for your OS, and `active.json`, which records the active install | llama.cpp |
| `agents/filesystem/config.yaml` | `tools/setup.py` | A copy of `config.example.yaml`; edit it to change what the agent indexes | none (a few kilobytes) |
| `agents/filesystem/data/` | `uv run polder-filesystem-pipeline` | `filesystem.db` (extracted text), one `fsdocs_<DOMAIN>.faiss` index file per topic with a metadata file beside it, and `media/` for images | grows with your corpus |
| `agents/filesystem/logs/` | the filesystem agent | `filesystem.log` and the `potential-domains` files | grows with use |
| `data/` | the API gateway, on first start | `threads.db` (chat threads, roles, audit log) | grows with use |

The agent paths come from `agents/filesystem/config.yaml`: relative paths resolve against the
folder of that file. The gateway path comes from `polder.example.yaml` (`threads.databasePath`) and resolves against
the repository root. The gateway writes `data/api.log` only after you set
`observability.logRotation.enabled` to `true` in your `polder.yaml`.

run-all writes no log file unless you pass `--log-dir <dir>` (see
[Running the platform](operations/run-all.md#logs)).

## Outside the repository

| Where | Holds | Kind in the cost table |
|---|---|---|
| The Hugging Face cache: `~/.cache/huggingface/hub`, or the folder `HF_HUB_CACHE` names, or `HF_HOME/hub` | `models--BAAI--bge-m3` (tokenizer files only) and `models--cross-encoder--mmarco-mMiniLMv2-L12-H384-v1` (the reranker) | Hugging Face snapshots |
| The Ollama model store | The `qwen3:4b` model that setup pulled | Ollama model |
| The uv and pnpm caches | Downloaded packages | Python and Node packages |

On Windows, `~` is your user folder (`$HOME` in PowerShell). Ollama decides where its store
lives; this repository does not set it. The default is `.ollama/models` in your user folder, and
the `OLLAMA_MODELS` variable overrides it. To see where uv and pnpm keep their caches, run
`uv cache dir` and `pnpm store path`.

## Remove everything

Stop Polder first (Ctrl+C in the run-all terminal).

**Inside the repository.** The simplest way is to delete the `polder` folder. To keep the
checkout and remove only what setup and the first run created, list what Git ignores, then delete
it:

```bash
git clean -ndX    # dry run: lists every ignored file and folder that would go
git clean -fdX    # deletes them
```

This also deletes ignored files you made yourself, such as `.env`, `polder.yaml`, or an edited
`agents/filesystem/config.yaml`. Read the dry-run list before you run the second command.

**Outside the repository.** Remove the models Polder downloaded:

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
Other programs may share the Hugging Face cache, so remove only these two folders. To clear the
package caches, run `uv cache clean`. The pnpm store keeps packages for other projects too, so
`pnpm store prune` removes only packages no project uses.

To find model files Polder no longer references after an upgrade, run
`uv run python tools/cleanup-models.py`. It reports them and deletes nothing unless you add
`--apply`.
