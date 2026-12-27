- Jira: the end of a paragraph longer than `embeddings.chunk_max_chars` is no longer left out of the
  index. The next index rebuild adds it (#462).
- Confluence: a code block in a space export no longer turns the rest of the page into raw markup on
  newer Python versions (#462).
- Confluence: the next index rebuild removes the chunks of deleted pages that 0.1.1 and older left in
  the search index (#462).
