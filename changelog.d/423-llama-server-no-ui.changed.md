- Polder passes `--no-ui` to llama-server instead of the older alias `--no-webui`, in run-all, the
  systemd units, and the Windows scheduled tasks. The flag that turns the web UI back on in
  `extra_args` is `--ui` (#423).
