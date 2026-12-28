- `tools/bench-inference.py --parallel N` also shows the time to the first token and the total time
  on the clock of the tool, so the wait for a free slot is visible (#482). New: `--alternate` for
  conversations that take turns, one more than the server has slots (#512), and `--fusion-url` to
  measure simultaneous answers (#529) and follow-up rewrites (#433) through fusion.
- `tools/eval_retrieval.py --follow-up-mode rewritten` scores the search queries that the local
  model writes for follow-up questions (#433).
- The measuring tools give a verdict. `tools/bench-inference.py` stores a run with `--json` and
  compares the next one with `--compare`, repeats `--parallel` with `--repeats`, and says whether a
  rewrite is fast enough. `tools/eval_retrieval.py` fails when one kind of question got worse
  (`--max-kind-drop`) or did not improve (`--expect-gain`), and reports how long the searches of each
  agent take (`--rounds`, `--label`, `--max-search-seconds`). `tools/eval_citations.py` says whether
  repeated snippets occur often enough to drop them. Runs that cannot be compared, and runs that are
  too small, do not pass (#482, #478, #512, #529, #531, #537).
- The fusion evaluation no longer counts a known number as invented when the answer writes it in
  another way: `07` for `7`, `01-07-2025` for "1 juli 2025", "artikel 7, lid 2" for 7.2, the number of
  a list item, or how many sources there are.
