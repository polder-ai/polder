# 0007. Per-user data directory

- **Status:** Proposed
- **Date:** 2026-11-13

## Context

Polder writes almost everything inside the repository checkout: models in `models/`, the
llama.cpp build in `runtime/`, agent databases and indexes under `agents/<id>/data/`, and the
gateway database in `data/threads.db` ([What lives where](../what-lives-where.md)). The SDK and the
gateway find that root through `POLDER_ROOT` or by searching upward from the working directory
(`packages/sdk/src/polder_sdk/profile.py`, `apps/api/src/config/platform-config.ts`). Hugging Face
snapshots land in the user's Hugging Face cache, outside the checkout.

An installed app cannot work this way. The install directory is read-only after installation and
signing ([ADR 0006](0006-packaging-and-desktop-shell.md)), an update replaces it, and data spread
across caches is hard to back up or remove. Model files are several gigabytes, so some users will
want them on a second disk.

## Decision

Polder keeps all writable state of an installation in **one per-user data directory**, placed by
the operating system's convention:

| OS | Default location |
|---|---|
| macOS | `~/Library/Application Support/Polder` |
| Windows | `%LOCALAPPDATA%\Polder` |
| Linux | `$XDG_DATA_HOME/polder`, or `~/.local/share/polder` when the variable is unset |

The directory name is the project name. It does not follow the product name a user sets through
branding ([ADR 0012](0012-branding-and-theme-contract.md)), so renaming the product never moves
data. Linux uses the lowercase form that is common under `XDG_DATA_HOME`.

Rules:

- **Override.** A new environment variable `POLDER_DATA_DIR` sets the data directory. When it is
  set, it wins over every default.
- **Checkout keeps today's behavior.** In a git checkout without `POLDER_DATA_DIR`, Polder keeps
  writing inside the checkout, exactly as today. Contributors notice no change.
- **The launcher always sets it.** The launcher and the desktop shell compute the default and pass
  `POLDER_DATA_DIR` to the supervisor and every service, so no service has to guess. One function
  in `polder_sdk` computes the default, and the gateway mirrors it.

  *Clarification (2026-11-14):* in a git checkout the `polder` command follows the shell and
  `.env` for `POLDER_DATA_DIR`, as setup and run-all do, and sets the default itself only in
  packaged installs (work package B10).
- **Layout.** The directory holds `state.json` (chosen profile, hardware fingerprint, ports, setup
  phase), `config/` (`polder.yaml` and `agents/<id>/config.yaml`), `models/`, `index/`, `db/`,
  `branding/`, `logs/`, and `diagnostics/`. The exact names are fixed in the implementation and
  documented in [What lives where](../what-lives-where.md).
- **Models are relocatable.** A setting in `polder.yaml` (proposed name `paths.modelsDir`) moves
  `models/` to another disk. The setup wizard offers this choice. Hugging Face files go under the
  models directory through `HF_HOME`, so no model data lands in a shared cache.
- **Relative paths** in configuration files resolve against the data directory, never against the
  working directory.
- The data directory is created with permissions for the current user only.

## Consequences

- One folder to back up, inspect, or delete. The uninstall documentation can name it exactly.
- Installing an update replaces the install directory and leaves data untouched.
- Every component that writes a file must take its path from the data directory. That touches the
  tools, the SDK, every agent, and the gateway, and it needs tests for paths with spaces and
  non-ASCII characters (for example a Windows user name with accents).
- Two settings now control location: `POLDER_ROOT` (where the code and example configuration are)
  and `POLDER_DATA_DIR` (where state goes). The docs must explain both.
- Existing checkouts need no migration. Moving an existing installation into the data directory is
  a manual step, documented when the feature ships.
- Ollama, when a user keeps it ([ADR 0009](0009-one-inference-runtime.md)), still manages its own
  model store outside the data directory.

## Alternatives considered

- **Split by XDG category** (config in `XDG_CONFIG_HOME`, cache in `XDG_CACHE_HOME`, state in
  `XDG_STATE_HOME`). It follows the Linux specification more closely, but spreads one
  installation over three or four places and has no equivalent on macOS and Windows. Rejected for
  one directory that a user can find and remove.
- **Keep writing next to the install.** Rejected: the install directory is read-only and replaced
  on update.
- **Name the directory after the product name.** Rejected: a rename in the settings would orphan
  the data.
- **A system-wide directory** (`/var/lib`, `%PROGRAMDATA%`). Needs administrator rights to install
  and mixes the data of several users. Rejected for the desktop app; a server deployment can still
  point `POLDER_DATA_DIR` there.
