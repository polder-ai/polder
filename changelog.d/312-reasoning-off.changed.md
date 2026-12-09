- The inference servers (`tools/run-all.yaml`, the systemd units, and the Windows tasks) now start
  llama-server with `--reasoning off` instead of the deprecated `--chat-template-kwargs`
  `enable_thinking` setting, which llama.cpp b11803 warns about at every start. The systemd and
  Windows installs also get the `--cache-ram 1024` prompt-cache cap that `tools/run-all.yaml`
  already had (#312).
  Upgrading a systemd install: copy the new `inference-*.env` files to `/etc/polder/` again (or add
  `POLDER_INFERENCE_REASONING=off` and `POLDER_INFERENCE_CACHE_RAM=1024` to your own), because the
  unit no longer reads `POLDER_INFERENCE_CHAT_TEMPLATE_KWARGS`.
