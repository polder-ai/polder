- The llama-server processes that Polder starts no longer pick up `LLAMA_ARG_*` variables from
  the shell, so a setting left over from other llama.cpp use cannot change how Polder runs them.
  Set options with `extra_args` or `env:` in `tools/run-all.yaml`.
