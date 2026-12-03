# 0014. Signing and distribution

- **Status:** Proposed
- **Date:** 2026-11-13

> **Update (2026-12-03):** 0.1.0-beta.2 shipped the Node.js 26 move instead. The SignPath signing
> of the Windows builds and the Linux packaging decision described below move to a later beta,
> which has no version number yet. See the [roadmap](../roadmap.md).

## Context

Releases are git tags today, and a release workflow that publishes artifacts is planned
([CONTRIBUTING.md](https://github.com/polder-ai/polder/blob/main/CONTRIBUTING.md#releases-maintainers)).
The beta adds installers per operating system ([ADR 0006](0006-packaging-and-desktop-shell.md)),
and operating systems treat unsigned installers with suspicion:

- **macOS** blocks an app that is not notarized until the user allows it under Privacy & Security
  with "Open Anyway" ([Apple support](https://support.apple.com/en-us/102445)). Notarization needs
  an Apple Developer Program membership, $99 a year
  ([Apple Developer Program](https://developer.apple.com/programs/whats-included/)), and every
  nested binary in the bundle must be signed. A bundle with many native libraries makes that work
  harder, and it is not tested yet.
- **Windows** SmartScreen shows "Windows protected your PC" for unsigned or unknown files
  ([SmartScreen reputation](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/smartscreen-reputation)).
  An EV certificate no longer gives an instant pass. SignPath Foundation signs free of charge for
  qualifying open-source projects
  ([Microsoft code signing options](https://learn.microsoft.com/en-us/windows/apps/package-and-deploy/code-signing-options)),
  and it requires a public source repository.
- The main Homebrew cask repository accepts only apps that pass Gatekeeper
  ([Acceptable casks](https://docs.brew.sh/Acceptable-Casks)). winget takes a manifest through a
  pull request to its community repository
  ([winget packages](https://learn.microsoft.com/en-us/windows/package-manager/package/)).

Beta users are a small group who can follow written instructions for a warning dialog.

## Decision

- **macOS: no Developer ID signing or notarization until launch.** beta.1 and beta.2 ship
  unsigned. The installation guide shows beta users how to open an unsigned build. On macOS that
  means removing the quarantine mark from the install folder after the checksum check; see
  Consequences. Signing and notarization, including a test that notarizes the full bundle,
  happen before launch.
- **Windows: unsigned in beta.1, signed through SignPath Foundation from beta.2.** SignPath
  requires a public source repository; we apply once the project meets its requirements. The
  installation guide for beta.1 explains the SmartScreen dialog.
- **Channels:** GitHub Releases for every build, with a SHA-256 checksum file next to the
  artifacts. Later, a project Homebrew tap and a winget manifest. The main Homebrew cask
  repository follows once the app passes Gatekeeper.
- **Linux:** best effort in beta.1. Packages (for example AppImage and deb) and their signing are
  decided with beta.2.

## Consequences

- No signing costs or accounts are needed for the beta, and the release pipeline can start
  without secrets.
- Beta users see security warnings and must override them. That is a real barrier for
  non-developers, and it trains users to click through warnings. We accept it for a small,
  instructed beta group only. Launch requires signed builds on macOS and Windows.
- Some managed Windows machines, or machines with Smart App Control turned on, may refuse an
  unsigned installer outright. Those machines cannot join beta.1.
- On macOS, "Open Anyway" approves one file only, so it is not enough for a bundle with many
  native binaries. On macOS 27.2.1 the Python runs after the user allows it, and then macOS blocks
  each native library with its own dialog (17 in one run) while the services stay down. Users
  must remove the quarantine mark from the install folder after they verify the checksum.
  `Polder.command` checks the mark before it runs the Python, explains it, and prints the
  command without starting the Python (#128); the install guide says so (#49). That check holds
  for unsigned builds only: a notarized bundle runs with the mark, so the check must go, or
  depend on the build, when signed builds ship. The mark protects the
  whole folder, so the guide warns against running the command on a folder that holds other
  files.
- Notarization problems with a large bundle surface late, just before launch. The packaging work
  keeps every nested binary signable so the launch work stays small.
- Package managers become the preferred update path, which fits the network policy in
  [ADR 0008](0008-network-policy-and-model-provisioning.md).

## Alternatives considered

- **Apple signing and notarization from beta.1.** Smoothest experience for beta users, but costs an
  annual membership and an early notarization effort for a bundle that still changes every week.
  Rejected for the beta.
- **A paid Windows certificate (OV or EV) or Microsoft's signing service.** Costs money every year,
  an OV certificate needs a hardware key, and the service is open only to some organizations and
  regions. Rejected while a free option for open source exists.
- **Signed Windows builds from beta.1.** Rejected for beta.1: SignPath Foundation's requirements,
  including a public repository, come first, and a paid certificate is rejected above.
- **Microsoft Store distribution.** Avoids SmartScreen warnings, but adds store review and a
  separate packaging format. Not considered for the beta.
