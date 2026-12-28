- The inference tiers installed with `deploy/systemd` or `deploy/windows` now need an API key, as
  the servers `run-all` starts already do, and ignore `LLAMA_ARG_*` variables. They also pass
  `--no-chat-input-special`, as `run-all` already does. If you installed them, run
  `tools/setup-llama.py` and the install steps again, then restart the tiers and Polder. Other
  installations are not affected. See [Deployment](docs/deployment.md).
