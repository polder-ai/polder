# Install Polder

This page is for people who want to run Polder without developer tools. You download one ZIP file
for your operating system, extract it, and start one file. You do not install Python, Node.js,
Git, or a compiler. On Windows you need no terminal. On macOS you run one command in Terminal
once, before the first start (see [macOS: Gatekeeper and
quarantine](#macos-gatekeeper-and-quarantine)).

If you have never opened a terminal, follow [Polder without a terminal](no-terminal.md): it
shows each task by clicking, and says where one pasted line is still needed.

If you want to work on Polder itself, follow the [first-answer tutorial](first-answer.md)
instead. It uses a Git checkout.

> **Warning: unsigned builds**
>
> The downloads are **not signed**. Windows and macOS show a warning the first time you
> open them, and this page shows how to continue. Continue only with a file you downloaded from
> the project's release page and whose checksum you checked. The reasons and the plan to sign
> later are in [ADR 0014](adr/0014-signing-and-distribution.md).

<!-- keeps the two quotes apart -->

> **What has been verified**
>
> The Windows and macOS warning dialogs below follow the vendors' documentation. The author
> has not yet checked each step against a published release, and the wording of a dialog can
> differ between operating-system versions. Before the release, a bundle built from the
> repository reached a first cited answer on Windows 11 and on macOS 27. Neither test machine
> was freshly installed, and the Windows test did not use a downloaded file. The macOS
> quarantine step has been checked on the author's Mac only. A real Gatekeeper stop that ends in
> the message `Polder.command` prints has not been verified yet. The downloads are built for
> Windows (x86-64) and macOS (Apple silicon). Linux is not covered by this page.

## What you need

- Windows 11 on an x86-64 computer, or macOS on an Apple silicon Mac.
- Free disk space for the download, the extracted folder, and the models. The models are not in
  the ZIP: you download them in the setup wizard, or import a model pack.
- A web browser. Polder opens its pages in your default browser.

## Download and verify

1. Open the [Polder releases page](https://github.com/polder-ai/polder/releases) and pick the
   newest release. A maintainer builds each release from a version tag with the release workflow
   and publishes it there. A beta or release candidate is marked **Pre-release**. Download only from a published
   release on this page.
2. Under **Assets**, download the ZIP for your system and the `.sha256` file next to it. The
   names look like this, where `<release>` is the release tag without the `v`, for example
   `0.1.1`:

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

4. Optional: you can also check that GitHub built the file from this repository. This needs the
   [GitHub CLI](https://cli.github.com/) (`gh`):

    ```bash
    gh attestation verify polder-<release>-windows-x86_64.zip --repo polder-ai/polder --signer-workflow polder-ai/polder/.github/workflows/release.yml --source-ref refs/tags/v<release> --deny-self-hosted-runners
    ```

    Only assets of a **published** release count: a draft is not a release, and its files carry
    no attestation you should trust. This check passes for both downloads of 0.1.0-beta.3.

    From 0.1.0-beta.4 on, the release also carries `polder-<release>.intoto.jsonl`: the signed
    build provenance (a Sigstore bundle) for both ZIPs. You can check a download against it
    without GitHub's attestation API with `gh attestation verify <zip> --bundle
    polder-<release>.intoto.jsonl --repo polder-ai/polder`, plus the same flags as above. `gh`
    still fetches Sigstore's trusted root unless you pass `--custom-trusted-root`.

## Extract to a short path

The ZIP has no top-level folder: its files go straight into whatever folder you extract to. So
you choose the folder.

Pick a **short path**. Do not extract into a deep folder such as `Documents` inside OneDrive.
Polder's folder holds many nested files, and Windows can refuse paths longer than about 260
characters.

**On Windows**

Extract to `%LOCALAPPDATA%\Programs\Polder\polder-<release>`, a folder of your own: only you
(and the administrators) may change what is in it.

1. In File Explorer, click the address bar, type `%LOCALAPPDATA%\Programs`, and press Enter.
   If Windows cannot find it, type `%LOCALAPPDATA%` instead, press Enter, and create a folder
   named `Programs` there. Open it.
2. Create a folder named `Polder` and open it. In it, create a folder named
   `polder-<release>` and open that.
3. Click the address bar and copy the path that it shows (Ctrl+C). It ends in
   `AppData\Local\Programs\Polder\polder-<release>`.
4. Right-click the ZIP and choose **Extract All...**. Explorer proposes a new folder named
   after the ZIP, next to the ZIP. That default path can be too long, especially in
   `Downloads` or `Documents` under OneDrive. Replace it with the path you copied (Ctrl+V).
5. Click **Extract**.

A folder directly on your system drive, such as `Polder\polder-<release>` there, gives a
shorter path, but on most computers every account on the computer may change what is in it.
Polder trusts the agent files in its install folder like program code, so another account
could change what Polder runs. Use such a folder only when nobody else has an account on the
computer; `polder doctor` warns when other accounts can change the install folder or the
folders above it.

If you get a security warning later, you can avoid part of it now: before you extract,
right-click the ZIP, choose **Properties**, tick **Unblock** at the bottom if it is there, and
click **OK**. Do this only after you checked the checksum.

**Faster: with tar.** The ZIP holds tens of thousands of files, and Explorer can take a long
time to extract them. On one Windows 11 machine with real-time endpoint protection, about
38,500 files took 11 minutes 44 seconds with Explorer and 53 seconds with `tar`, which comes
with Windows. Check the checksum first. Then, in PowerShell in the folder that holds the
download, run these commands. They use the same folder of your own. Replace `<release>` with
the release in the name of your ZIP first:

```powershell
mkdir "$env:LOCALAPPDATA\Programs\Polder\polder-<release>"
tar -xf .\polder-<release>-windows-x86_64.zip -C "$env:LOCALAPPDATA\Programs\Polder\polder-<release>"
```

`tar` does not pass the ZIP's "downloaded from the internet" mark (Mark-of-the-Web) on to the
extracted files, so you do not need the **Unblock** step on this route.

**On macOS**

1. Move the ZIP to a short folder in your home folder, for example `~/Polder`.
2. Double-click the ZIP. Archive Utility extracts it into a new folder named after the ZIP,
   such as `~/Polder/polder-<release>-macos-arm64`.

Do not move the files out of that folder. Do not extract into `Downloads`, `Desktop`,
`Documents`, your home folder, the root of an external drive, or a folder that a cloud
service syncs: the next section removes a security mark from the whole install folder, and
that must not touch your other files. The install folder must be new and empty, created by
extracting the ZIP. Do not put your own files into it.

The extracted folder is your **install folder**. It holds `Polder.cmd` (Windows) or
`Polder.command` and `Polder.app` (macOS), a `runtime` folder with the Python, Node.js, and
llama.cpp that come with Polder, and the application files.

On macOS, go on with the next section. On Windows, skip it and go to
[Start Polder for the first time](#start-polder-for-the-first-time).

## macOS: Gatekeeper and quarantine

This section is for macOS. It is required there. On Windows, skip it.

When you extract the ZIP, macOS marks every extracted file as downloaded (a *quarantine*
attribute, `com.apple.quarantine`). Polder's builds are unsigned, and the install folder
holds many native programs and libraries that are unsigned or only ad-hoc signed. With the mark
still on them, macOS refuses to run them.

The first time you open `Polder.command` or `Polder.app` while the mark is still on it, macOS 27
does not run it at all. You see only a dialog from macOS, with **Done** and **Move to Trash**, and
nothing from Polder. Choose **Done**, not **Move to Trash**, and remove the mark as described
below. If the file did go to the Trash, put it back (Finder → Trash → right-click → **Put Back**)
or extract the ZIP again.

Polder's own explanation appears only when macOS lets the file run, for example after you click
**Open Anyway** in **System Settings > Privacy & Security**. `Polder.command` checks for the mark
before it runs the Python, for every command except `stop`. If the mark is there, it does not
start the Python: the window begins with "Polder did not start:", explains the mark, and shows the
command below for your install folder. When you double-click `Polder.command` (or start it with
only options), the window then waits for you to press Return. A command you type in Terminal, such
as `./Polder.command status` or `./Polder.command start`, prints the message and returns at once.
If the window says instead "Polder stopped unexpectedly (signal 9).", the mark is still the
cause. In both cases, follow this section.

**Open Anyway** in System Settings is not enough for this bundle. It approves one file only. On
macOS 27, the Python runs after you allow it, and then macOS blocks each native library with its
own dialog, which says Apple could not verify that a `.so` file is free of malware. In one test run, macOS refused 17
libraries and the services stayed down. Clicking through these dialogs does not get Polder
running, so do not do it. Earlier macOS versions can stop the Python itself instead.
Remove the mark from the install folder instead. Do the steps in this order:

1. **Check the checksum of the ZIP.** Follow [Download and verify](#download-and-verify). Go on
   only when the numbers match.
2. **Remove the mark from the install folder.** Open Terminal: press Command-Space, type
   `Terminal`, and press Return. Type the following command, then a space, and do not press
   Return yet:

    ```bash
    /usr/bin/xattr -drs com.apple.quarantine
    ```

    Drag the folder that contains `Polder.command` from Finder into the Terminal window. Terminal
    inserts the folder's path, and it handles spaces in the path for you. Read the path, then
    press Return. The command prints nothing when it works. For example, the finished line looks
    like this:

    ```bash
    /usr/bin/xattr -drs com.apple.quarantine ~/Polder/polder-<release>-macos-arm64
    ```

    Use the full path `/usr/bin/xattr`: a different `xattr` program on your `PATH` has other
    options. The `-s` flag makes `xattr` act on symbolic links themselves, so a link that points
    to a file outside the folder leaves that file alone.

3. **Start Polder** by double-clicking `Polder.command`, as described in
   [Start Polder for the first time](#start-polder-for-the-first-time).

> **Warning: use this command with care**
>
> It switches off macOS's download check for **every file** in that folder. Run it only on a
> folder that you extracted from a ZIP whose checksum you verified, and check the path before
> you press Return. Never run it on your home folder, `/Applications`, `Downloads`, `Desktop`,
> `Documents`, the root of an external drive, or a folder that a cloud service syncs.
>
> The checksum proves that your download is intact. It does not prove who built it: the
> `.sha256` file comes from the same release page as the ZIP. The attestation check in
> [Download and verify](#download-and-verify) (step 4) covers that.
>
> This is a workaround for unsigned builds, not a fix. Signing and notarization are
> planned for launch.

Polder never runs this command for you. When `Polder.command` finds the quarantine mark, before
it starts Polder or after macOS stopped the Python, it prints the command for its own install
folder, but only when that folder holds nothing but Polder's own files. It reads the mark on
`bundle.json` in the install folder, and it checks only the names at the top level of the folder, so
the install folder must be a new, empty folder that you created by extracting the ZIP. Do not put
your own files into it, also not into its subfolders such as `examples/corpus`, and do not extract
a new version over an old install folder. When the folder holds anything besides Polder's files,
which is usually the case when you extracted straight into `Downloads`, `Desktop`, `Documents`,
your home folder, or the root of an external drive, the window says Polder is not in a folder of
its own and prints no command. Extract the ZIP again into a new, empty folder and start Polder
from there. When the path of the install folder contains control characters, including invisible
Unicode characters that change how text is shown, such as direction marks, the window asks you to
move Polder to a folder whose path has only ordinary characters and prints no command. That path
includes the names of the folders above the install folder.

### If macOS blocks Polder.command itself

If you start `Polder.command` before you remove the mark, macOS can block that file first. Then:

1. Double-click `Polder.command`. macOS says it cannot verify the file, or that it could not be
   opened, and offers only **Done** (or **Move to Trash**). Choose **Done**.
2. Open **System Settings**, then **Privacy & Security**. Scroll down to the **Security**
   section. You see a message about `Polder.command` and a button **Open Anyway**. Click it.
3. Confirm with your password or Touch ID, then choose **Open**.

Terminal opens and runs the script. The window explains the quarantine mark and prints the
command for your install folder. Do not use **Open Anyway** again for `python3` or for any
library: it approves one file only. Remove the mark from the install folder with the command
above, then start Polder again.

## Start Polder for the first time

**On Windows**

Double-click `Polder.cmd` in the install folder.

**On macOS**

Double-click `Polder.command` in the install folder. Terminal opens and runs it. If you have
not yet removed the quarantine mark, do that first: see [macOS: Gatekeeper and
quarantine](#macos-gatekeeper-and-quarantine). If the mark is still there, macOS refuses to
open `Polder.command` and offers to move it to the Trash: choose **Done** and remove the mark
first. When `Polder.command` runs with the mark still on the other files, it does not start
Polder: the window explains the mark, prints the command, and waits for Return.

A window prints what Polder does. After a short wait your browser opens the **setup wizard**. The
wizard guides you through the rest of the setup, including the models and the language Polder
answers in (it proposes the language of your browser); see
[Setup wizard](operations/setup-wizard.md) for each step.

Polder keeps running in the background after you close the window or the browser tab. It listens
on `127.0.0.1` only, so other computers cannot reach it. Stop it as described in
[Stop, status, and doctor](#stop-status-and-doctor).

If a security dialog appears before the wizard opens, see [Windows: SmartScreen and Smart App
Control](#windows-smartscreen-and-smart-app-control) or [If macOS blocks
Polder.command itself](#if-macos-blocks-poldercommand-itself).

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
offering a **Run anyway** button. Polder's builds are unsigned, so Smart App Control can
block them. To check, open **Windows Security**, then **App & browser control**, then **Smart
App Control settings**. If it is on and blocks Polder, the choices are:

- Turn Smart App Control off. Read Microsoft's current documentation first: on some Windows
  versions you cannot turn it on again afterwards without reinstalling Windows.
- Do not run Polder on this computer. [ADR 0014](adr/0014-signing-and-distribution.md) says
  that machines with Smart App Control on, and some managed machines, may not be able to run
  Polder. Signed Windows builds are planned, once the project is accepted.

On a computer that your organization manages, ask your administrator before you change either
setting.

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
| `backup` | Copies your chats, settings, and project files to a new folder: see [Back up your data](#back-up-your-data). |

**On Windows**

```powershell
.\Polder.cmd stop
.\Polder.cmd status
.\Polder.cmd doctor
.\Polder.cmd logs
```

**On macOS**

```bash
./Polder.command stop
./Polder.command status
./Polder.command doctor
./Polder.command logs
```

Double-clicking the file again, or running it with `start`, starts Polder. If Polder already runs,
it opens the browser again and does not start a second copy.

## Windows: start Polder from the Start menu

To find Polder with Windows search, add it to your Start menu. The setup wizard offers this on its
last step ("Add Polder to the Start menu", ticked by default). To add it later, or again, run this
in the install folder:

```powershell
.\Polder.cmd shortcut
```

This writes one shortcut, `Polder.lnk`, to your own Start menu folder
(`%APPDATA%\Microsoft\Windows\Start Menu\Programs`). It needs no administrator rights and changes
nothing for other users. Type "Polder" in Windows search and press Enter: Polder starts, as with a
double-click on `Polder.cmd`. If it already runs, only the browser opens.
The shortcut shows the logo an administrator uploaded under branding, when there is one, and else
the Polder logo from `polder.ico` in the install folder. It takes the logo that is current when you
run the command: after a new upload, or a reset to the default logo, run `.\Polder.cmd shortcut`
again to show it.

To remove the shortcut, run `.\Polder.cmd shortcut --remove` in the install folder the shortcut
starts. It deletes that one file and nothing else. A shortcut that starts Polder from another
folder is left in place, and the command names that folder: run the command there instead, or
first run `.\Polder.cmd shortcut` here to point the shortcut at this folder.

The shortcut points at the install folder it was made from. After you move the folder or update to
a new one, start Polder once from the new folder. When the shortcut still starts `Polder.cmd` of a
folder that is gone or that holds an older Polder release (on a local drive, never a network path),
the start names that folder in a note. It does not change the shortcut: rewriting a shortcut
without being asked looks like malware to security software. Choose **Use this folder for the
shortcut and autostart** in the icon's menu, or run `.\Polder.cmd shortcut` in the new folder, to
point it there. That menu item can be chosen only in the case above: a newer release takes over,
an older one does not take back, so two install folders that both still exist do not pull the
shortcut back and forth. It never adds a shortcut you did not ask for. When
`.\Polder.cmd doctor` warns that the shortcut starts Polder from another folder, run
`.\Polder.cmd shortcut` in the folder you want it to start.

## Windows: the status icon

When Polder starts, its icon appears in the notification area of the taskbar, so you see at a
glance whether Polder runs. It appears every time you start Polder: from `Polder.cmd`, from the
Start menu, and from `.\Polder.cmd start`, also after a start that takes longer than usual or
where a service could not start; only a start that ends without Polder running shows no icon.
Starting Polder again while it runs brings back an icon you quit. To start Polder without the
icon, run this in the install folder:

```powershell
.\Polder.cmd start --no-tray
```

To show the icon without starting Polder, or to bring it back after you quit it:

```powershell
.\Polder.cmd tray
```

The icon is the Polder mark, or the logo an administrator uploaded, with a colored dot: green when
Polder runs, amber while it starts or stops, red when a service is down or setup is not finished.
When Polder is stopped, the mark is grey. A newly uploaded logo shows within a minute. The tooltip says the same in words. Right-click the icon for Open Polder, Start, Stop, Index
the documents, Show the log, Run doctor, Collect diagnostics, Show notifications, Start the tray
with Windows, Use this folder for the shortcut and autostart, and Quit; double-click opens Polder in the browser. Quit
asks whether Polder stops as well. The icon stays when you close the browser tab, and also when
Polder stops, so you can start it again from there.

The icon shows a Windows notification for two things only: Polder stopped unexpectedly, and indexing
finished with errors. The second gives the number of files Polder could not read, never their names,
and covers every run: one you start yourself, one on a schedule, and one after an upload. To switch
notifications off or on again, choose **Show notifications** in the menu; a check mark means they
are on.

The icon starts with Windows only when you choose "Start the tray with Windows" in its menu, or
run `.\Polder.cmd tray --autostart on`. That adds one value for your user account only;
`.\Polder.cmd tray --autostart off`, or the same menu item, removes it again. After an update,
the value still starts the icon of the old folder. The first start from the new folder says so,
and changes nothing. Choose **Use this folder for the shortcut and autostart** in the icon's menu
to point the value at the new folder, by the same rule as the shortcut: a newer release takes
over, an older one does not take back. Neither a start nor that item adds the value when you have
not chosen it.

One icon runs per user and data folder; a second one ends at once. An icon of an old install folder
that still runs keeps that place, so quit it before you start a new version (see
[Update](#update)).

## macOS: start Polder from Spotlight

The install folder holds `Polder.app`, with the Polder icon. Opening it does the same as
double-clicking `Polder.command`: Terminal opens and starts Polder, or only opens the browser when
Polder already runs. Press Command-Space, type `Polder`, and press Return.

Remove the quarantine mark first (see [macOS: Gatekeeper and
quarantine](#macos-gatekeeper-and-quarantine)). The command there covers `Polder.app` too: after
you run it, opening the app starts Polder. While the mark is still on the app, opening it the first
time shows only a macOS dialog with **Done** and **Move to Trash**: choose **Done**. Polder's own
"Polder did not start" window appears only if you then allow the app with **System Settings >
Privacy & Security > Open Anyway**, and Polder still does not start.

You can keep the install folder where it is, or move the **whole folder** to `Applications`, which
also lists Polder in Apps (Launchpad before macOS 26). Stop Polder before you move it. Do not
move `Polder.app` out of the folder on its own: it starts the `Polder.command` next to it, and says
so when there is none.
To keep it at hand, drag `Polder.app` to the Dock, which leaves the file where it is.

Spotlight can take a few minutes to find a new app. After an update, it can show both the old and
the new Polder until you delete the old install folder.

## macOS: the status icon in the menu bar

When Polder starts, its icon appears in the menu bar at the top right of your screen. It shows at a
glance whether Polder runs, and it stays when you close the browser tab, so Polder no longer runs
unseen. It appears every time you start Polder: from `Polder.command`, from `Polder.app`, and from
`./Polder.command start`. That includes a start that takes longer than usual or where a service could
not start, because Polder still runs then; only a start that ends without Polder running shows no
icon. Starting Polder again while it runs brings back an icon you quit. To start Polder without the icon, run this in the install folder:

```bash
./Polder.command start --no-tray
```

To show the icon without starting Polder, or to bring it back after you quit it:

```bash
./Polder.command tray
```

The icon is a small black-and-white picture of flat land with ditches and a low sun. macOS colors
it to fit a light or dark menu bar. The shape tells you the state, so you never depend on color:

| Icon | Meaning |
|---|---|
| The plain picture | Polder runs |
| A small hollow ring in the lower right corner | Polder is starting or stopping |
| A small disc with an exclamation mark | A problem: a service is down, setup is not finished, or Polder does not answer |
| The plain picture, faded | Polder is stopped |

Hold the pointer over the icon, or ask VoiceOver, for the state in words. Click the icon for the
menu. Its first line, greyed out, also names the state. The items are Open Polder, Start, Stop,
Index the documents, Show the log, Run doctor, Collect diagnostics, Open at Login, and Quit. Items
that do not apply are greyed out: you cannot choose Start while Polder runs, or Stop while it is stopped. The
icon stays when Polder stops,
so you can start Polder again from the menu.

Quit removes the icon. Unless Polder is stopped, Quit asks what to do: **Stop Polder**, **Keep Polder
running**, or **Cancel**. The icon sends no notifications (on Windows it does) and shows no Dock icon.

The icon opens at login only when you choose **Open at Login** in its menu, or run:

```bash
./Polder.command tray --autostart on
```

This writes one file for your user account only,
`~/Library/LaunchAgents/io.github.polder-ai.polder.tray.plist`, and does not change anything for
other users. It takes effect at your next login. `./Polder.command tray --autostart off`, or the
same menu item, removes the file. At login the icon appears, but Polder itself does not start:
choose **Start** in the menu. macOS can show a "Background Items Added" notice when the file
appears, and can list the item under the name of the Python that comes with Polder (`python3`).
You can switch it off there too. Both are macOS behavior that has not been checked on every macOS
version yet.

One icon runs per user and install folder; a second `tray` command ends at once. The icon opens no
port and talks only to Polder on your own computer. If the icon does not appear, or an error
interrupts it, the file `logs/tray/tray.log` in the [data folder](#where-your-data-lives) says why.

## Back up your data

`backup` copies what Polder cannot make again. Polder may keep running, and nothing is sent anywhere.
Give the full path of a folder, in quotes. A folder on another disk or a USB stick is best: these
lines are examples. Every backup gets a new folder of its own in it, such as
`polder-backup-20260131-0930`, so you can use the same line each time.

**On Windows**

```powershell
.\Polder.cmd backup "$HOME\Polder backup"
```

**On macOS**

```bash
./Polder.command backup "/Volumes/My disk/Polder backup"
```

| In the backup | Not in the backup |
|---|---|
| Chats, roles, saved settings, and the names of projects (`db/`) | The models: Polder downloads them again |
| The configuration (`config/`) and the logo (`branding/`) | The search index of your documents, Confluence, and Jira: indexing builds it again |
| The files you added to projects, to chats, and to your inbox (`index/filesystem/projects/`) | Your own documents folder, and the exports of Confluence and Jira: copy those yourself |
| The list of files that Polder added to your documents folder (`index/filesystem/uploads/`) | Incognito chats, which are never kept, and the logs |

- **The backup is not encrypted.** Whoever can open the folder can read your chats and documents, and
  the files in `config` can hold passwords and keys. Use a disk that is encrypted, and not a folder
  that OneDrive or iCloud Drive copies to the internet.
- **Only you can open the new folder**, also when the folder around it is shared. A USB stick often
  has no such protection: the command then warns before it writes anything.
- **What you deleted before the backup is not in it.** An older backup still has it.
- `polder-backup.json` in the folder lists what is in the backup. Polder writes it last: a folder
  without it is not a finished backup. When something could not be copied, such as a configuration
  file that is not in its place, the command says that the backup is not complete.
- Polder refuses a folder inside its own data or install folder, and inside a folder that it indexes:
  your documents folder, or the exports of Confluence and Jira. There, the next indexing run would
  make your chats and private projects searchable.

### Put a backup back

The backup has the same folders as the [data folder](#where-your-data-lives). Use the version of
Polder that made the backup, or a newer one. `polder-backup.json` names that version.

**Restore only a backup you trust.** It replaces your settings, roles, and configuration, and Polder
does not check who made it or whether it was changed: `polder-backup.json` is a list, not a proof.

**On a new computer**, or after you lost the data folder: install Polder, but do not start it yet.
Make the data folder, and copy everything in the `polder-backup-...` folder into it. Then start
Polder. The setup wizard opens, because the models have to be downloaded again.

**In place of the data you have now:**

1. Stop Polder.
2. Make a new folder outside the data folder, for example `Polder old`. Move these folders from the
   data folder into it: `db`, `config`, `branding`, and, from `index/filesystem`, `projects` and
   `uploads`. A folder that is not there does not matter.
3. Copy the same folders from the `polder-backup-...` folder to the places they came from. Copy
   `projects` and `uploads` one by one: do not copy `index` itself over the `index` in the data folder.
4. Start Polder. When all is well, delete `Polder old`.

**Did you put settings in the file `.env` or in a file that a variable names?** Polder does not read
those from the data folder. Copy `config/.env` from the backup to the install folder, and each file in
`config/from-environment` to the place that its variable names.

What you did after the backup was made is not in it. At its start Polder builds the search index of
each project again; until that is done, a question about the project finds nothing. If your documents
are not indexed yet, choose **Administration > Documents folder > Index the documents**.

In a Git checkout the backup has the same folders, but the files belong in other places. `parts` in
`polder-backup.json` names the place each folder came from.

## Update

1. Stop the running Polder: `.\Polder.cmd stop` (Windows) or `./Polder.command stop` (macOS) in the
   **old** install folder. Quit the status icon too (its menu's **Quit**), so the new version can
   show its own.
2. Optional but wise: [make a backup](#back-up-your-data) with the old version, when it has the
   `backup` command (0.2.0 and later). With an older version, copy the data folder somewhere safe
   while Polder is stopped. You can leave out its `models` folder, which is most of its size.
3. Download, verify, and extract the new version into a **new** folder, as above.
4. On macOS, remove the quarantine mark from the new folder too, after you verified the checksum
   of the new ZIP: see [macOS: Gatekeeper and quarantine](#macos-gatekeeper-and-quarantine).
5. Start Polder from the new folder. On Windows, when you use the Start menu shortcut or "Start
   the tray with Windows", this start says that they still start the old folder. Choose "Use this
   folder for the shortcut and autostart" in the new icon's menu to point them at the new folder.
   The item can be chosen when the old folder is gone or holds an older release.
6. When it works, delete the old install folder.

The new version uses the same data folder, so your configuration, models, and indices stay
([ADR 0007](adr/0007-per-user-data-directory.md)). Polder does not check for updates by itself.
Watch the releases page for new versions.

What an update keeps, and what the new version builds again:

| Part of the data folder | After the update |
|---|---|
| `state.json`: the chosen system profile | Kept. |
| `config/`: `polder.yaml` and the agents' configuration | Kept. A setting the new version adds takes its default until you set it. |
| `models/` | Kept. A profile that now runs another model asks for it in the setup wizard (see below). |
| `db/threads.db`: chats, roles, saved settings, projects | Kept. The new version adds what it needs to the database when it starts, and first puts a copy in `db/before-update/`. When that copy cannot be made, for example because the disk is full, Polder does not start and changes nothing. |
| `index/`: the extracted text and the search index | Kept, and searchable at once. The next indexing run reads again only the files whose reader changed, and the index rebuild after it embeds only their text again. |

Indexing after an update to 0.1.0:

- **Word files are read again.** The Word reader now also reads headers, footers, footnotes,
  comments, and text boxes, so the next indexing run reads every `.docx` file again, and a `.doc`
  file when it is really a `.docx` or LibreOffice reads it. The log shows them as `resume` in its
  `Partition:` line. Until that run ends, search uses the text that was indexed before.
- **The keyword index is added.** Hybrid search needs a keyword index next to each part of the
  search index. Until it exists, the first search builds it in memory and the log says
  `building the keyword index in memory`; the next index rebuild writes it to disk (`keyword
  index written`) without embedding anything again.

Indexing after an update to 0.1.1:

- **Word files are read again.** In 0.1.0, text in a header, footer, note, or text box stopped the
  OCR of a scan in a Word file. The next indexing run therefore reads every `.docx` and `.doc` file
  again. Text that did not change is not classified or embedded again. Without OCR, as in the
  release bundle, the result is the same as before.

Indexing after an update to 0.2.0:

- **Scans are read.** The bundle now has OCR, and it is on. The next indexing run reads the scans that
  failed before, so it takes longer. An administrator can turn OCR off under **Administration >
  Settings > Read scanned documents (OCR)**. Scans in a project must be added again.
- **Dutch and English.** The documents agent's configuration of 0.1 names only English for OCR. When
  you did not edit that file, the first start of 0.2.0 replaces it with the new one and keeps your
  documents folder. If you edited it, Polder leaves it alone: set
  `parsers.ocr.languages: ["eng", "nld"]` in it and restart Polder. When the languages change, the next
  indexing run reads the scans again that were read before. If your configuration says
  `parsers.ocr.enabled: false`, OCR stays off.

A CI job checks this for every change that touches the data folder: the previous release writes a
data folder, and the new version must open it with the thread, the settings, and the index intact
([#471](https://github.com/polder-ai/polder/issues/471)).

Updating from 0.1.0-beta.3 to 0.1.0-beta.4 needs one extra step only on a Mac that uses the
`apple-silicon-32gb` profile. That profile now runs Qwen3.5-9B, a model file that beta.3 did not
download. Until it is there, Polder runs without its answer model, and the setup wizard offers it
([#422](https://github.com/polder-ai/polder/issues/422)):

1. Start Polder from the new folder. The start says that the model is missing and which page
   installs it, such as `http://127.0.0.1:3000/setup`, and opens that page in your browser.
2. In the **Models** step, install the model of `apple-silicon-32gb`: a download, or an offline
   model pack ([Model downloads](operations/model-downloads.md)). Files you already have are not
   downloaded again.
3. Polder then restarts its services with the new model by itself. Your settings, documents
   folder, index, and chats stay.

Other profiles keep their models in that update. A question asked before the model is installed
gets an answer that names the missing model and links to the setup page.

Updating to 0.1.0 from an earlier version needs the same step on a computer that uses the
`amd-unified-64gb` profile (AMD Ryzen AI Max). That profile now runs Qwen3.6-35B-A3B, a file of
22 GB, instead of Qwen3.5-4B. Until it is there, indexing sorts files into domains by keywords
only, and the next index run classifies the rest
([#288](https://github.com/polder-ai/polder/issues/288)).

### Go back to the previous version

A new version can change the database with your chats, and an older version cannot use the changed one.

**Back to 0.2.0 or later:** stop Polder, quit its icon, and start the old version from its own folder.
If the database did not change in between, that is all. If it did, the old version refuses to start,
changes nothing, and says "was used by a newer Polder" with the name of the copy to use. Then do the
steps below, without step 2.

**Back to 0.1.1 or 0.1.0:** do all the steps below before you start it. These versions do not check
the database, and **they delete files**: at their start, they can delete the files of every project and
chat that the older database does not know. The copy to use is `threads-before-update-000015.db`.

1. Stop Polder and quit its icon.
2. **For 0.1.1 or 0.1.0:** open `index/filesystem` in your [data folder](#where-your-data-lives), and
   copy the folder `projects` to a place outside the data folder. Or [make a
   backup](#back-up-your-data) with the new version, before step 1.
3. Open the folder `db` in the data folder, and make a new folder `newer` in it. Move `threads.db` into
   it, and also every file whose name starts with `threads.db-`: `threads.db-journal`,
   `threads.db-wal`, and `threads.db-shm`. Those are there only after a crash. If one stays behind, it
   can damage the copy of the next step.
4. Open the folder `before-update` in `db`. Copy the file that the message names to the folder `db`,
   and rename the copy to `threads.db`.
5. Start the old version from its own folder.

What this means for your data:

- **Chats, settings, and projects from after the update** are not in the copy. They are still in
  `db/newer`. To use the new version again: stop Polder, move `threads.db` and every `threads.db-` file
  out of `db`, and move the files in `newer` back. After 0.1.1 or 0.1.0, also copy the folders that are
  gone from `index/filesystem/projects` back from the copy of step 2.
- **The files of projects stay, from 0.2.0 on.** Version 0.2.0 and later never delete the files of a
  project that the database does not know. They write a line about them in the log. Version 0.1.1 and
  older can delete them: that is why step 2 is there.
- **The configuration stays as it is.** If the old version stops on a setting that it does not know,
  copy the folder `config` from the backup you made before the update.
- **The search index stays.** If a search finds nothing, index the documents again.

`before-update` keeps the last three copies. They hold your chats from before each update, also the ones
you deleted since, but not the ones you had deleted before it. When the new version works well, you can delete the folder.

## Uninstall

1. Stop Polder (see above).
2. On Windows, if you added Polder to the Start menu, run `.\Polder.cmd shortcut --remove` first.
   On macOS, if you chose **Open at Login** for the icon, run
   `./Polder.command tray --autostart off` first.
3. Delete the install folder.
4. Delete the data folder from the table above. This removes your models, indices, and chat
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

**On macOS, the window says "Polder did not start:" and names the quarantine mark, or "macOS stopped the Python that comes with Polder", or "Polder stopped
unexpectedly (signal 9)", or shows `Killed: 9`.** The extracted files still carry the quarantine
mark that macOS puts on downloads. Check the checksum of the ZIP, then remove the mark from the
install folder with the `/usr/bin/xattr -drs com.apple.quarantine` command in [macOS: Gatekeeper
and quarantine](#macos-gatekeeper-and-quarantine), and start Polder again. The window prints that
command for your install folder, but only when the folder holds nothing but Polder's own files.
Polder never runs it for you. If the window says Polder is not in a folder of its own, it prints
no command: extract the ZIP into a new, empty folder and start it from there. If the window shows
only "Polder stopped unexpectedly (signal 9)", it did not print the command: run it yourself on
the folder that contains `Polder.command`, after you check the checksum. `Killed: 9` appears in
older builds and when you run the bundled Python from a terminal yourself.

**On macOS, dialogs say Apple could not verify that a library is free of malware, or `doctor` reports
"library load disallowed by system policy".** The files still carry the quarantine mark. **Open
Anyway** approves one file only, so do not click it for each library: macOS refuses many
libraries (`.so`, `.dylib`, `.node`), and the services stay down. Stop Polder if it runs, check
the checksum of the ZIP, and remove the mark from the install folder with the
`/usr/bin/xattr -drs com.apple.quarantine` command in [macOS: Gatekeeper and
quarantine](#macos-gatekeeper-and-quarantine). Then start Polder again. The same warnings about
the command apply. While the install folder still carries the mark, `./Polder.command` and
`./Polder.command doctor` explain it instead of starting the Python.

**On Windows, answers never cite your documents, and `doctor` says an agent folder "is managed by
OneDrive or another cloud-sync program".** The install folder is in a folder that OneDrive syncs,
such as `Desktop` or `Documents`. Windows marks such folders as reparse points, as it marks links,
and Polder runs agents only from plain folders, so it skips every agent. Stop Polder, move the
install folder out of the synced folder, for example to a `Polder` folder directly in your user
folder (`%USERPROFILE%\Polder`), and start it from there.

**The window says "Port ... is taken by ..."** Another program, or an earlier Polder, uses a
port that Polder needs. If it is an earlier Polder, run `.\Polder.cmd stop` (Windows) or
`./Polder.command stop` (macOS) and start again. Otherwise close the program the message names.

**Polder says it is still starting.** The first start can take a few minutes. Run `status` to see
what is up, or `logs` to see what Polder prints.

**Anything else.** Run `doctor`. It checks the install folder, the bundled runtimes, the data
folder, and the ports, and it says in plain words how to fix each problem. If that does not
help, [open an issue](https://github.com/polder-ai/polder/issues) and paste the output of
`doctor`. Check the output first and remove anything you do not want to share, such as folder
names that contain your user name.

The [known issues](known-issues.md) page lists problems that the project already knows about.
