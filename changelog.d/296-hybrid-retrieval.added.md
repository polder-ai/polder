- The filesystem agent now searches a keyword (BM25) index next to every shard as well and merges
  it with dense search by reciprocal rank fusion, so exact invoice numbers, years and names are
  found (#296). Existing shards get their keyword index at the next index rebuild, without
  re-embedding; `search.hybrid.enabled: false` searches dense only, as before.
