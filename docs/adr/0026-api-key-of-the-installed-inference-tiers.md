# 0026. An API key for the installed inference tiers

- **Status:** Proposed
- **Date:** 2026-12-26

## Context

run-all gives its llama-servers a random API key per run. The inference tiers that `deploy/`
installs as systemd units or scheduled tasks run without run-all, start at boot, and had no key.
Their consumers are started separately: by run-all without its own inference service, by units an
administrator writes, or by hand, possibly under another account. So the key has to outlive a run,
and both sides have to find it. run-all sets the key variable for every service it starts, so its
key and the tiers' key cannot differ.

## Decision

- **One key per computer, in one file.** Linux and macOS: `/etc/polder/llama-api-key`, owned by
  root, readable by one group. Windows: `runtime\llama-api-key` in the checkout, readable by
  Administrators, SYSTEM, the task account and the account that runs Polder.
  `POLDER_LLAMA_API_KEY_FILE` names another file.
- **`tools/llama-key.py` creates it and starts the server.** `create` keeps an existing key and
  sets the permissions; `create --rotate` makes a new one. `run -- llama-server ...` checks the
  file, drops `LLAMA_ARG_*` variables, and passes the key in the environment, never on the command
  line. Without a usable key it starts nothing. `run --verify <model>` checks the model first, and
  the Windows task runs the tool directly so that stopping the task ends llama-server.
- **Clients** look in `POLDER_LLAMA_API_KEY`, then the installed key file, then run-all's run file,
  and only for a loopback URL.
- **run-all uses the installed key** as the key of its run when the file exists. Otherwise its key
  stays random per run.
- **Both tiers share the key.** They separate cache state, not accounts. An administrator who runs
  the consumers under different accounts can give the general tier a file of its own.

## Consequences

- An existing installation keeps working after an update, without a key, until the administrator
  runs the install steps again. After that, the tiers and then Polder must restart; until Polder
  does, the tiers answer 401.
- Rotation is a manual step with the same restarts.
- On a computer with installed tiers the key no longer changes with every run.
- An account that may read the file can use the models. The key is no boundary between programs of
  one account.
- Clients send the key to whatever listens on the port. Another local account that takes the port of
  a stopped tier can collect it, and it stays valid until someone rotates it.
- `/health` still answers without a key.

## Alternatives considered

- **`--api-key-file`.** Rejected: llama-server starts without a key when the file holds none, and
  `LLAMA_ARG_*` variables would still apply.
- **systemd credentials.** Rejected: consumers have to read the file too, and it needs systemd 247.
- **`%ProgramData%` on Windows.** Rejected: any account can create the folder first. The checkout
  already holds the code that runs.
- **A key per tier.** Rejected as the default: every client would need to map addresses to keys.
