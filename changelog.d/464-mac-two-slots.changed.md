- The `apple-silicon-64gb` profile runs the inference server with two slots of 16384 tokens
  (`llama.parallel: 2`, `inference.ctx_size: 32768`), so two long answers at the same time both
  finish; before, they shared one 16384-token context and both failed when it ran full (#464).
  It costs about 320 MiB more memory.
