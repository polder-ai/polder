- Failed files can be retried from the web app: **Administration > Indexing** shows **Retry failed
  files** with the number of files that will be read again, and `polder index --retry-failed`
  does the same from a terminal. Until now this needed `polder-filesystem-pipeline --retry-failed`
  (#402).
