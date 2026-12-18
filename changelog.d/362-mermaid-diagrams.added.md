- Questions about a Mermaid diagram in a Markdown source find the whole diagram: the filesystem
  agent keeps a closed `mermaid` block in one chunk, up to `embeddings.chunk_diagram_max_chars`
  (6000 characters), so the first index run after the update rebuilds every shard, embedding
  only the chunks that changed. The chat draws a Mermaid block in an answer as a diagram, with the
  code behind **Show code**; the library ships with the web app, loads only when an answer holds
  a diagram, and its output is sanitized. Diagrams in a PDF or an image are still not read
  (#362, [Diagrams in answers](docs/diagrams.md)).
