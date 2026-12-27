- `tools/bench-inference.py --parallel N` also shows the time to the first token and the total time
  on the clock of the tool, so the wait for a free slot is visible (#482). New: `--alternate` for
  two conversations that take turns (#512), and `--fusion-url` to measure simultaneous answers
  (#529) and follow-up rewrites (#433) through fusion.
- `tools/eval_retrieval.py --follow-up-mode rewritten` scores the search queries that the local
  model writes for follow-up questions (#433).
