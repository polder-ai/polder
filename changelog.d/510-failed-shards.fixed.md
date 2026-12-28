- Confluence and Jira: `rebuild-index` and the pipeline exit 1 when a shard fails to build, after
  the other shards are built, and the log names the failed ones. Before, a scheduled run looked
  successful with part of the content missing from the index (#510).
