# Architecture decision records

We record significant decisions as short ADRs, following
[Michael Nygard's format](https://cognitect.com/blog/2011/11/15/documenting-architecture-decisions).
A new ADR starts as a pull request and stays open for comments for at least five days (see
[GOVERNANCE.md](https://github.com/polder-ai/polder/blob/main/GOVERNANCE.md)).

| ADR | Title | Status |
|---|---|---|
| [0001](0001-record-architecture-decisions.md) | Record architecture decisions | Accepted |
| [0002](0002-apache-2-license-and-dco.md) | Apache-2.0 license with DCO sign-off | Accepted |
| [0003](0003-gitflow-branching-model.md) | Gitflow branching model | Superseded by 0005 |
| [0004](0004-monorepo-with-uv-and-pnpm.md) | Monorepo with uv and pnpm workspaces | Accepted |
| [0005](0005-trunk-based-development.md) | Trunk-based development | Accepted |
| [0006](0006-packaging-and-desktop-shell.md) | Packaging and desktop shell | Proposed |
| [0007](0007-per-user-data-directory.md) | Per-user data directory | Proposed |
| [0008](0008-network-policy-and-model-provisioning.md) | Network policy and model provisioning | Proposed |
| [0009](0009-one-inference-runtime.md) | One inference runtime on the default path | Proposed |
| [0010](0010-hardware-detection-and-profile-contract-v2.md) | Hardware detection and profile contract v2 | Proposed |
| [0011](0011-settings-store-and-local-administrator.md) | Settings store and local administrator | Proposed |
| [0012](0012-branding-and-theme-contract.md) | Branding and theme contract | Proposed |
| [0013](0013-assistant-persona.md) | Assistant persona | Proposed |
| [0014](0014-signing-and-distribution.md) | Signing and distribution | Proposed |
| [0015](0015-process-model-and-stop-protocol.md) | Process model and stop protocol | Proposed |
| [0016](0016-cleanup-after-a-supervisor-crash.md) | Cleaning up after a supervisor crash (macOS, Linux) | Proposed |
| [0017](0017-projects.md) | Projects: private document collections | Accepted, upload types amended by 0019, cleanup amended by 0032 |
| [0018](0018-web-ui-framework.md) | Web UI framework: stay on Angular | Accepted |
| [0019](0019-built-in-legacy-office-readers.md) | Built-in readers for legacy Word and Excel files | Accepted |
| [0020](0020-upload-targets-and-incognito-sessions.md) | Upload targets and incognito sessions | Proposed |
| [0021](0021-installed-libreoffice-opt-in.md) | An installed LibreOffice as an opt-in | Accepted, amended by 0022 |
| [0022](0022-libreoffice-runs-without-network.md) | LibreOffice runs without network | Accepted |
| [0023](0023-calculations-over-project-documents.md) | Calculations over a project's documents | Proposed |
| [0024](0024-files-in-a-saved-conversation.md) | Files in a saved conversation | Accepted |
| [0025](0025-agent-contract-v1-and-registry.md) | Agent contract v1 and registry | Proposed |
| [0026](0026-api-key-of-the-installed-inference-tiers.md) | An API key for the installed inference tiers | Proposed |
| [0027](0027-plan-once-execute-in-code.md) | The model plans once, the code executes | Proposed |
| [0028](0028-guards-on-retrieved-text.md) | Rule-based guards on retrieved text | Proposed |
| [0029](0029-bundled-tesseract.md) | The release bundle ships Tesseract, compiled from pinned source | Proposed |
| [0030](0030-chat-commands.md) | Commands in the chat box | Proposed |
| [0031](0031-answer-feedback.md) | Feedback on answers | Proposed |
| [0032](0032-backup-and-the-way-back.md) | Backup, and the way back after an update | Proposed |

To add one, copy the structure of an existing ADR, take the next number, and open a PR.
