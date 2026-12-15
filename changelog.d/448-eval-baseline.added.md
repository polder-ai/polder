- The fusion evaluation runner compares a run with an earlier report: `--baseline PATH` prints
  the change per category and per item and exits 1 when a category loses more than
  `--max-category-drop` items (default 1). The report records the `seed` and `temperature` the
  service reports on `/healthz`, which now includes them (#448). See `services/fusion/EVAL.md`.
