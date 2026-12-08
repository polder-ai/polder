- New `apple-silicon-48gb` and `apple-silicon-64gb` profiles give Macs with 48 GB or more a
  larger language model (Qwen3.6-35B-A3B, Q4_K_M), and `apple-silicon-32gb` now covers 32 to
  36 GB with Qwen3.5-9B. A Mac that already recorded a profile keeps it until you choose again;
  `tools/setup.py --profile auto` proposes the new one. `profile select` now warns only about
  the nearest larger profile a machine misses on memory. After the update, a Mac on
  `apple-silicon-32gb` needs the new model file: run
  `uv run python tools/download-models.py download --profile apple-silicon-32gb`, or import the
  new offline model pack. Speed and answer quality are measured on one 64 GB Mac (#280).
- The inference server's prompt cache is capped at 1 GiB (`--cache-ram 1024` in
  `tools/run-all.yaml`). The llama.cpp default of 8 GiB let it grow by 3.5 to 5.6 GB outside the
  memory budget, for no measurable speed gain (#280).
