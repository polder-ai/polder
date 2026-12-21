- The filesystem agent can merge the neighboring chunks of a hit from the same document into its
  text (`search.neighbors.window`, off by default), so a list or table that runs across two chunks
  reaches the model whole, within `search.neighbors.max_extra_chars` per hit (#435).
