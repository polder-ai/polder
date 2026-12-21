- The filesystem agent records a document's modified and created day on the local clock, not in
  UTC, so a file saved on 1 January just after midnight no longer also matches a question about
  the previous year (#437). Existing shards get the local day at their next rebuild.
