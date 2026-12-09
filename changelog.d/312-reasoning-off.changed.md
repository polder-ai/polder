- The inference servers (`tools/run-all.yaml`, the systemd units, and the Windows tasks) now start
  llama-server with `--reasoning off` instead of the deprecated `--chat-template-kwargs`
  `enable_thinking` setting, which llama.cpp b11803 warns about at every start. The systemd and
  Windows installs also get the `--cache-ram 1024` prompt-cache cap that `tools/run-all.yaml`
  already had (#312).
  Upgrading: the systemd unit hardcodes `--reasoning off` and defaults the cache cap to 1024, so
  existing `/etc/polder/inference-*.env` files keep working once the new unit is installed and
  `systemctl daemon-reload` has run.
  On Windows, run `deploy\windows\install-as-task.ps1` again to give existing tasks the new
  arguments.
