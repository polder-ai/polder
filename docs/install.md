# Install Polder (beta)

This page is for people who want to run Polder without developer tools. You download one ZIP file
for your operating system, extract it, and double-click one file. You do not install Python,
Node.js, Git, or a compiler, and you do not need a terminal for the first start.

If you want to work on Polder itself, follow the [first-answer tutorial](first-answer.md)
instead. It uses a Git checkout.

!!! warning "Unsigned beta builds"
    The beta.1 downloads are **not signed**. Windows and macOS show a warning the first time you
    open them, and this page shows how to continue. Continue only with a file you downloaded from
    the project's release page and whose checksum you checked. The reasons and the plan to sign
    later are in [ADR 0014](adr/0014-signing-and-distribution.md).

!!! note "What has been verified"
    The Windows and macOS warning dialogs below follow the vendors' documentation. The author
    has not yet checked each step against a published release, and the wording of a dialog can
    differ between operating-system versions. The downloads are built for Windows (x86-64) and
    macOS (Apple silicon). Linux is not covered by this page.

## What you need

- Windows 11 on an x86-64 computer, or macOS on an Apple silicon Mac.
- Free disk space for the download, the extracted folder, and the models. The models are not in
  the ZIP: you download them in the setup wizard, or import a model pack.
- A web browser. Polder opens its pages in your default browser.

## Download and verify

