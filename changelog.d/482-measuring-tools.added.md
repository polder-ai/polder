- `tools/bench-inference.py --parallel N` also shows the time to the first token and the total time
  on the clock of the tool, so the wait for a free slot is visible (#482). New: `--alternate` for
  two conversations that take turns (#512), and `--fusion-url` to measure simultaneous answers
  (#529) and follow-up rewrites (#433) through fusion.
- `tools/eval_retrieval.py --follow-up-mode rewritten` scores the search queries that the local
  model writes for follow-up questions (#433).
- The measuring tools give a verdict. `tools/bench-inference.py` stores a run with `--json` and
  compares the next one with `--compare`, repeats `--parallel` with `--repeats`, and says whether a
  rewrite is fast enough. `tools/eval_retrieval.py` fails when one kind of question got worse
  (`--max-kind-drop`) or did not improve (`--expect-gain`), and reports how long the searches of each
  agent take (`--rounds`, `--label`, `--max-search-seconds`). `tools/eval_citations.py` says whether
  repeated snippets occur often enough to drop them (#482, #478, #512, #529, #531, #537).
