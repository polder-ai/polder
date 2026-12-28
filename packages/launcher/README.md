# polder-launcher

The `polder` command: start, stop, and check a local Polder without keeping a terminal open.

```bash
uv run polder start      # starts everything in the background, opens http://127.0.0.1:3000/
uv run polder status     # what runs, and whether it answers
uv run polder index      # indexes the documents
uv run polder logs -f    # follows the log
uv run polder stop       # stops cleanly and reports
uv run polder doctor     # checks what Polder needs and says how to fix it
uv run polder diagnostics  # a redacted report for a bug report; never sent anywhere
uv run polder backup DIR   # copies chats, settings, and project files to a new or empty folder
```

`polder` starts one supervisor, `tools/run-all.py --detached`, and talks to it through the
supervisor's control channel on `127.0.0.1` (ADR 0015). It never starts a service itself. The
supervisor writes the channel's port and a random token to `run.json` next to `state.json`,
readable only by you, and removes it when it stops.

See [Running the platform](../../docs/operations/run-all.md) for the details and
[Troubleshooting](../../docs/troubleshooting.md) for the messages.
