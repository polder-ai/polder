- The systemd unit and the Windows inference tasks now start llama-server with `--no-slots`,
  `--no-webui`, and `--no-cors-credentials`, as `tools/run-all.py` already does. Upgrading: install
  the new unit, run `systemctl daemon-reload`, and restart the services; on Windows, run
  `deploy\windows\install-as-task.ps1` again and restart the tasks.