1. Open the [Polder releases page](https://github.com/polder-ai/polder/releases) and pick the
   newest release.
2. Under **Assets**, download the ZIP for your system and the `.sha256` file next to it. The
   names look like this, where `<release>` is the release tag without the `v`, for example
   `0.1.0-beta.1`:

    | System | ZIP | Checksum file |
    |---|---|---|
    | Windows | `polder-<release>-windows-x86_64.zip` | `polder-<release>-windows-x86_64.zip.sha256` |
    | macOS | `polder-<release>-macos-arm64.zip` | `polder-<release>-macos-arm64.zip.sha256` |

3. Compare the checksum of your download with the one in the `.sha256` file. The file holds one
   line: a 64-character hexadecimal number, two spaces, and the ZIP's name.

    On Windows, open PowerShell in the folder that holds the download and run:

    ```powershell
    Get-FileHash .\polder-<release>-windows-x86_64.zip -Algorithm SHA256
    ```

    On macOS, open Terminal in that folder and run:

    ```bash
    shasum -a 256 polder-<release>-macos-arm64.zip
    ```

    The number the command prints must match the one in the `.sha256` file, letter for letter
    (PowerShell prints capital letters; the case does not matter). On macOS,
    `shasum -a 256 -c polder-<release>-macos-arm64.zip.sha256` does the comparison for you and
    prints `OK`. If the numbers differ, delete the download and fetch it again. Do not open it.

4. Optional: when the repository is public, you can also check that GitHub built the file from
   this repository. This needs the [GitHub CLI](https://cli.github.com/) (`gh`):

    ```bash
    gh attestation verify polder-<release>-windows-x86_64.zip --repo polder-ai/polder --signer-workflow polder-ai/polder/.github/workflows/release.yml --source-ref refs/tags/v<release> --deny-self-hosted-runners
    ```

    Only assets of a **published** release count: a draft is not a release, and its files carry
    no attestation you should trust. This check has not been run against a published release
    yet. The checksum is the check that works today.

## Extract to a short path

The ZIP has no top-level folder: its files go straight into whatever folder you extract to. So
you choose the folder.

Pick a **short path**. Do not extract into a deep folder such as `Documents` inside OneDrive.
Polder's folder holds many nested files, and Windows can refuse paths longer than about 260
characters.

=== "Windows"

    1. Right-click the ZIP and choose **Extract All...**.
    2. Explorer proposes a new folder named after the ZIP, next to the ZIP. That default path can
       be too long, especially in `Downloads` or `Documents` under OneDrive. Replace it with a
       short path, such as a folder named `Polder` directly on your system drive, followed by
       `\polder-<release>`. Explorer creates the folder.
    3. Click **Extract**.

    If you get a security warning later, you can avoid part of it now: before you extract,
    right-click the ZIP, choose **Properties**, tick **Unblock** at the bottom if it is there, and
    click **OK**. Do this only after you checked the checksum.

=== "macOS"

    1. Move the ZIP to a short folder in your home folder, for example `~/Polder`.
    2. Double-click the ZIP. Finder extracts it into a new folder named after the ZIP, such as
       `~/Polder/polder-<release>-macos-arm64`.

The extracted folder is your **install folder**. It holds `Polder.cmd` (Windows) or
`Polder.command` (macOS), a `runtime` folder with the Python, Node.js, and llama.cpp that come
with Polder, and the application files.

## Start Polder for the first time

=== "Windows"

    Double-click `Polder.cmd` in the install folder.

=== "macOS"

    Double-click `Polder.command` in the install folder. Terminal opens and runs it.

A window prints what Polder does. After a short wait your browser opens the **setup wizard**. The
wizard guides you through the rest of the setup, including the models; see
[Setup wizard](operations/setup-wizard.md) for each step.

Polder keeps running in the background after you close the window or the browser tab. It listens
on `127.0.0.1` only, so other computers cannot reach it. Stop it as described in
[Stop, status, and doctor](#stop-status-and-doctor).

If a security dialog appears before the wizard opens, see the next two sections.

## Windows: SmartScreen and Smart App Control

Windows can warn you about a file that is not signed.

**SmartScreen** shows "Windows protected your PC":

1. Click **More info**.
2. Click **Run anyway**.

Windows can also show an **Open File - Security Warning** dialog ("Do you want to run this
file?") for `Polder.cmd`. Click **Run** in that dialog.

You may see a dialog again for another file in the folder the first time Polder starts it.
Handle each one the same way.

**Smart App Control** is stricter. When it is on, Windows can block unsigned programs without
offering a **Run anyway** button. Polder's beta builds are unsigned, so Smart App Control can
block them. To check, open **Windows Security**, then **App & browser control**, then **Smart
App Control settings**. If it is on and blocks Polder, the choices are:

- Turn Smart App Control off. Read Microsoft's current documentation first: on some Windows
  versions you cannot turn it on again afterwards without reinstalling Windows.
- Do not run the beta on this computer. [ADR 0014](adr/0014-signing-and-distribution.md) says
  that machines with Smart App Control on, and some managed machines, may not be able to run
  beta.1. Signed Windows builds are planned for a later beta.

On a computer that your organization manages, ask your administrator before you change either
setting.

## macOS: Gatekeeper and quarantine

macOS checks files that you download. A file that Apple has not checked is opened only after you
allow it.

1. Double-click `Polder.command`. macOS says it cannot verify the file, or that it could not be
   opened, and offers only **Done** (or **Move to Trash**). Choose **Done**.
2. Open **System Settings**, then **Privacy & Security**. Scroll down to the **Security**
   section. You see a message about `Polder.command` and a button **Open Anyway**. Click it.
3. Confirm with your password or Touch ID, then choose **Open**.

macOS can ask again for other files in the install folder, such as the Python or Node.js program
that Polder starts. Allow each one the same way.

If many files trigger the dialog, or Polder stops with a message that a program "is damaged" or
"cannot be opened", macOS has marked every extracted file as downloaded (a *quarantine*
attribute). You can remove that mark from the whole install folder in one step. Run this in
Terminal and replace the path with your install folder:

```bash
xattr -dr com.apple.quarantine ~/Polder/polder-<release>-macos-arm64
```

!!! warning "Use this command with care"
    It switches off macOS's download check for **every file** in that folder. Run it only on a
    folder that you extracted from a ZIP whose checksum you verified, and check the path before
    you press Return. Never run it on a folder such as your home folder or `/Applications`. This
    is a workaround for unsigned beta builds, not a fix; signing and notarization are planned
    for launch.

## Where your data lives

Everything Polder writes while it runs goes to one per-user data folder. It is separate from the
install folder:

| System | Data folder |
|---|---|
| Windows | `%LOCALAPPDATA%\Polder` (that is `AppData\Local\Polder` in your user folder) |
| macOS | `~/Library/Application Support/Polder` |

The data folder holds your configuration, the models, the indices, your chat threads, and the logs.
To use another folder, set the environment variable `POLDER_DATA_DIR` to an absolute path before
you start Polder. For the full list of what goes where, see
[What lives where](what-lives-where.md).

## Stop, status, and doctor

The launcher in the install folder takes a command. Open a terminal in the install folder first.
On Windows, open the install folder in Explorer, click the address bar, type `powershell`, and
press Enter. On macOS, open Terminal and run `cd` followed by a space and your install folder
(drag the folder into the Terminal window to paste its path), then press Return.

| Command | What it does |
|---|---|
| `stop` | Stops Polder cleanly. |
| `status` | Shows what runs and whether it answers. |
| `doctor` | Checks what Polder needs and says how to fix each problem. |
| `logs` | Shows the last lines Polder wrote. |

=== "Windows"

    ```powershell
    .\Polder.cmd stop
    .\Polder.cmd status
    .\Polder.cmd doctor
    .\Polder.cmd logs
    ```

=== "macOS"

    ```bash
    ./Polder.command stop
    ./Polder.command status
    ./Polder.command doctor
    ./Polder.command logs
    ```

Double-clicking the file again, or running it with `start`, starts Polder. If Polder already runs,
it opens the browser again and does not start a second copy.

## Update

1. Stop the running Polder: `Polder.cmd stop` (Windows) or `./Polder.command stop` (macOS) in the
   **old** install folder.
2. Optional but wise for a beta: copy your data folder somewhere safe.
3. Download, verify, and extract the new version into a **new** folder, as above.
4. Start Polder from the new folder.
5. When it works, delete the old install folder.

The new version uses the same data folder, so your configuration, models, and indices stay
([ADR 0007](adr/0007-per-user-data-directory.md)). Polder does not check for updates by itself.
Watch the releases page for new versions.

## Uninstall

1. Stop Polder (see above).
2. Delete the install folder.
3. Delete the data folder from the table above. This removes your models, indices, and chat
   threads for good. Skip this step if you want to keep them.

Polder has no installer, so nothing else needs removing. Models, indices, and logs are in the
data folder.

## Network use

Polder makes no network connection of its own except one, and only when you ask: the model
download step in the setup wizard. It downloads the models from Hugging Face, checks each file
against a pinned checksum, and stops. If your computer should never connect, import a model pack
in the wizard instead. After setup, Polder runs offline and sends nothing to anyone. It has no
update check and no telemetry. The rules are in
[ADR 0008](adr/0008-network-policy-and-model-provisioning.md) and
[Model downloads and packs](operations/model-downloads.md).

## Troubleshooting

**The window says "Polder is incomplete ... is missing. Install Polder again."** The extraction
did not finish, or security software removed a file. Delete the install folder, check the
checksum of the ZIP, and extract it again. If your security software quarantines files, allow
the install folder.

**The window says "Port ... is taken by ..."** Another program, or an earlier Polder, uses a
port that Polder needs. If it is an earlier Polder, run `Polder.cmd stop` (Windows) or
`./Polder.command stop` (macOS) and start again. Otherwise close the program the message names.

**Polder says it is still starting.** The first start can take a few minutes. Run `status` to see
what is up, or `logs` to see what Polder prints.

**Anything else.** Run `doctor`. It checks the install folder, the bundled runtimes, the data
folder, and the ports, and it says in plain words how to fix each problem. If that does not
help, [open an issue](https://github.com/polder-ai/polder/issues) and paste the output of
`doctor`. Check the output first and remove anything you do not want to share, such as folder
names that contain your user name.

The [known issues](known-issues.md) page lists problems that the project already knows about.
