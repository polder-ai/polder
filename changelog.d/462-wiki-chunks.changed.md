- Every chunk of a Confluence page now names the headings above it (`Section: Prices › Grains`), so a
  question finds a passage by a word that only its heading has. `embeddings.chunk_context: false`
  turns it off. Upgrading: the next index rebuild builds every Confluence and Jira shard again. It
  embeds only the chunks whose text changed, which for Confluence is most pages with headings (#462).
