# Add a file to the shared documents

An administrator can add a file to Polder's shared documents straight from the chat box. Polder
saves it in a folder of the documents folder, the next index run processes it like any other file
there, and from then on **everyone who may search the shared documents can find and read it**.
To keep a file to yourself, add it to a [project](projects.md) instead.

## Who can do this

- Without sign-in (single-user mode): the browser that opened the admin link that Polder logs when
  it starts (see [Who is an admin](operations/settings.md#who-is-an-admin)).
- With sign-in: members of the admin group (`identity.keycloak.adminGroup`).

Everyone else does not see the menu entry, and the server refuses the upload. Projects have to be
on, because this feature uses their upload checks and limits.

## Add a file

1. In the chat box, open the **+** menu and choose **Add to shared documents (everyone can see
   it)**.
2. The first time, Polder asks you to confirm. The question names the folder the file goes to.
   Polder remembers your answer in this browser.
3. Choose the file.

A chip above the chat box shows how far the file is: the upload, then **Waiting for the next index
run**, then **Indexing…** (with the run's file count when it has one), and then **Ready to ask**.
If something goes wrong, the chip says why. Removing a chip only removes it from the list; the
file stays in the folder.

The file types and the largest file are the same as for projects (see
[Add documents](projects.md#add-documents) and [The largest file](projects.md#the-largest-file)).

## Where the file goes

The file goes into the folder `Polder uploads` of the **first** folder of the index: the first
one listed under **Administration** in the index status, in the order of the filesystem agent's
configuration. Changing the folders in the setup wizard can change which folder is first. An
administrator can choose another name with `uploads.subfolder` in the filesystem agent's
configuration (see the
[agent's README](https://github.com/polder-ai/polder/blob/main/agents/filesystem/README.md#uploads-into-the-documents-folder)).

Polder chooses the file name itself. It keeps the name you chose where it can, removes characters
that are not safe in a file name on Windows, macOS, or Linux, and never overwrites a file: when the
name is taken, it adds a number, such as `Report (2).pdf`.

Polder does not offer the entry when it cannot write to that folder, for example when the first
folder of the index cannot be reached, or when `Polder uploads` is a link to another place.

A file smaller than the index's minimum size (128 bytes by default) is refused, because the index
run would skip it.

On Windows, Polder does not offer the entry either when the first folder of the index is on a
network share (a `\\server\share` path or a mapped network drive), because it cannot rule out a
folder being swapped on the server during the write. A folder in a OneDrive or similar
cloud-synced location can show up as a link to Polder, and is then refused as well. A remote
file system that is mounted as a local disk (for example through WinFsp or Dokan) is not
recognized as a network share; do not use one as the documents folder for uploads. A file that
reaches such a folder anyway, for example from an earlier view of the page, is refused with a
message that says the folder is on a network share. That does not change by trying again: copy the
file into the folder yourself, or add it to a chat or a project.

## What to know first

- **Everyone can read it.** The file becomes part of the shared documents, with the same access
  rules as every other file in that folder.
- **Synced folders.** When the documents folder is in OneDrive, iCloud Drive, Dropbox, or a similar
  folder, the file leaves this computer through that service. Polder does not detect sync clients;
  the confirmation names the folder so you can check.
- **Classification.** The local model classifies the file during the index run, as it does every
  other file in the documents folder.
- **Removing it.** Delete the file from the folder as you would any other file. The next index run
  removes it from the answers.

Users who are not administrators add files to their own
[personal inbox](projects.md#your-personal-inbox) instead.

## Not available yet

- Deleting an uploaded file from the chat box.

For the reasoning behind upload targets, read
[ADR 0020](adr/0020-upload-targets-and-incognito-sessions.md).
