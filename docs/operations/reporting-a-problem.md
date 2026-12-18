# Reporting a problem

If you test Polder and something goes wrong, open a
[beta test report](https://github.com/polder-ai/polder/issues/new?template=beta_report.yml). The
form asks what happened, what you expected, and how to reproduce it. It also asks for a
diagnostics report, which tells us your system without a back-and-forth.

## Create the diagnostics report

- **Without a terminal:** click the Polder icon (the notification area on Windows, the menu bar on
  macOS) and choose **Collect diagnostics**. Polder writes `diagnostics-report.txt` next to its
  logs and opens it in your text editor. See [Use Polder without a terminal](../no-terminal.md#report-a-problem).
- **A downloaded bundle, in a terminal:** in the install folder, run `.\Polder.cmd diagnostics`
  (Windows) or `./Polder.command diagnostics` (macOS).
- **A Git checkout:** in the Polder folder, run `uv run polder diagnostics`, or the tool itself:

    ```bash
    uv run python tools/diagnostics.py
    ```

Each prints, or writes, one JSON document. Nothing is sent anywhere. Paste it into the
**Diagnostics** field of the form. The form puts it in a code block itself, so paste the plain
output.

The icon's **Run doctor** report goes through the same redaction (below) before it is written to
`doctor-report.txt`. A log you open with **Show the log** or `polder logs` is not redacted.

| Option | Use it to |
|---|---|
| `--markdown` | Print the report inside a code fence, for a comment or an issue that does not use the form |
| `--out report.json` | Write the report to a file instead of the screen, so you can read it before you share it |
| `--lines N` | Include `N` log lines instead of the default 50, or `--no-logs` for none |
| `--verify` | Also compute the SHA-256 of each model file and compare it with the pinned value. This reads every model file and takes a while. |
| `--log-dir DIR` | Read the run-all log files from `DIR` |

Start run-all with `--log-dir` (or set `POLDER_DATA_DIR`) so that it keeps a log file the report
can read; see [process supervisor](run-all.md). `polder diagnostics` reads the log folder that
`polder start` and the icon use, and takes the same options except `--log-dir`.

## What the report contains

| Section | What is in it |
|---|---|
| `polder` | The version, the release of a downloaded bundle (`release`), the short git commit of a checkout, and whether it has uncommitted changes |
| `system` and `hardware` | Operating system, architecture, Python, and the [hardware report](hardware-detection.md): CPU name and cores, memory, and the GPUs with their memory |
| `profile` | The profile in `POLDER_PROFILE`, the profile recorded in `state.json` (id, how it was chosen, when, hardware fingerprint), and its role |
| `models` | For each model of the active profile in `tools/models.yaml`: whether the file or cache entry exists, and the size of a GGUF file. Never the content of a model. |
| `tools` | Whether uv, node, pnpm, and llama.cpp are found, and the first line of their `--version` |
| `services` | For each service in `tools/run-all.yaml`: the port, whether it is enabled, and the answer of its health URL on `127.0.0.1` (HTTP status, time, and a short `status` or `version` word). A service skipped because its `config.yaml` is missing shows `not_configured`; an optional service, such as Ollama, that does not answer shows `not_running` and what it is needed for (`polder doctor` says whether something needs it). |
| `logs` | The last lines of the newest run-all log files, redacted |
| `errors` | Probes that failed, as `probe: reason` |

The only network traffic is one `GET` request without a body to each enabled service on
`127.0.0.1`, with a 2 second timeout. A redirect is reported and not followed.

## What it never contains

- The content of your documents, questions, or answers. The tool does not read documents, indices,
  databases, or model files. A log line that has a field such as `question`, `answer`, `query`,
  `prompt`, `content`, or `text` is replaced by a placeholder.
- The names of your documents. A log line, or a line of the doctor report, that names a file
  ending in `.pdf`, `.docx`, `.xlsx`, `.pptx`, `.msg`, `.eml`, `.png`, `.jpg`, `.txt`, `.md`,
  `.csv`, `.html`, or another document extension is replaced by the same placeholder. Elsewhere
  such a name becomes `<document>.pdf` (the extension stays).
- Configuration values. Only the profile id, ports, and enabled flags are copied.
- Your home folder and user name. The home folder becomes `~`, the checkout `<repo>`, the data
  directory `<data>`, and your user name `<user>`. Other accounts' folders under `/Users`,
  `/home`, and the Windows `Users` folders become `<user>` too, also as a whole when the name
  holds a space (a folder such as `Jane Doe`). This holds for Windows paths in every spelling
  (backslashes, forward slashes, and the escaped form in JSON). The organization in a business
  OneDrive folder (`OneDrive - <org>`) is masked as well.
- Server and share names. A network path `\\server\share\...` becomes
  `\\<host>\<share>\...`, and a server named in `host='...'` (a connection error), `Host: ...`, or
  `hostname=...` becomes `<host>`, unless it is the computer itself (`127.0.0.1`, `localhost`,
  `::1`). A server name in a web address (`https://server/...`) stays: remove it yourself when
  it is private.
- Windows account SIDs. A user, group, or computer SID such as `S-1-5-21-…-1001` (and an
  `S-1-12-1-…` Microsoft Entra SID) becomes `<sid>`. Well-known SIDs such as `S-1-5-18` (SYSTEM)
  are the same on every computer and stay.
- Query strings, fragments, and passwords in URLs: `https://host/search?q=secret` becomes
  `https://host/search`. A query after any path without a scheme goes too: a request line such
  as `GET /search?q=secret` and a connection error's `url: /search?q=secret` become `/search`.
- Tokens and keys: the value after `token`, `api_key`, `secret`, `password`, `authorization`, or
  `cookie` and an `=` or `:`, anything after `Bearer` or `Basic`, JSON web tokens, well-known key
  prefixes (`sk-`, `ghp_`, and others), and any run of 32 or more letters, digits, `-`, `_`, or `+`
  (hex digests, base64 keys). Email addresses become `<email>`.

Redaction is a safety net, not a guarantee. A name that appears in a log line in an unusual place
can survive it, and so can a folder name in a path; the top of each report says so. Read the
report once before you post it, and tick the privacy check in the form only when you did. If
something private is left, edit it out; a placeholder such as `<removed>` is fine.

## What happens to the report

It is public, as the rest of the issue is. Maintainers read it to reproduce your setup, then
label the issue (severity, operating system, hardware class). Nothing processes it automatically.
