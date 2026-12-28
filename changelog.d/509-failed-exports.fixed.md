- Confluence and Jira: an export that cannot be read no longer passes as a successful run or stops
  the exports after it. It is skipped without a change to the database, the others are ingested and
  indexed, and the pipeline exits 1. This includes a Jira backup without `entities.xml` or with one
  that is cut off; the latter could remove comments from issues (#509).
