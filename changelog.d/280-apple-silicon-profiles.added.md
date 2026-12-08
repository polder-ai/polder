- New `apple-silicon-48gb` and `apple-silicon-64gb` profiles give Macs with 48 GB or more a
  larger language model (Qwen3.6-35B-A3B), and `apple-silicon-32gb` now covers 32 to 36 GB with
  Qwen3.5-9B. A Mac that already recorded a profile keeps it until you choose again;
  `tools/setup.py --profile auto` proposes the new one. `profile select` now warns only about
  the nearest larger profile a machine misses on memory. After the update, a Mac on
  `apple-silicon-32gb` needs the new model file: run
  `uv run python tools/download-models.py download --profile apple-silicon-32gb`, or import the
  new offline model pack (#280).
