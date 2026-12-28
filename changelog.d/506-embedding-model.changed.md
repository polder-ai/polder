- `--force` and `--force-full` of the index rebuild now embed every chunk again instead of reusing
  vectors, so they take longer. An ordinary run after an upgrade still reuses unchanged vectors (#506).
