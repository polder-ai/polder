# Polder without a terminal

This page is for people who have never opened a terminal. It shows how to install, start, stop,
update, and report a problem with Polder by clicking, using only the files you downloaded and the
icon Polder puts on your screen. The [install guide](install.md) has the background and every
detail. This page keeps to the shortest path.

A *terminal* is a window where you type commands. A few steps cannot be done by clicking yet. For
each of them, this page says so, and gives you one line to copy and paste exactly as written. You
do not need to understand it. Look for the label **Needs a pasted line**.

> **What has been verified.** The steps follow the code of the launcher and the web app, and the
> install guide. The menu items named below exist in the code. A person who is not a developer has
> followed this page from the download to the first answer. The wording of a dialog can differ
> between operating-system versions. The downloads are unsigned builds for Windows 11 (x86-64)
> and macOS on Apple silicon: see [Install Polder](install.md).

## Before you begin

- **Your computer:** Windows 11 on an x86-64 computer, or a Mac with an Apple chip (M1 or newer).
- **Disk space:** about 2 GB for Polder, plus the language models. The setup wizard picks models
  that fit your computer and shows their size before it downloads anything. For the largest ones
  it advises about 29 GB free.
- **Time:** most of it is waiting for downloads. You do not have to stay with it.
- **Your documents:** you can start with the sample documents, and choose your own folder later.

Two folders come back on this page. The **install folder** holds the program: you make it when you
extract the ZIP. The **data folder** holds your settings, models, and chats: Polder makes it
itself. Your own documents stay where they are.

## What you do without a terminal

| Task | Windows | macOS |
|---|---|---|
| Download and extract | Clicks only | Clicks only |
| Check the download | **Needs a pasted line** | **Needs a pasted line** |
| Allow the unsigned app | Clicks only | **Needs a pasted line** |
| Start | Clicks only | Clicks only |
| Stop | Clicks only | Clicks only |
| Update | Clicks, plus the same pasted lines as an install | Clicks, plus the same pasted lines as an install |
| Report a problem | Clicks only | Clicks only |

## Open a terminal for a pasted line

Do this only when a step says **Needs a pasted line**. You paste one line and press Return. Nothing
is sent anywhere.

**On Windows**

1. Open the folder that the step names in File Explorer.
2. Click once in the empty part of the address bar at the top, so the path turns into text.
3. Type `powershell` and press Enter. A blue or black window opens, already in that folder.
4. Paste the line (Ctrl+V) and press Enter.
5. Close the window when it is done. Closing it does not stop Polder.

**On macOS**

1. Press Command-Space, type `Terminal`, and press Return. A window opens.
2. Type or paste the line the step shows. Where a step says to drag a folder or a file into
   the window, drag it from Finder: Terminal types its path for you.
3. Press Return.
4. Close the window when it is done. Closing it does not stop Polder.

## Install

