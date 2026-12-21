- `tools/bench-inference.py` measures concurrent answers (`--parallel N`), reuse of the system
  prompt (`--prefix-reuse`), and names the server variant under test (`--label`), so the slot,
  prompt-cache, and speculative-decoding questions each take one command (#464, #434, #468).
