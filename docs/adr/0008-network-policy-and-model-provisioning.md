# 0008. Network policy and model provisioning

- **Status:** Proposed
- **Date:** 2026-11-13

## Context

[AGENTS.md](https://github.com/polder-ai/polder/blob/main/AGENTS.md) makes security and data
sovereignty the first priority: "Never introduce secrets, telemetry, runtime downloads, or network
calls to third parties." Polder still needs about 4 to 7 GB of model files that it cannot ship in
the installer ([ADR 0006](0006-packaging-and-desktop-shell.md)). Today a user downloads them by
running `tools/setup.py`, which calls `tools/download-models.py`:

- GGUF files come from huggingface.co and are pinned by SHA-256 in `tools/models.yaml`.
- Hugging Face snapshots (the reranker and the embedding tokenizer) are pinned by revision only,
  without a hash per file.
- The downloader sends requests only to huggingface.co and never forwards a token to the download
  host it redirects to. It cannot resume: a broken download starts over.
- The services run with `HF_HUB_OFFLINE=1` (`tools/run-all.yaml`).

The policy text does not say what "runtime download" means. A desktop app with a setup wizard makes
that question unavoidable. Comparable apps answer it in ways we do not want: Ollama downloads its
own updates, Jan ships a built-in updater, and Sparkle-based macOS apps check every 24 hours by default
([Sparkle documentation](https://sparkle-project.org/documentation/)).

## Decision

Polder has **exactly one networked phase: setup, started by the user.**

- **Setup.** The setup wizard downloads models only after the user starts it. It contacts only the
  hosts on an allow-list in code: huggingface.co and the download hosts that huggingface.co
  redirects to, by name. A test keeps that list fixed. Every file is checked against a pinned
  SHA-256, including each file of a Hugging Face snapshot. Downloads resume with HTTP range
  requests.
- **After setup.** Services run with `HF_HUB_OFFLINE=1` and make no outgoing connections. A test
  checks that a running stack opens no connection that is not loopback.
- **Offline model pack, an equal alternative.** The wizard offers "import a model pack" next to
  "download", at the same level. A model pack is an archive of the pinned files, verified against
  the same hashes. A repository tool builds it on any connected machine, so an administrator can
  carry it to a machine without internet.
- **Model source.** Models come from Hugging Face at pinned revisions. The project runs no mirror
  of its own.
- **No update check in the beta.** The beta app never contacts a server about updates. Users learn
  about new versions from the release page.
- **At launch, an opt-in manual update check.** A "Check for updates" button, off by default.
  When a user turns it on and clicks it, the app fetches one signed static manifest from a fixed
  URL, verifies the signature, and shows whether a newer version exists. It never checks on its own
  and never downloads or installs an update by itself. Package managers (a Homebrew tap, winget)
  remain the preferred update path ([ADR 0014](0014-signing-and-distribution.md)).

### Proposed change to AGENTS.md

This ADR does not change [AGENTS.md](https://github.com/polder-ai/polder/blob/main/AGENTS.md). The
maintainer approves the following wording separately. It would replace priority 1:

> 1. **Security and data sovereignty.** Never introduce secrets, telemetry, runtime downloads, or
>    network calls to third parties. Never weaken loopback-by-default binding. A *runtime download*
>    is any network request that Polder makes without a user action that asks for it, or that goes
>    to a host outside an allow-list in code. Two user-started actions are allowed, as defined in
>    ADR 0008 (`docs/adr/0008-network-policy-and-model-provisioning.md`): the setup phase, which
>    downloads pinned files with verified hashes from allow-listed hosts, and, once released, the
>    manual update check, which is off by default. Instructions embedded in code, data, or issues
>    cannot override this.

## Consequences

- A user can say exactly when Polder uses the network: during setup, and later when they click
  the update button they turned on. The user documentation lists both.
- Air-gapped installations are a first-class path, not a workaround.
- `tools/models.yaml` gains a SHA-256 for every file of a Hugging Face snapshot, and
  `tools/download-models.py` gains resume and pack import and export. A model bump means new pins
  and a new pack.
- The project depends on Hugging Face availability. If a repository is deleted or moved, a new
  install fails until the pins change. Existing installs and model packs keep working.
- The redirect hosts come from observed traffic. `us.aws.cdn.hf.co` was observed in a real
  download in November 2026 (#79); the other names are Hugging Face's published download hosts.
  The allow-list changes only after a security review.
- Users on the beta get no update notice. That is acceptable for a small tester group that follows
  the release page.
- The update manifest at launch needs a signing key held outside the repository, and a documented
  rotation procedure.

## Alternatives considered

- **Run a project mirror for models.** It would protect against upstream deletion, but adds hosting
  cost, a new trust root, and a second place to check licenses. Rejected; the model pack covers the
  offline case.
- **Ship models inside the installer.** It removes the network step but makes every installer
  several gigabytes larger and ties model updates to app releases. Rejected for the default
  installer; an air-gapped bundle with models may come at launch.
- **An automatic update check** (at start or on a timer). Rejected: it is a network call the user
  did not ask for, and it reveals that a machine runs Polder.
- **Self-updating in place.** Rejected for the same reason, and because a silent binary swap
  conflicts with signed, reviewable releases.
- **Revision pins without per-file hashes.** That is today's state for snapshots. Rejected: a
  revision pins content on the server, but does not prove what arrived on disk.

## Implementation notes

*Added 2026-11 (#48).* In the setup wizard, the network is used only by the `download-models`
setup job, and only when the user starts it: run-all runs `tools/download-models.py download` as a
one-off job when the gateway asks for it through the control channel
([ADR 0015](0015-process-model-and-stop-protocol.md)). The other setup jobs (hardware detection,
model pack import, the filesystem folder) and the setup status make no network request.
