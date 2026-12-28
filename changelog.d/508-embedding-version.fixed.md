- Confluence and Jira: after an upgrade that raises the embedding version, an ordinary run rebuilds
  the shard instead of adding every chunk a second time. One run with `--force-full` repairs a shard
  that already has duplicates (#508).
