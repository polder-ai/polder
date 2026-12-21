- `tools/setup-llama.py` no longer downloads a prebuilt llama.cpp for Intel Macs, because llama.cpp
  stopped publishing one (ggml-org/llama.cpp PR #34402). An Intel Mac can still run Polder with a
  self-built `llama-server` (build it from tag b13581), set with `llama.dir` in a profile or found
  on `PATH`. Polder does not verify such a binary.
