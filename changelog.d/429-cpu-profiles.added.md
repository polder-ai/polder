- Two system profiles for computers without an Apple Silicon or Ryzen AI Max GPU path: `cpu-32gb`
  (32 to 45 GB, Qwen3.5-9B) and `cpu-48gb` (48 GB or more, Qwen3.6-35B-A3B), both with a 16384-token
  context. Setup picks them automatically, so such a computer no longer falls back to the 4B model of
  `cpu-16gb`. Both run on the CPU and are measured on one fast machine only: a long prompt can take more
  than a minute to the first word there. The setup speed test still offers the smaller profile when
  answers are too slow (#429).
