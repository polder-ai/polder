# Setup wizard

The setup wizard takes a fresh single-user installation from its first start to the first cited
answer in the browser, without a typed command. It lives at `/setup` in the web app and does its
work through the gateway's `/api/setup/*` routes, which ask the process supervisor (run-all) to
run each step as a job ([Process supervisor](run-all.md#setup-mode-and-setup-jobs)).

## When it opens

On a fresh install no hardware profile is recorded yet. Starting Polder then runs it in setup
mode: only the gateway starts, and the launcher opens the wizard in your browser with a one-time
sign-in link, so you are the administrator on that page.

- **Windows:** double-click `Polder.cmd` in the Polder folder.
- **macOS:** double-click `Polder.command` in the Polder folder.
- **Developer checkout:** `uv run polder start`.

If you close the tab, start Polder the same way again: Polder keeps running and opens the
wizard again. The wizard resumes where setup stands, after a reload of the page or a restart of
Polder: every step is derived from what the supervisor reports, and a download in progress is
followed again.

The wizard is for single-user installations. With sign-in through an identity provider the setup
routes do not exist, and the page says that the operators set up such an installation.

## The steps

| Step | What it does | Network |
|---|---|---|
| Hardware | Detects the processor, memory, and graphics hardware and recommends a hardware profile ([Hardware detection](hardware-detection.md)). You can confirm it or pick another profile that fits. Besides the recommended profile, the wizard lists the smaller serving profiles that also run on this computer, marked "not recommended for this computer"; the recommended one stays preselected. | none |
| Models | Installs the profile's models: download them, or import a model pack. See below. | only the download |
| Branding | Optional: product name, assistant name, logo, and the four brand colors, through the same contrast check as **Administration > Settings** ([Settings](settings.md)), and the largest file people can add to a project (25 MB by default, at most 100). | none |
| Documents | Points the documents agent at a folder on this computer, or keeps the sample documents for now. When `POLDER_FILESYSTEM_ROOT` is set, the step shows that folder, labeled as set by the variable. | none |
| Start | Asks for the **answer language** (see below), then finishes setup: the supervisor starts every service for the chosen profile. The wizard waits until the documents agent, the language model, and the embeddings answer. In a Windows install folder, a box (ticked by default) first adds Polder to your Start menu, as `.\Polder.cmd shortcut` does ([Install](../install.md#windows-start-polder-from-the-start-menu)): the supervisor writes the shortcut for its own folder, so the browser sends no path (`POST /api/setup/start-menu-shortcut`, no body). | none |
| Indexing | Starts indexing the documents folder and shows how far it is. You can ask questions while it runs. | none |

Then the wizard sends you to the chat. Answers grow as documents are indexed: a question asked
early may find more after indexing has finished.

### Answer language

The web app shows its texts in the browser's language, but the answers follow the platform
`language` setting ([Settings](settings.md)). The Start step therefore asks for the **Answer
language** (English or Dutch) and proposes one:

- a language already saved under **Administration > Settings**, for example by an earlier run of
  the wizard: that one, so running the wizard again after an update keeps it;
- with `settings.locked: true` in `polder.yaml`: the language that applies, read-only;
- a language other than `en` in `polder.yaml` (or `POLDER_LANGUAGE`): that one;
- otherwise (`en`, as `polder.example.yaml` ships it): the language of the wizard page, which
  follows the browser.

**Finish setup and start** saves the choice the way **Administration > Settings** does
(`PUT /api/settings`), so fusion's prompt and the fixed answers of the gateway follow it. It
saves only a language that differs from the one that applies, so an unchanged `polder.yaml` value
stays in charge. You can change the language later under **Administration > Settings**. If the
wizard cannot read the settings, it says so and finishes without saving a language.

### Documents folder

Type the full path of the folder, or paste it. To copy the path of a folder: on Windows 11,
right-click the folder and choose **Copy as path** (on Windows 10, hold Shift while you
right-click), or select it and press Ctrl+Shift+C; on macOS, hold Option, right-click the folder,
and choose **Copy “name” as Pathname**; on Linux, open the folder in the file manager, press
Ctrl+L, and copy the path. Quotes around a pasted path, as Windows adds them, are removed in this
step and in the model pack field.

Below the field, one line says that older `.doc` and `.xls` files are read by the built-in
readers, and that an installed LibreOffice can be switched on for them later under
**Administration > Settings > Older Office files**
([Settings](settings.md#older-office-files-an-installed-libreoffice)), on macOS and on Linux with
bubblewrap, not on Windows. The wizard itself neither searches for LibreOffice nor switches it on.
A second line says that Polder can read scans, that this makes indexing slower, and where to turn it
off ([Settings](settings.md#scanned-documents-ocr)).

#### Why there is no Browse button

A browser cannot hand a web page the absolute path of a folder, so the wizard would have to ask
Polder to open a folder dialog on the computer it runs on. Even a picker limited to a local,
single-user setup would still be opened by a background process: Polder often runs outside your
desktop session (a scheduled task, a launchd or systemd service, a detached process), where such a
dialog could land behind the browser and keep the single setup job busy until it times out. A
dialog also needs a separate implementation for Windows, macOS, and Linux that cannot be tested
without a desktop, and the Python that Polder bundles is not guaranteed to include a GUI toolkit.
The planned desktop shell ([ADR 0006](../adr/0006-packaging-and-desktop-shell.md)) would be the
place for a native folder picker.

### Indexing and restarts

run-all records when an index run starts in `index-state.json`, next to `state.json` in your
Polder data folder. It writes the file when the request starts at least one agent, or when an
agent already runs its index. A refused request writes nothing.

If Polder restarts after the profile was recorded but before any index run started, the wizard
does not say that setup is finished. It comes back to the indexing step, after the waiting screen
if the services do not answer yet. After an index run has started, a restart shows the finished
page. An installation that indexed before `index-state.json` existed has no such file, so the
wizard offers the indexing step once more; one click on it writes the file.

An installation where no agent can index (for example, Polder started with `--only` and without
the filesystem agent) sees the indexing step after every restart, because run-all always refuses
the request. Leave the step with the **Go to the chat** link, or fix the cause and run
`polder index`.

When run-all refuses the request, the step shows its reason, for example
`no agent could start indexing: filesystem-agent is not running`. (An older run-all sends only
the per-agent reasons; the gateway then shows `filesystem-agent: filesystem-agent is not running`.)
`polder index` prints one line per agent, `Cannot index filesystem-agent: <why>`. It prints
`Cannot index: <error>` only when run-all lists no agents.

### Watching indexing

The indexing step, the finished page, and **Administration > Indexing** show the run as it goes:

- the step it is in: looking for files, reading files, sorting documents, or building the search
  index;
- files done of the total, and how many files could not be processed;
- when it ends: **Finished** with the time, **Failed** with the reason, or **Interrupted** when
  the indexing process stopped (for example, Polder was stopped or the computer went to sleep)
  before it recorded an outcome. Run `polder index` to start again.

Next to it, **Folders in the index** lists the folders that global search (no project chosen)
covers: the filesystem agent's enabled `sources.roots`, with their full paths. If answers come
from a folder you did not expect, check this list first.

When the search index is rebuilt after the run (the default,
`research.auto_rebuild_index_after_pipeline`), a run counts as finished only after that rebuild.
While a run is going, the page asks the gateway for its state every 2 seconds, pauses while the
browser tab is hidden, and stops when the run ends. **Administration > Indexing** also checks
every 10 seconds while nothing runs, so it picks up a run started later with `polder index`.
Only administrators see it: in single-user mode the administrator session, with OIDC the
administrator group. From a terminal, `polder status` shows whether the run is still going, and
`polder logs` shows the log.

### Retrying failed files (#402)

Polder skips a file whose last parse failed (an error, no text, or a parse that was stopped at
`parsers.file_timeout_s` or `parsers.file_memory_limit_mb`) until the file changes. After you
turn on OCR or LibreOffice, the next indexing run reads the files it can help again by itself. After
you raised a limit, or installed Tesseract languages, read the failed files again:

- **Administration > Indexing** shows **Retry failed files (N)** while N files wait for it, and
  nothing when none do. N counts the files in that state now, not only the last run's failures.
  The button is off while a run is going. It starts a run that also parses those files, then the
  page follows the run as usual. If a run is going already, it says so and starts nothing.
- `polder index --retry-failed` does the same from a terminal and prints how many files it
  retries.

The button uses `POST /api/setup/index` with `{"retryFailed": true}`. Like every setup route it
exists in single-user mode only: with sign-in through an identity provider the page says to run
`polder index --retry-failed`. run-all passes the request on as `POST /index` with
`{"retry_failed": true}` and starts the agent's run with `?retry_failed=true`, or
`polder-filesystem-pipeline --retry-failed` when the agent's key is not set (the `retry_query`
and `retry_arg` of its `index:` block, see [run-all](run-all.md)). An agent whose block has
neither does not start for such a request.

### Models: download or import

The two ways are equal ([ADR 0008](../adr/0008-network-policy-and-model-provisioning.md)):

- **Download.** The wizard asks first and names the hosts it will contact: `huggingface.co` and
  a fixed list of Hugging Face download servers that it redirects to, named one by one in
  [Model downloads](model-downloads.md#the-hosts-it-contacts). Only after you confirm does it
  start the download. Every file is checked against its pinned SHA-256. The progress shows the step,
  the file, the bytes so far against the size, the rate, and the time left. You can cancel; a
  later download resumes the files already started.
- **Import a model pack.** Choose a pack from the list **Model packs found on this computer**, or
  type the full path of a pack (`.zip`) on this computer. A pack on a Windows network share is
  refused: copy it to this computer first. Nothing goes over the network.

#### Model packs found on this computer

The models step searches for packs when it opens, as long as no other setup job runs. It lists
them newest first, with the folder, the size, the date, and the profile named in the file name.
Choosing one fills the path field. The import then works as when you type the path. **Search
again** repeats the search, for example after you copied a pack into one of the folders. The text
field stays as the fallback.

The search is read-only:

- It looks for files named `polder-models-*.zip`, one level deep (not in subfolders), in the
  Polder folder, the folder that holds it, and `Downloads` and `Desktop` in the home folder.
- It lists at most 20 packs. It lists only regular files: links are left out. On macOS and Linux
  it lists only files owned by the account that runs Polder. A file with a modification time in
  the future sorts as "now". A path longer than the usual path limit is left out.
- It recognizes only Windows network shares (UNC paths) and leaves them out, by the same rules as
  the import. A network volume mounted on macOS or Linux (for example under `/Volumes` or
  `/mnt`) counts as local, so a `Downloads` folder on a NAS is searched.
- It never opens a pack. The import still checks every file in it.
- A search that runs longer than `timeout_s` (20 seconds by default) is stopped and ends as
  failed. The wizard also cancels a search that does not finish, and a search that is still
  running when you leave the step.
- It runs as the account that runs Polder (run-all), not as the browser's user. Where that is
  another account, for example a Windows scheduled task running as SYSTEM or a launchd or
  systemd service account, `Downloads` and `Desktop` are that account's folders, not yours. On
  Windows, a `Downloads` folder moved through the Windows known folders is not followed; only
  `%USERPROFILE%\Downloads` is searched. In these cases copy the pack into the Polder folder, or
  type its path.
- Which folders, which name pattern, and which limits apply are set in `tools/run-all.yaml` under
  `setup_jobs.find_packs` ([Process supervisor](run-all.md#setup-jobs-configuration)).

On macOS, the first search can make macOS ask whether Terminal (or Polder) may access the
`Downloads` or `Desktop` folder. The prompt appears on the computer that Polder runs on. If you
answer "Don't Allow", the search leaves those folders out; the other folders and the text field
still work.

A file that only lives in iCloud Drive or OneDrive (files on demand) is downloaded by the
operating system when Polder imports it. Keep the pack on the computer itself for a fully offline
import. This holds when you type the path too.

The list comes from `POST /api/setup/models/find-packs`. Like `/api/setup/hardware`, it is for
the administrator only. With an older run-all that does not know the search, the step shows the
text field only.

To copy the path of a pack: on macOS, hold Option, right-click the file, and choose **Copy as
Pathname**. On Windows, hold Shift, right-click the file, and choose **Copy as path**.

Each profile in the hardware step shows its download size, the free disk space advised for it,
and a rough download time at a stated connection speed; the download confirmation names the size
and the space again. The figures come from the `size` fields in `tools/models.yaml`: the sum of
the profile's GGUF files, with `download_estimate.headroom_fraction` on top for the advised space
and `download_estimate.reference_mbit_s` for the time. Hugging Face snapshots (the bge-m3
tokenizer and the reranker, about 0.5 GB together) have no size there and are not in these figures (the check below counts them). The
largest Apple Silicon profiles show about 23.3 GB of GGUF files and advise about 29.1 GB free.

Before anything downloads, `tools/download-models.py` checks that the GGUF files still to fetch
fit in the free space of the models folder, with no margin. It also counts the Hugging Face
snapshot files, with sizes from the repository listing (one request per snapshot, #405). A file that is
already there and passes its hash counts nothing. A file that fails its hash, including one of
the right size, is downloaded again in full and counts in full, because the download keeps the old
file until the new one verifies. What a `.part` file already holds is not counted twice. When the
space is short it stops with a message that names the space needed and the space free.

None of the current models needs a license to be accepted before the download.

## Test this computer (design, #313)

An optional check on the last step ("Test this computer"), never needed to finish setup; while
it runs, the finish button waits, and the test can be cancelled. The wizard calls
`POST /api/setup/benchmark` (no body, the same guards as the other setup routes), and the gateway
asks run-all for the `benchmark` setup job, which runs in Polder's supervisor, not in the
gateway. It downloads nothing: it measures only the recorded profile, and only when its models
are already on disk (run-all's job also takes a `profile`, which the gateway never sends).
run-all runs it only during setup, because a running Polder's own models hold the memory the
test needs. The
prompt is synthetic and RAG-sized (`tools/bench-inference.py`'s method: temperature 0,
prompt cache off, the server's own timings); no document is read.

- **Which server.** When Polder's own inference server runs and holds the profile's model, the
  test measures that server. When it holds another model, the test refuses rather than load a
  second model next to it. Otherwise it starts llama-server as run-all would (same build, model,
  context, and pin check) on 127.0.0.1 and a free port, with a random API key, and always stops
  it: after the test, on a failure, and on a cancel or timeout (the job's process group on Linux
  and macOS, a kill-on-close job object on Windows).
- **Time limit.** `setup_jobs.benchmark.timeout_s` in `tools/run-all.yaml` (240 s), model load
  included; the job runner kills the step 30 s later as a backstop.
- **Result.** Time to first token and generation speed, compared with the thresholds in the same
  block: slower than `slow_ttft_s` or `slow_generation_tok_s` recommends the next smaller profile
  that runs here, at least as fast as both `fast_*` values the next larger one (ordered by memory
  floor), otherwise keeping the profile. Profiles with the same language model count as one (the
  current profile, else one made for this kind of hardware), so the advice always names a profile
  with another model. The job never changes the profile; the admin chooses. The last result is
  recorded in `state.json` under `benchmark`, with the hardware fingerprint.

## Network use

The download in the models step is the only part of setup that uses the network, and only after
you confirm it. Hardware detection, the pack import, branding, the documents folder, starting the
services, indexing, and the status the wizard polls make no network request outside this
computer. After setup, the services run offline.

## Changing things after setup

Once setup is finished, `/setup` shows that Polder is set up and how to change things:

- **Product name, colors, logo, assistant, answer language:** **Administration > Settings**, at
  any time.
- **Older Office files (an installed LibreOffice):** **Administration > Settings > Older Office
  files**, in single-user mode ([Settings](settings.md#older-office-files-an-installed-libreoffice)).
  The wizard itself has no step for it.
- **Documents folder:** **Administration > Documents folder** opens the `/setup` page, where you
  choose another folder (single-user mode only; with sign-in through an identity provider the
  operator edits the documents agent's configuration). Polder saves the folder and restarts its
  documents agent at once, so it reads the new folder; the page then says so and shows which
  folder the next index run reads. Index the documents: the index run reports the previous
  folder's documents as missing, and they drop out of the answers. If you switch back later, the
  next index run makes that folder's unchanged documents searchable again. During the few seconds
  the agent restarts, a question that needs it may fail, and indexing is refused until the restart
  is done. A project document that is being converted or indexed at that moment is queued again when
  the agent is back; an upload that has not finished when the agent stops fails and has to be sent
  again. Choosing a folder writes the current example configuration with that folder, also over an
  unchanged one that an earlier beta created. That older file used LibreOffice, when installed,
  for `.doc` and `.xls`; the new one uses the built-in readers, which read no images and skip
  files over 20 MB. A configuration edited by hand is left alone: the
  page says where to set the folder, then restart Polder. If the restart fails, the page says to
  restart Polder and keeps indexing off: stop Polder (`.\Polder.cmd stop`, `./Polder.command stop`,
  or `polder stop`), start it again, then index.
- **A model the profile misses after an update:** when an update gives the recorded profile
  another model (0.1.0-beta.4 did so for `apple-silicon-32gb`), Polder runs without it until it is
  installed. `start` prints the setup page's address and opens it; `/setup` then shows the
  **Models** step for the recorded profile, with the missing files by name, instead of "set up".
  The step works as during setup (a download only after you confirm it, or a model pack), but only
  for the recorded profile: the supervisor refuses any other one. Once the files are verified, the
  supervisor restarts every service but the gateway with them, as at the end of setup, and the page
  waits until they answer. A chat question meanwhile says which model is missing and links to
  `/setup` (for the administrator; others see the general hint). If the services do not restart,
  the page says to restart Polder ([#422](https://github.com/polder-ai/polder/issues/422)).
- **Hardware profile or models:** the browser does not change these after setup; the supervisor
  refuses with "Polder is set up already". In a developer checkout, run
  `python3 tools/setup.py --profile auto`. In an installed Polder, stop Polder, delete
  `state.json` in your Polder data folder (`%LOCALAPPDATA%\Polder` on Windows,
  `~/Library/Application Support/Polder` on macOS), and start Polder again: with no profile
  recorded, the wizard opens again. Model files that are present and verified are not downloaded
  again.

## Troubleshooting

| What you see | What to do |
|---|---|
| "Start Polder with the launcher" | The gateway was not started by the supervisor, so the wizard cannot run its steps. Stop it and start Polder with `Polder.cmd`, `Polder.command`, or `polder start`. |
| "Setup is not done in the browser here" | Sign-in through an identity provider is on. Set up the installation as an operator ([Deployment](../deployment.md)). |
| The page says your administrator session ended, or sends you to the chat | The one-time sign-in expired (the admin session lasts 12 hours). Start Polder again with the launcher; it opens the wizard with a fresh sign-in. |
| "Polder is busy with another setup step" | One setup job runs at a time. Wait for it to finish, or cancel it in the step that shows its progress. |
| A download fails | The step shows the reason. A host that is not on the allow-list, a checksum that does not match, or a lost connection stop the download; try again, or import a model pack instead. |
| No pack is listed although you have one | The search looks only in the places above, one level deep. Copy the pack into the Polder folder and choose **Search again**, or type its path. |
| A pack is refused | The reason is shown under the path: it must be a full path to a `.zip` on this computer, not on a network share. |
| The folder step warns about a network share | The folder works, but indexing is slower and stops while the share cannot be reached. |
| After a folder change: "The folder is saved, but the documents agent did not restart" | The new folder is saved, but the documents agent may still read the previous one, so indexing stays off until Polder is restarted, also when the agent comes back by itself. Restart Polder, then index. `polder logs` shows why the restart failed, for example a port that was still in use. |
| A step's reason or warning is in English on a Dutch page | The wizard words the errors, warnings, and the hardware recommendation of the setup jobs in the page language by their codes. A reason it has no text for (a newer server, or an error from a step that gives no code, such as an unexpected failure of a tool) shows in English as the supervisor wrote it. |
| A service does not start after "Finish setup and start" | `polder doctor` (or `.\Polder.cmd doctor`, `./Polder.command doctor`) says why; `polder logs` shows the log. **Continue anyway** goes on to indexing and the chat. |
| Indexing is refused | The step shows run-all's reason, for example `no agent could start indexing: filesystem-agent is not running`. Wait until the services answer and try again. |
| The wizard opens at the indexing step after a restart | No index run has started yet, so setup is not over. Start indexing, or run `polder index`. |
| A question finds nothing right after setup | No index run has started. `polder doctor` warns about it; see [Troubleshooting](../troubleshooting.md#no-relevant-information-was-found-in-the-connected-sources-try-rephrasing-your-question). |

`polder doctor` in an installed Polder points to this wizard wherever a checkout would run
`tools/setup.py`.
