# Polder

**Reclaim your AI from the cloud.**

Polder is a local-first, self-hosted AI platform for organizations that want to use large language
models on their own data without handing that data to a cloud AI vendor.

!!! note "Release 0.1.1"
    This is 0.1.1, with fixes for the first final release. All v0.1 components work. There are downloads for
    Windows 11 (x86-64) and macOS on Apple silicon, and they are not signed: the
    [install guide](install.md) shows how to open them. Linux is best effort. The first-answer
    tutorial has been verified end to end on macOS (Apple Silicon) and on Windows 11 (x86-64). A
    later 0.x release can still change contracts. The
    [status note in the README](https://github.com/polder-ai/polder#readme) says what to know
    before you start. The [architecture overview](architecture/overview.md) separates what runs
    today from the target design, and the [roadmap](roadmap.md) lists what is left.

## What Polder does

- **Chat over your own knowledge.** Ask a question once. Polder searches every connected source
  (file shares, wiki exports, issue-tracker backups) and answers with citations you can click
  through, in English or Dutch.
- **Agents for each data source.** Every source is an independent agent with its own index and
  update schedule. Today there are three; a new one is a folder
  with a manifest.
- **Runs on what you have.** System profiles tune runtimes and models for CPU-only machines,
  Apple Silicon, and AMD unified memory. Only the CPU-only profile has been verified end to end,
  on macOS and on Windows 11. An NVIDIA profile is planned.
- **Offline by design.** No telemetry and no runtime downloads. Services listen on loopback unless
  you explicitly expose them over TLS.

## Where to go next

- [Install Polder](install.md): download one ZIP for Windows or macOS and start it
- [Polder without a terminal](no-terminal.md): install, start, stop, update, and report a problem
  by clicking
- [Tutorial: get your first cited answer](first-answer.md): run it from a Git checkout
- [Projects](projects.md): ask questions about your own documents
- [Known issues](known-issues.md): what we know does not work yet
- [Troubleshooting](troubleshooting.md): the messages you may see, and what fixes them
- [What lives where](what-lives-where.md): what setup puts on your disk, and how to remove it
- [Security and privacy](security.md): logs, personal data, text that gives the model orders, and
  ratings of answers
- [Architecture overview](architecture/overview.md): what runs today, the target design, and the
  security model
- [Architecture decision records](adr/index.md): why things are the way they are
- [Contributing guide](https://github.com/polder-ai/polder/blob/main/CONTRIBUTING.md): how to
  propose agents, system profiles, and fixes
