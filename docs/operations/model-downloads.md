# Model downloads and offline model packs

Polder needs model files that the installer does not contain: about 4 to 7 GB for most profiles,
and about 25 GB for `apple-silicon-48gb`, `apple-silicon-64gb`, `cpu-48gb`, and
`amd-unified-64gb` (the 22.1 GB language model, `bge-m3`, and the reranker). It gets them in exactly one networked phase: setup,
which you start yourself
([ADR 0008](../adr/0008-network-policy-and-model-provisioning.md)). After setup the services run
with `HF_HUB_OFFLINE=1` and download nothing.

This page covers the model files only. Setup has other networked steps, each with its own
rules: `uv sync` and `pnpm install` fetch Python and Node packages from their registries,
`tools/setup-llama.py` fetches the llama.cpp build from GitHub release URLs (`github.com` only,
pinned by SHA256 in `tools/llama.yaml`), and `tools/setup-ollama.py`, which runs only with `setup.py --with-ollama`, asks a local Ollama
daemon to pull its models from the Ollama registry. The allow-list below applies to
`tools/download-models.py` alone.

There are two equal ways to get the models onto a machine:

- **Download** them from Hugging Face with `tools/download-models.py`, which `tools/setup.py`
  runs for you.
- **Import an offline model pack** with `tools/model-pack.py`, for a machine without internet
  access. You build the pack on any machine that has the models.

Both check every file against the same pinned SHA256 hashes in `tools/models.yaml`, and both put
the files in the same places (see [What lives where](../what-lives-where.md)).

## Download

```bash
uv run python tools/download-models.py download --profile cpu-16gb
uv run python tools/download-models.py verify --profile cpu-16gb
```

### The hosts it contacts

The downloader connects only to the hosts in `ALLOWED_HOSTS` in `tools/download-models.py`, over
HTTPS on port 443. It checks every redirect before it follows it, and stops with the name of the
host when a redirect leads anywhere else.

| Host | Why |
|---|---|
| `huggingface.co` | The repository API and the `/resolve/<revision>/<file>` URL of every file |
| `cdn-lfs.hf.co`, `cdn-lfs-us-1.hf.co`, `cdn-lfs-eu-1.hf.co` | Large files stored with Git LFS; `huggingface.co` redirects to a signed URL here |
| `cdn-lfs.huggingface.co`, `cdn-lfs-us-1.huggingface.co`, `cdn-lfs-eu-1.huggingface.co` | Older names of the same download hosts |
| `cas-bridge.xethub.hf.co` | Large files stored with Xet, served as one plain HTTPS download |
| `us.aws.cdn.hf.co` | Large files stored with Xet: where `huggingface.co` currently redirects them, as a signed URL |

The `huggingface_hub` library does not name these download hosts: it follows any redirect that
leaves the Hub. That is why Polder downloads the files itself, with the Python standard library,
instead of through that library. The list comes from Hugging Face's download hosts and must be
confirmed against the traffic of a real download. A change to it gets a security review, and a
test keeps it fixed.

Other details:

- `HF_ENDPOINT` and other mirror settings are ignored.
- `HF_TOKEN`, needed for a gated repository, goes to `huggingface.co` only, never to a download
  host.
- **Proxies.** By default the downloader uses the system's proxy settings, as Python's `urllib`
  reads them: the `https_proxy`, `http_proxy`, and `no_proxy` environment variables (either case);
  when none is set, the proxy configured in the macOS network settings or in the Windows Internet
  Options (the registry). Every request then goes through that proxy, which sees the host names.
  The allow-list still applies to the URL and to every redirect. Pass `--no-proxy` to ignore all
  proxy settings and connect directly.
- The downloader sends no telemetry and no identifying header other than the user agent
  `polder-download-models`.

### What is checked

- **GGUF files** have a `sha256` pin in `tools/models.yaml`. A download that does not match is
  deleted. An entry without a pin is refused unless you pass `--allow-unpinned`.
