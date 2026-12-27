- An index rebuild that is interrupted no longer leaves double or missing chunks: the next ordinary
  run ends with the same index as an uninterrupted one. This holds for the filesystem, Confluence,
  and Jira agents (#532).
- Pages removed from Confluence also leave the search index at the next rebuild, when nothing else
  in their space changed (#532).
- After a change of `embeddings.model`, an ordinary index rebuild now embeds every shard again;
  `--force-full` is no longer needed for that (#532).
- A Confluence sync over the REST API that misses a page asks for it again the next time and
  reports the run as partial. A page edited while a sync runs is no longer skipped (#532).
- Of several exports of one Confluence space or Jira issue, the newest file now wins, not the last
  name in the alphabet. When the newest Confluence export of a space fails, older ones no longer
  replace its pages, and a newer dated export without a manifest is reported in the log (#532).