1. **Download.** Open the [Polder releases page](https://github.com/polder-ai/polder/releases) in
   your browser. Pick the newest release. Under **Assets**, download two files for your system:
   the ZIP, and the `.sha256` file next to it. The **Assets** list is at the very bottom of the
   release, below the notes, and can take a moment to load. The ZIP names also appear earlier in
   the notes text: download from the **Assets** list. The names look like this, where `<release>`
   is the version, for example `0.1.1`:

    | System | ZIP | Checksum file |
    |---|---|---|
    | Windows | `polder-<release>-windows-x86_64.zip` | `polder-<release>-windows-x86_64.zip.sha256` |
    | macOS | `polder-<release>-macos-arm64.zip` | `polder-<release>-macos-arm64.zip.sha256` |

    On macOS with Safari, turn off **Open "safe" files after downloading** before you download.
    Open Safari's **Settings**, then **General**. Otherwise Safari can unzip the download and
    delete the ZIP before you check it, and the check in the next step then fails.

2. **Check the download.** **Needs a pasted line.** The checksum shows that the file arrived
   whole and was not changed on the way. It does not show who built it: the download is unsigned, and
   the checksum comes from the same release page as the ZIP.

    **On Windows**

    Open the folder that holds the downloads (see [Open a terminal for a pasted
    line](#open-a-terminal-for-a-pasted-line)) and paste this line:

    ```powershell
    Get-FileHash .\polder-*-windows-x86_64.zip | Format-List
    ```

    PowerShell prints a long number after **Hash**, and the name of the ZIP after **Path**.
    If the folder also holds an older Polder ZIP, it prints one block for each: use the one
    with your new version. Right-click the `.sha256` file, choose **Open with**, then
    **Notepad**. The long number in the file must match the printed one, letter for letter.
    Capital and small letters count as the same.

    **On macOS**

    1. Open Terminal. Type `cd` and a space. Drag the folder that holds the downloads from
       Finder into the window, and press Return. Nothing is printed: that is right.
    2. Paste this line, type a space after it, and do not press Return yet:

        ```bash
        shasum -a 256 -c
        ```

    3. Drag the `.sha256` file from Finder into the window, and press Return.

    The answer ends with `OK` when the file is whole. If it says `No such file or directory`,
    the ZIP is not in the folder you dragged first: check that both files are in it, and do this
    check again. `FAILED` without that message means the download is broken: delete both files,
    download them again, and do not open the ZIP.

    If the numbers differ, delete the download and fetch it again. Do not open it. The install
    guide also describes a [second check](install.md#download-and-verify) for people who use
    GitHub's command-line tool. You can leave it out.

3. **Extract to a short folder.** The folder name matters: Polder holds many nested files, and a
   long path can break it on Windows.

    **On Windows**

    1. In File Explorer, click the address bar, type `%LOCALAPPDATA%\Programs`, and press
       Enter. If Windows cannot find it, type `%LOCALAPPDATA%`, press Enter, and create a
       folder named `Programs` there. Open it.
    2. Create a folder named `Polder` and open it. In it, create a folder named
       `polder-<release>` and open that.
    3. Click the address bar and copy the path that it shows (Ctrl+C).
    4. Right-click the ZIP and choose **Extract All...**. Replace the proposed folder with the
       path you copied (Ctrl+V). Do not extract into `Downloads`, `Documents`, or a folder
       that OneDrive syncs.
    5. Click **Extract**. The ZIP holds tens of thousands of files, so more than 10 minutes is
       normal. Wait until the window closes by itself.

    This folder is yours alone. A folder directly on your system drive is shorter, but every
    account on the computer may usually change what is in it, and Polder trusts the files in
    its install folder like program code. Use one only when nobody else has an account on
    this computer.

    **On macOS**

    1. In Finder, create a folder named `Polder` in your home folder, and move the ZIP into it.
    2. Double-click the ZIP. Archive Utility extracts it into a new folder next to it, such as
       `polder-<release>-macos-arm64`.
    3. Leave the files where they are. Do not extract into `Downloads`, `Desktop`, or
       `Documents`, and do not put your own files into the new folder.

    The new folder is your **install folder**. Everything Polder needs is in it.

4. **Allow the unsigned app.**

    **On Windows**

    You do this at your first start, in the next section. Windows asks once whether to run
    the file, and you answer in the dialog.

    **On macOS**

    **Needs a pasted line.** macOS marks every file from a download, and it refuses to run
    marked files from this unsigned download. Remove the mark from the install folder before you
    start Polder:

    1. Open Terminal. Paste this line, type a space after it, and do not press Return yet:

        ```bash
        /usr/bin/xattr -drs com.apple.quarantine
        ```

    2. Drag the install folder (the one that holds `Polder.command`) from Finder into the
       Terminal window.
    3. Read the path that appears: it must end with the name of the install folder. Then press
       Return. Nothing is printed when it works.

    This switches off macOS's download check for every file in that folder. Use it only on
    the folder you just extracted from the ZIP whose checksum matched. Never use it on your
    home folder, `Downloads`, `Desktop`, or `Documents`. The reasons and the other ways it
    can go wrong are in [macOS: Gatekeeper and
    quarantine](install.md#macos-gatekeeper-and-quarantine).

    If you opened `Polder.command` or `Polder.app` before this step, macOS showed a dialog
    with **Done** and **Move to Trash**. Choose **Done**, never **Move to Trash**. Do not
    click **Open Anyway** in System Settings for each file: it approves one file only and does
    not get Polder running.

5. **Start Polder and follow the wizard.** See the next section. The first start opens the setup
   wizard in your browser. It asks for everything else with buttons and fields: the hardware, the
   models, the folder with your documents, and the language. If you are not sure, keep what the
   wizard proposes: you can change it later. See [Setup wizard](operations/setup-wizard.md).

## Start Polder

**On Windows**

1. Open the install folder in File Explorer.
2. Double-click `Polder.cmd`.
3. If Windows shows **Windows protected your PC**, click **More info**, then **Run anyway**.
   If it shows **Open File - Security Warning**, click **Run**. You may see this again for
   another file the first time Polder starts it.
4. A window prints what Polder does. After a short wait your browser opens Polder.
5. A small Polder icon appears in the notification area at the right end of the taskbar. If
   you do not see it, click the small arrow (**Show hidden icons**).

On the last wizard step, keep **Add Polder to the Start menu, so Windows search finds it**
ticked. From then on you can press the Windows key, type `Polder`, and press Enter instead of
opening the folder.

If a security dialog offers no **Run anyway**, Smart App Control is blocking Polder. See
[Windows: SmartScreen and Smart App Control](install.md#windows-smartscreen-and-smart-app-control).

**On macOS**

1. Double-click `Polder.command` in the install folder, or open `Polder.app` in the same
   folder. You can also press Command-Space, type `Polder`, and press Return.
2. A Terminal window opens and prints what Polder does. This is normal: you do not need to
   type in it. After a short wait your browser opens Polder.
3. A small Polder icon appears in the menu bar at the top right of your screen.

Do not move `Polder.app` out of the install folder on its own. To keep Polder in
`Applications`, move the whole install folder, with Polder stopped.

The window may print lines such as "stop Polder with `./Polder.command stop`" or "Index your
documents with `./Polder.command index`" (`.\Polder.cmd` on Windows). They are for people who use
a terminal. You can ignore them: the icon's menu does the same (**Stop**, **Index the
documents**).

Polder keeps running when you close the window or the browser tab. To open it again, start it the
same way: it opens the browser and does not start a second copy.

## Ask your first question

On the last page of the wizard, click **Go to the chat**.

1. Click the box at the bottom of the page, type a question, and press Enter. Did you keep the
   sample documents? Then try `How quickly must the on-call engineer acknowledge a SEV1 page?` The
   answer is within 10 minutes.
2. Read the answer. The small numbers in it point to the documents it comes from. Click a number,
   or **Sources** under the answer, to see which document that is, and check it there.

If the answer is `No information found in the sources.`, Polder may still be reading your
documents. Open **Administration**, then **Indexing**, to see how far it is, and ask again when it
is done. If it still finds nothing, use words that are in the document itself.

## The status icon and what it does

The icon shows whether Polder runs. Its menu starts, stops, and checks Polder without a terminal.
The grey first line of the menu says the state in words, such as `Polder: running (7 services)`.
The same text appears when you rest the pointer on the icon.

**On macOS**

The icon appears by itself every time you start Polder. Click it. The menu has **Open Polder**,
**Start**, **Stop**, **Index the documents**, **Show the log**, **Run doctor**, **Collect
diagnostics**, **Open at Login**, and **Quit**. Items that do not apply are greyed out.

**On Windows**

The icon appears by itself every time you start Polder, in the notification area at the right
end of the taskbar. If you do not see it, click the small arrow (**Show hidden icons**).
Right-click the icon. The menu has **Open Polder**, **Start**, **Stop**, **Index the
documents**, **Show the log**, **Run doctor**, **Collect diagnostics**, **Start the tray with
Windows**, **Use this folder for the shortcut and autostart** (after an update, see
[Update](#update-polder)), and **Quit**. Choose **Start the tray with Windows** once, and the
icon is also there after every sign-in, before you start Polder.

The icon stays when Polder stops, so you can start Polder again from its menu. If you quit the
icon, start Polder again the usual way: that brings the icon back.

For more about the icon, see [Windows: the status icon](install.md#windows-the-status-icon) and
[macOS: the status icon in the menu bar](install.md#macos-the-status-icon-in-the-menu-bar).

## Stop Polder

Closing the window or the browser tab does not stop Polder. It keeps running in the background.
To stop it:

1. Click the Polder icon in the menu bar on macOS, or right-click it in the notification area of
   the taskbar on Windows.
2. Choose **Stop**.
3. Open the menu again. Polder has stopped when the grey first line says `Polder: stopped`.

When you choose **Quit** while Polder still runs, the icon asks whether Polder stops as well. Pick
the option that stops Polder (**Stop Polder** on macOS, **Yes** on Windows).

Without the icon, start Polder again the usual way: it does not start a second copy, and it
brings the icon back. If that does not work either, **needs a pasted line**, in the install
folder:

**On Windows**

```powershell
.\Polder.cmd stop
```

**On macOS**

```bash
./Polder.command stop
```

If Polder says a port is taken at the next start, an earlier Polder still runs. Stop it as above,
then start again.

## Update Polder

Polder does not check for updates. Watch the [releases
page](https://github.com/polder-ai/polder/releases). Your documents, models, indices, and chats
live in a separate data folder, not in the install folder, so an update keeps them. Do not extract
a new version over the old install folder.

1. **Stop Polder and close its icon.** Click the icon, choose **Quit**, and pick the option that
   stops Polder (**Stop Polder** on macOS, **Yes** on Windows). The icon belongs to the old
   folder; the new version shows its own icon when it starts.
2. **Optional, but wise: copy your data folder.** Polder is stopped now, so a plain copy is complete.
   Open the folder that holds it, and copy the folder named `Polder` to a safe place:

    **On Windows**

    In File Explorer, click the address bar, type `%LOCALAPPDATA%`, and press Enter.

    **On macOS**

    In Finder, choose **Go**, then **Go to Folder...** (Shift-Command-G). Type
    `~/Library/Application Support` and press Return.

    The copy can be more than 20 GB, because the models are in it. To save room, open the folder
    `Polder` and copy everything in it except the folder `models`.

3. **Download, check, and extract the new version** into a **new** folder, as in
   [Install](#install), steps 1 to 3.
4. **On macOS, remove the mark from the new folder** (step 4 of [Install](#install)): the
   **needs a pasted line** step.
5. **Start Polder from the new folder.** It uses the same data folder, so it opens ready, with your
   settings, models, and chats. The wizard does not open again.
6. **Check the shortcut and the icon.**

    **On Windows**

    If you use the Start menu shortcut or **Start the tray with Windows**, they still start
    the old folder. The first start from the new folder says so in its window, and names the
    old folder; it changes neither by itself. Right-click the new icon and choose **Use this
    folder for the shortcut and autostart**. The item can be chosen only while the shortcut
    or the setting starts an old folder that is gone or holds an older version: a newer
    version takes over from an older one, never the other way round. To use the new folder
    in any case, run `.\Polder.cmd shortcut` in it (a **pasted line**) for the shortcut, and
    choose **Start the tray with Windows** in the new icon's menu for the setting.

    **On macOS**

    Click the new icon's **Open at Login** if you used it before. The setting shows as off,
    because the stored one belongs to the old folder. Choosing it replaces it. Spotlight can
    list both the old and the new Polder until you delete the old folder.

7. **Delete the old install folder** when the new version works. It is the folder of the old
   version, `polder-<old release>` (on macOS `polder-<old release>-macos-arm64`), inside the
   `Polder` folder you made: in `%LOCALAPPDATA%\Programs` on Windows (or on your system drive, if
   you installed there), in your home folder on macOS. Move it to the Recycle Bin or the Trash.
   Never delete the data folder in this step: that is `%LOCALAPPDATA%\Polder` on Windows and
   `~/Library/Application Support/Polder` on macOS, a different folder that also has the name
   `Polder`.

Updating from 0.1.0-beta.3 to 0.1.0-beta.4 can need one more step for a model; see
[Update](install.md#update).

### Go back to the old version

You need the old install folder for this, or the ZIP of the old version. Stop Polder, close its icon,
and start Polder from the old folder. If it opens, you are done.

An update can change the database with your chats. Then the old version does not start, and its window
says "was used by a newer Polder", with the name of a copy that Polder made before the update.

**Is the old version 0.1.1 or 0.1.0?** Then do not start it yet. It does not say this, and it can
delete files that you added to projects and chats after the update. Do all these steps first, with the
copy `threads-before-update-000015.db`.

1. **Stop Polder and close its icon**, as in step 1 above.
2. **Only for 0.1.1 or 0.1.0: copy your project files.** Open the data folder (step 2 above), in it
   `index`, and in that `filesystem`. Copy the folder `projects` to a safe place outside the data
   folder, such as your desktop.
3. **Put the new database aside.** Open the folder `db` in the data folder, and make a new folder in it
   with the name `newer`. Move the file `threads.db` into it, and also every file whose name starts with
   `threads.db-`, if there is one. Windows can show `threads.db` as `threads`.
4. **Put the copy back.** Open the folder `before-update` in `db`, copy the file that the window names,
   and paste it in the folder `db`. Rename it to `threads.db`. If Windows shows the names without `.db`,
   type only `threads`.
5. **Start Polder from the old folder.**

Chats and settings from after the update are not in the copy; they are still in the folder `newer`.
Version 0.2.0 and later leave the files you added to projects where they are; for an older version you
have the copy of step 2. The [install guide](install.md#go-back-to-the-previous-version) says how to
use the new version again.

## Make a backup

A backup holds your chats, settings, and the files you added to projects and chats. It does not hold
the models, the search index, or your own documents folder.

**Needs a pasted line**, in the install folder. Polder may keep running. Every backup gets a new
folder, such as `polder-backup-20260131-0930`, in the folder between the quotes. You can type another
folder there, such as one on a USB stick, but not your documents folder: Polder refuses a folder that it
indexes.

**On Windows**

```powershell
.\Polder.cmd backup "$HOME\Polder backup"
```

**On macOS**

```bash
./Polder.command backup "/Volumes/My disk/Polder backup"
```

Without a terminal: stop Polder, and copy the data folder as in step 2 of [Update](#update-polder).

The backup is not encrypted: whoever can open it can read your chats and documents, and its folder
`config` can hold passwords. Keep it on a disk that only you use. To put it back, move and copy a few
folders by clicking: see [Put a backup back](install.md#put-a-backup-back). Restore only a backup you
trust.

## Report a problem

A report on GitHub is how the maintainers learn what went wrong. You need a free GitHub account to
send one. Nothing is sent from your computer by Polder: you copy text into the form yourself.

1. **Write down what happened.** Note what you did, what you expected, and what you saw instead.
   If a window printed a message, copy its text, or take a screenshot. Check the screenshot for
   names and folders you do not want to share.
2. **Find your versions.**
    - Polder: the version in the name of your ZIP or install folder, such as `0.1.1`.
    - Windows: **Settings**, **System**, **About**. It shows the Windows version, the processor,
      and the memory.
    - macOS: the Apple menu, **About This Mac**. It shows the chip, the memory, and the macOS
      version.
3. **Collect the diagnostics report.** Click the Polder icon and choose **Collect
   diagnostics**. Polder writes a report about your computer and your Polder (versions, hardware,
   profile, which services answer, the last lines of the log), then opens it in your text editor.
   This can take a minute. The report stays on your computer: Polder sends nothing anywhere. It
   masks your home folder, your user name, keys, e-mail addresses, network servers and shares,
   and the names of your documents, and leaves out log lines that may hold a question, an answer,
   document text, or the name of a document.

    Also choose **Run doctor**: it checks what Polder needs and says how to fix each problem. Its
    report is masked the same way.

    Without the icon, start Polder again the usual way: that brings the icon back. Without a
    working icon at all, **needs a pasted line**, in the install folder; the report appears in
    that window, so select it and copy it (`doctor` in place of `diagnostics` for the doctor):

    **On Windows**

    ```powershell
    .\Polder.cmd diagnostics
    ```

    **On macOS**

    ```bash
    ./Polder.command diagnostics
    ```

4. **Add more of the log, only when asked.** The diagnostics report already holds the last
   lines of the log, masked. When the developers ask for more, click the icon and choose **Show
   the log**. The newest log opens in your text editor; it is not masked. Copy only the lines
   around the time of the problem. To open the folder with all log files instead:

    **On Windows**

    In File Explorer, click the address bar, type `%LOCALAPPDATA%\Polder\logs\run-all`, and
    press Enter.

    **On macOS**

    In Finder, choose **Go**, then **Go to Folder...** (Shift-Command-G). Type
    `~/Library/Application Support/Polder/logs/run-all` and press Return.

    The log files are named `run-all-<date>.log`. The diagnostics report
    (`diagnostics-report.txt`) and the doctor report (`doctor-report.txt`) are in the same folder.
    If the folder holds no log file, Polder has not started yet: use the message from the window.
5. **Read everything before you share it.** Masking is a safety net, not a guarantee: a report
   can still hold a folder name, a server in a web address, or a name in an unusual place. A log
   you copy yourself is not masked at all: it can hold folder names with your user name, file
   names of your documents, and parts of your questions. Remove what you do not want to be
   public: a placeholder such as `<removed>` is fine.
6. **Open the form.** Go to the [beta test
   report](https://github.com/polder-ai/polder/issues/new?template=beta_report.yml). Fill in the
   fields from steps 1 and 2, paste the whole diagnostics report into **Diagnostics**, and add the
   doctor report (and any log lines) under **What happened?**. Tick the privacy check only when
   you did step 5. A report is public, as the rest of the issue is. See
   [Reporting a problem](operations/reporting-a-problem.md) for what the diagnostics report holds.

## Other tasks you can do by clicking

| Task | How |
|---|---|
| Change the name, colors, logo, or answer language | In the web app, open **Administration**, then **Settings** ([Settings](operations/settings.md)). |
| Choose another documents folder | **Administration**, then **Documents folder**. Polder saves the folder and restarts its documents agent. Then click **Index the documents** on the same page. |
| Index the documents again | **Administration**, then **Documents folder**, then **Index the documents**. Or the icon's **Index the documents**. |
| Read the files that failed again, for example after you set up OCR or LibreOffice | **Administration**, then **Indexing**, then **Retry failed files**. The button shows how many files it will read again and appears only when some failed. Polder skips a failed file until it changes, so a plain **Index the documents** does not read it again. |
| See how far indexing is | **Administration**, then **Indexing**. |
| Restart Polder | The icon's **Stop**, then **Start**. |
| Run the wizard again, to change the hardware profile or the models | Stop Polder. Open the data folder (`Polder`, in the folder that step 2 of [Update](#update-polder) opens) and delete the file `state.json` in it. Start Polder: the wizard opens. Models that are already there are not downloaded again. |

The **Administration** link is in the web app. It needs the administrator session that the first
start opens for you. If the page sends you away, start Polder again: the launcher opens the page
with a fresh sign-in.

## Remove Polder

1. **Switch off the automatic start.** Click the icon (right-click it on Windows). If **Open at
   Login** (macOS) or **Start the tray with Windows** has a check mark, choose it once to remove
   the mark.
2. **Stop Polder and close its icon.** Choose **Quit**, and pick the option that stops Polder.
3. **Windows only: remove the shortcut**, if you added Polder to the Start menu. In File Explorer,
   click the address bar, type `%APPDATA%\Microsoft\Windows\Start Menu\Programs`, press Enter, and
   delete the file `Polder.lnk`. File Explorer can show it as `Polder`.
4. **Delete the install folder**: the `polder-<release>` folder inside the `Polder` folder you made.
5. **Delete your data, only if you want to lose it.** The data folder holds your models, search
   index, settings, and chats: `%LOCALAPPDATA%\Polder` on Windows,
   `~/Library/Application Support/Polder` on macOS. Leave it in place if you may use Polder again.
   The folder with your own documents is not in it, but files that you added to a project, a chat,
   or your inbox in the web app are.

If you moved the models elsewhere with `paths.modelsDir` ([What lives where](what-lives-where.md)),
delete that folder too. The install guide has the same steps with commands: see
[Uninstall](install.md#uninstall).