- **Hugging Face snapshots** (the reranker, the embedding tokenizer, and the full embedding
  model) are pinned to a commit (`revision`), and their `files:` list pins the SHA256 of every
  file. A file that does not match is deleted, and nothing is installed in its place. `verify`
  checks every pinned file. Each item is a `path` with its own `sha256` key, as in the GGUF
  entries:

    ```yaml
    files:
      - path: "config.json"
        sha256: "26159e7ad065073448460117eb24b7a4572f6f4e78eadff65dc0a11c052449fa"
    ```

    A file name and its hash on one line (`tokenizer.json: <hash>`) looks like a leaked token to
    secret scanners, so the inventory never uses that form.
- A snapshot entry without `files:` is refused, like a GGUF entry without `sha256`, unless you
  pass `--allow-unpinned`. Then only its revision vouches for it, and the downloader prints a
  warning with the SHA256 of every file it received. `tools/setup.py` never passes this flag on
  its own.
- A file never grows past the `size` its entry lists (GGUF), or 64 GiB, with or without a
  `Content-Length`; a larger one is stopped and deleted.

The hash is computed over the whole file before it is moved into place, so a resumed download is
checked like a fresh one.

### Interrupted downloads resume

A broken download keeps its partial file, `<name>.part`, next to a small record,
`<name>.part.json`. Run the same command again and the downloader asks the server for the
missing bytes only. It continues the file only when all of these hold:

- the record was written by this downloader for the same URL and the same pin;
- the `.part` is the very file it created: a regular file (not a link, a FIFO, or on Windows a
  reparse point such as a junction), with one name, owned by you (on POSIX), with the device and
  file id in the record. The downloader checks the file with `lstat` before it opens it, opens it
  without following links and without blocking, and then compares the open file with what
  `lstat` saw;
- the server answers with `206 Partial Content`, a `Content-Range` that starts exactly where the
  file ends, and the same `ETag` (or `Last-Modified`) as before.

In every other case it deletes the partial file and starts at byte 0. When a resumed file does not
match its pin, the downloader fetches it once more from the start.

On Windows, resume relies on the same file id check. A file system that reports no file id
(some network shares) cannot pass it, so downloads there always start over.

Timeouts, dropped connections, and HTTP 408, 425, 429, and 5xx responses are retried with a
growing pause: 2, 4, 8, 16 seconds, at most 60. Pass `--retries N` to change the number of
attempts per file (default 5). After the last attempt the download stops with the last error and
tells you that the partial file is kept. A redirect to a host that is not on the list, an HTTP 404,
or a failed TLS certificate check is not retried.

### Progress for the setup wizard

The default output is for people. With `--progress json` the downloader writes one JSON object
per line on standard output, and every other message goes to standard error:

```json
{"model": "qwen3.5-4b-q4_k_m", "file": "Qwen3.5-4B-Q4_K_M.gguf", "phase": "download", "bytes": 1048576000, "total": 2740937888, "rate": 41943040, "eta": 40}
```

