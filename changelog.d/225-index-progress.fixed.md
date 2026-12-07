- An indexing run that failed while reading or sorting files stayed recorded as running forever;
  it is now recorded as failed with the reason. When the search index is rebuilt after the run (the
  default), the run is recorded as done only after that rebuild, and a failed shard marks it
  failed (#225).
