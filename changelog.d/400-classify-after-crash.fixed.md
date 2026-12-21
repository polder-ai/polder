- A changed file whose indexing run ended between reading and sorting it (a crash or a stop) is
  sorted again on the next run. It used to be skipped and keep the domain of its old text (#400).