| Key | Meaning |
|---|---|
| `model` | The entry name in `tools/models.yaml` |
| `file` | The file in the repository |
| `phase` | See below |
| `bytes`, `total` | Bytes on disk so far, and the file size; `total` is `null` when unknown |
| `rate`, `eta` | Bytes per second and seconds left during `download`, else `null` |
| `message` | With `retry`, `restart`, and `failed`: what happened |
| `code`, `params` | With `failed`, when the cause has a code: why it failed (such as `download_http_error`) and the values it names (#261). The setup wizard says it in the page language; `message` is the English text |
| `sha256`, `pinned` | With `done` and `present`: the file's hash, and whether a pin confirmed it |

| Phase | When |
|---|---|
| `start` | A file transfer begins |
| `resume` | The server agreed to continue a partial file at `bytes` |
| `download` | Progress, at most twice a second |
| `retry` | An attempt failed; another follows after a pause |
| `restart` | A partial file could not be continued; the file starts again at byte 0 |
| `verify` | The transfer is complete and the hash is being checked |
| `done` | The file is verified and in place |
| `present` | The file was already in place and verified; nothing was downloaded |
| `failed` | The file could not be downloaded or did not match its pin |

A failure that belongs to no file (an unaccepted license, too little disk space, an unusable
`tools/models.yaml`) is one `{"error": "...", "code": "...", "params": {...}}` line instead.
`model-pack.py import --progress json` reports a refused pack the same way.

The command exits with 0 when every selected model is in place, 1 when a file failed, and 2
when a license was not accepted.

## Pin the files of a snapshot

This is a maintainer task, for a new model or a new revision. `pin` reads the repository listing
at the pinned revision (`/api/models/<repo>/revision/<commit>?blobs=true`) and writes the hashes
into a copy of the inventory:

```bash
uv run python tools/download-models.py pin --only bge-m3-tokenizer --write-hashes models.pinned.yaml
```

- For a file stored with Git LFS or Xet (the weights, the tokenizer), the hash is the SHA256 that
  Hugging Face lists for it. Nothing large is downloaded.
- A small file stored in Git (configuration files) has no SHA256 in the listing. `pin` downloads
  it into a temporary folder, never into the cache, and hashes it. Files above 20 MB are refused;
  pin those by hand.

Review the copy (it changes only the `files:` blocks) and commit it as `tools/models.yaml`.
`download --allow-unpinned --write-hashes <copy>` does the same from a full download and refuses
to write when a downloaded LFS file differs from the hash in the listing. `compute
--write-hashes <copy>` hashes files already on disk, without a network and without that check.

A new revision of a model means new pins and a new model pack.

## Offline model pack (air-gapped installation)

### Build the pack on a connected machine

```bash
uv run python tools/download-models.py download --profile cpu-16gb
uv run python tools/model-pack.py create --profile cpu-16gb --out polder-models-cpu-16gb.zip
```

The pack is a zip file, stored without compression. Its `manifest.json` lists every file with its
size and SHA256, and the `tools/models.yaml` entries with their pinned revisions. It contains no
local paths. `create` stops when a file is missing, does not match its pin, is not pinned (unless
you pass `--allow-unpinned`), or is a link that leads out of the Hugging Face cache folder. Use
`--only <name>` to pack single entries.

The pack is complete for the default setup: the classifier runs on the inference model that the
pack already holds, so an air-gapped machine needs nothing from the Ollama registry. Ollama models
are not part of the pack. Only the optional `ollama` classifier backend and the profiles that keep
it (`apple-silicon-36gb`, `strix-halo-128gb`) need them, and Ollama keeps its own model store. This
repository provides no pack for them.

### Import it on the target machine

Copy the zip file to the target machine, then run:

```bash
uv run python tools/model-pack.py import polder-models-cpu-16gb.zip
uv run python tools/download-models.py verify --profile cpu-16gb
```

The import trusts the local `tools/models.yaml`, not the pack. Before it writes anything it
refuses the whole pack when:

- a name inside the zip file contains `..`, starts with `/`, contains a backslash, a colon, a
  control or bidirectional character, a Windows device name such as `NUL` or `COM1`, a segment
  that ends in a dot or a space, or is not in Unicode NFC;
- an entry is a folder, a symbolic link, encrypted, or compressed (`create` stores every file);
- the zip file holds a file that `manifest.json` does not list, or lacks one it lists, or its
  `manifest.json` is damaged;
- a model, repository, or revision differs from `tools/models.yaml`, a listed hash differs from
  the pin there, or a GGUF size differs from the `size` there;
- a snapshot in the pack lacks files that its entry needs;
- a model has a restricted license that you did not accept with `--accept-license`;
- the files still to write do not fit in the free space of their disk.

Then it extracts each file to a `.part` beside its destination, checks the size and SHA256, and
moves it into place only when both match. GGUF files go to the models folder, snapshot files into
the Hugging Face cache layout with its `refs/main` record, exactly where a download puts them. A
file already in place and verified is skipped. The import never opens a network connection.

In the [setup wizard](setup-wizard.md#model-packs-found-on-this-computer), you do not need to type
the command or the path. The models step lists the packs it finds on this computer
(`polder-models-*.zip` in the Polder folder, its parent folder, `Downloads`, and `Desktop`) and
fills in the path when you choose one. The import is the same. Keep the pack on the computer
itself: a file that only lives in iCloud Drive or OneDrive (files on demand) is downloaded by the
operating system when you import it.

A file that `tools/models.yaml` does not pin is refused unless you pass `--allow-unpinned`. The
import then checks it against the hash in the pack's manifest and prints a warning. Use that only
for a pack you built yourself or received from someone you trust.

`--progress json` works for `create` and `import` as it does for the download, with the phases
`start`, `done`, `present`, and `failed`.
